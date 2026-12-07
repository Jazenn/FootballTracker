"""
Football Calendar Sync (HYBRID)
===============================
Fetches upcoming football matches and adds them to Google Calendar.
- Primary Source:   football-data.org (Free Plan)
- Secondary Source: TheSportsDB (Free) for Women/U21/Friendlies
"""

import sys
import time
import logging
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from config import (
    FOOTBALL_DATA_KEY, LOOKAHEAD_DAYS,
    FD_COMPETITIONS, FD_TEAMS, FD_NATIONAL_TEAMS,
    TSDB_TEAMS,
    CALENDAR_ID, EVENT_COLOR_ID, REMINDERS,
    DISPLAY_NAME_MAPPING,
)

try:
    from config import TSDB_LOOKAHEAD_DAYS
except ImportError:
    TSDB_LOOKAHEAD_DAYS = max(LOOKAHEAD_DAYS, 180)

try:
    from config import CUSTOM_MATCHES
except ImportError:
    CUSTOM_MATCHES = []

try:
    from config import ONSORANJE_TEAMS
except ImportError:
    ONSORANJE_TEAMS = [
        {"url": "https://www.onsoranje.nl/teams/185184/programma", "category": "Elftal mannen"},
        {"url": "https://www.onsoranje.nl/teams/207834/programma", "category": "Elftal vrouwen"},
        {"url": "https://www.onsoranje.nl/teams/185185/programma", "category": "Elftal O21"},
    ]

# --- Logging -------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent
ROOT_DIR   = SCRIPT_DIR.parent
LOG_FILE   = ROOT_DIR / "assets" / "logs" / "football_calendar.log"

# Ensure log directory exists
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# --- Auth ----------------------------------------------------------------------
AUTH_DIR         = ROOT_DIR / "assets" / "auth"
TOKEN_PATH       = AUTH_DIR / "token.json"
CREDENTIALS_PATH = AUTH_DIR / "credentials.json"
SCOPES           = ["https://www.googleapis.com/auth/calendar"]

# --- API Constants -------------------------------------------------------------
FD_BASE    = "https://api.football-data.org/v4"
FD_HEADERS = {"X-Auth-Token": FOOTBALL_DATA_KEY}
FD_DELAY   = 6.5  # free tier: 10 requests/min -> wait 6.5s

TSDB_BASE  = "https://www.thesportsdb.com/api/v1/json/123"
CL_KNOCKOUT_STAGES = {"PLAYOFFS", "LAST_16", "QUARTER_FINALS", "SEMI_FINALS", "FINAL"}

# ------------------------------------------------------------------------------
#  GOOGLE CALENDAR AUTH
# ------------------------------------------------------------------------------

def get_calendar_service():
    creds = None
    
    # Priority 1: Service Account or User Token from environment variable (ideal for CI)
    env_token = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or os.environ.get("GOOGLE_TOKEN_JSON")
    if env_token:
        try:
            token_data = json.loads(env_token)
            if token_data.get("type") == "service_account":
                log.info("Loading Google Service Account credentials from environment variable...")
                creds = service_account.Credentials.from_service_account_info(token_data, scopes=SCOPES)
            else:
                log.info("Loading Google credentials from GOOGLE_TOKEN_JSON environment variable...")
                creds = Credentials.from_authorized_user_info(token_data, SCOPES)
        except Exception as e:
            log.warning(f"Failed to load credentials from environment variable: {e}")

    # Priority 2: Local Service Account or token.json file
    if not creds:
        sa_path = AUTH_DIR / "service_account.json"
        if sa_path.exists():
            try:
                creds = service_account.Credentials.from_service_account_file(str(sa_path), scopes=SCOPES)
                log.info(f"Loaded Service Account credentials from {sa_path}")
            except Exception as e:
                log.warning(f"Failed to load {sa_path}: {e}")

    if not creds and TOKEN_PATH.exists():
        try:
            token_data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            if token_data.get("type") == "service_account":
                creds = service_account.Credentials.from_service_account_info(token_data, scopes=SCOPES)
                log.info(f"Loaded Service Account credentials from {TOKEN_PATH}")
            else:
                creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        except Exception as e:
            log.warning(f"Failed to load credentials from {TOKEN_PATH}: {e}")

    # Service Accounts don't need browser flows or user token refresh
    if isinstance(creds, service_account.Credentials):
        return build("calendar", "v3", credentials=creds)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            log.info("Refreshing Google token...")
            try:
                creds.refresh(Request())
            except Exception as e:
                log.error(f"Failed to refresh token: {e}")
                creds = None # Force re-auth
        
        if not creds or not creds.valid:
            # Check for credentials in environment variable
            env_creds = os.environ.get("GOOGLE_CREDENTIALS_JSON")
            if env_creds:
                 log.info("Loading Google client secrets from GOOGLE_CREDENTIALS_JSON environment variable...")
                 flow = InstalledAppFlow.from_client_config(json.loads(env_creds), SCOPES)
            elif CREDENTIALS_PATH.exists():
                 log.info("Loading Google client secrets from credentials.json file...")
                 flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
            else:
                log.error(f"\n[ERROR] No Google credentials found. Set GOOGLE_TOKEN_JSON, GOOGLE_SERVICE_ACCOUNT_JSON, or place credentials.json at {CREDENTIALS_PATH}")
                sys.exit(1)

            if os.environ.get("CI"):
                log.error("[ERROR] Browser authorization is not possible in a CI environment. Please provide a valid GOOGLE_TOKEN_JSON or GOOGLE_SERVICE_ACCOUNT_JSON.")
                sys.exit(1)
                
            log.info("Opening browser for Google Calendar authorization...")
            creds = flow.run_local_server(port=0)

        # Save the updated token back to file if possible (local runs)
        if not os.environ.get("CI"):
            try:
                TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
                TOKEN_PATH.write_text(creds.to_json())
                log.info(f"Updated token saved to {TOKEN_PATH}")
            except Exception as e:
                log.warning(f"Could not save token.json: {e}")
                
    return build("calendar", "v3", credentials=creds)


# ------------------------------------------------------------------------------
#  FOOTBALL-DATA.ORG (Primary)
# ------------------------------------------------------------------------------

def fd_get(endpoint: str, params: dict = None) -> tuple[list[dict], bool]:
    """GET from football-data.org. Returns (list of match dicts, ok flag)."""
    url = f"{FD_BASE}/{endpoint}"
    try:
        r = requests.get(url, headers=FD_HEADERS, params=params, timeout=15)
        if r.status_code == 429:
            log.warning("  Rate limited - waiting 65s...")
            time.sleep(65)
            r = requests.get(url, headers=FD_HEADERS, params=params, timeout=15)
        
        if r.status_code == 403:
            log.warning(f"  403 for {endpoint} - skipped (plan restriction)")
            return [], True
            
        r.raise_for_status()
        return r.json().get("matches", []), True
    except Exception as e:
        log.error(f"  FD Error: {e}")
        return [], False


def fd_to_match(m: dict) -> dict | None:
    """Normalize a football-data.org match."""
    if not isinstance(m, dict) or m.get("status") == "CANCELLED":
        return None

    home = (m.get("homeTeam") or {}).get("name")
    away = (m.get("awayTeam") or {}).get("name")
    
    if not home or not away:
        return None

    utc_date = str(m.get("utcDate") or "")
    if not utc_date:
        return None

    is_nnb = (m.get("status") == "SCHEDULED" and utc_date.endswith("T00:00:00Z"))

    return {
        "id":          f"fd_{m['id']}",
        "utcDate":     utc_date,
        "competition": {"name": (m.get("competition") or {}).get("name", "Football")},
        "homeTeam":    {"name": home},
        "awayTeam":    {"name": away},
        "stage":       m.get("stage") or "",
        "is_nnb":      is_nnb,
    }


def collect_fd_matches() -> tuple[dict, bool]:
    today = datetime.now(timezone.utc).date()
    end   = today + timedelta(days=LOOKAHEAD_DAYS)
    params = {"dateFrom": today.isoformat(), "dateTo": end.isoformat()}
    
    collected = {}
    all_ok = True
    
    # 1. Specific Clubs (Liverpool)
    for team in FD_TEAMS:
        log.info(f"  Fetching for Team: {team['name']}...")
        matches, ok = fd_get(f"teams/{team['id']}/matches", params)
        if not ok:
            all_ok = False
        for m in matches:
            match = fd_to_match(m)
            if match:
                collected[match["id"]] = match
        log.info(f"       -> {len(matches)} match(es)")
        time.sleep(FD_DELAY)

    # 2. Competitions (Knockouts & National Search for official games)
    national_names = [t['name'].split("(")[0].strip() for t in FD_NATIONAL_TEAMS]
    
    for code in FD_COMPETITIONS:
        log.info(f"  Competition: {code} (Processing)...")
        matches, ok = fd_get(f"competitions/{code}/matches", params)
        if not ok:
            all_ok = False
        added_count = 0
        national_count = 0
        
        for m in matches:
            match = fd_to_match(m)
            if not match: continue

            stage = m.get("stage")
            is_knockout = code == "CL" and stage in CL_KNOCKOUT_STAGES
            
            is_national = False
            for nat_name in national_names:
                if nat_name in match["homeTeam"]["name"] or nat_name in match["awayTeam"]["name"]:
                    is_national = True
                    break
            
            if is_knockout or is_national:
                if match["id"] not in collected:
                    collected[match["id"]] = match
                    if is_knockout: added_count += 1
                    if is_national: national_count += 1
        
        if added_count > 0: log.info(f"       -> {added_count} knockout match(es) added")
        if national_count > 0: log.info(f"       -> {national_count} national team match(es) added")
        time.sleep(FD_DELAY)

    return collected, all_ok


# ------------------------------------------------------------------------------
#  THESPORTSDB (Secondary)
# ------------------------------------------------------------------------------

def tsdb_get_next_events(team_id: int) -> tuple[list[dict], bool]:
    try:
        r = requests.get(f"{TSDB_BASE}/eventsnext.php", params={"id": team_id}, timeout=15)
        r.raise_for_status()
        return (r.json().get("events") or []), True
    except Exception as e:
        log.error(f"  TheSportsDB error for team {team_id}: {e}")
        return [], False


def _parse_tsdb_datetime(date_str: str, raw_time: str) -> tuple[datetime, bool] | tuple[None, bool]:
    """Parse TSDB date and optional time into UTC datetime and is_nnb flag."""
    try:
        day_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return None, True

    cleaned_time = (raw_time or "").strip()
    if not cleaned_time or cleaned_time.startswith("00:00"):
        dt_local = datetime(
            day_date.year, day_date.month, day_date.day, 12, 0,
            tzinfo=ZoneInfo("Europe/Amsterdam"),
        )
        return dt_local.astimezone(timezone.utc), True

    iso_candidate = f"{date_str}T{cleaned_time.replace('Z', '+00:00')}"
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc), False
    except ValueError:
        pass

    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", cleaned_time)
    if m:
        hour, minute, second = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        return datetime(day_date.year, day_date.month, day_date.day, hour, minute, second, tzinfo=timezone.utc), False

    return None, True


def tsdb_to_match(event: dict, team_name: str, now: datetime | None = None) -> dict | None:
    date_str = event.get("dateEvent")
    if not date_str:
        return None

    dt, is_nnb = _parse_tsdb_datetime(date_str, event.get("strTime") or "")
    if dt is None:
        return None

    today = now or datetime.now(timezone.utc)
    if dt < today - timedelta(hours=6) or dt > today + timedelta(days=TSDB_LOOKAHEAD_DAYS):
        return None

    stage = event.get("strRound") or (f"Round {event['intRound']}" if event.get("intRound") else "")

    return {
        "id":          f"tsdb_{event['idEvent']}",
        "utcDate":     dt.isoformat(),
        "competition": {"name": event.get("strLeague", team_name)},
        "homeTeam":    {"name": event.get("strHomeTeam", "")},
        "awayTeam":    {"name": event.get("strAwayTeam", "")},
        "stage":       stage,
        "is_nnb":      is_nnb,
    }


def collect_tsdb_matches() -> tuple[dict, bool]:
    collected = {}
    all_ok = True
    for team in TSDB_TEAMS:
        name = team["name"]
        tid  = team["id"]
        log.info(f"  Fetching from TheSportsDB: {name}...")

        events, ok = tsdb_get_next_events(tid)
        if not ok:
            all_ok = False
        count = 0
        for event in events:
            match = tsdb_to_match(event, name)
            if match:
                collected[match["id"]] = match
                count += 1
        log.info(f"       -> {count} match(es) within lookahead")
        time.sleep(1)
    return collected, all_ok


# ------------------------------------------------------------------------------
#  ONSORANJE SCRAPER & DEDUPLICATION/MERGING ENGINE
# ------------------------------------------------------------------------------

DUTCH_MONTHS = {
    "jan": 1, "januari": 1,
    "feb": 2, "februari": 2,
    "mrt": 3, "maart": 3,
    "apr": 4, "april": 4,
    "mei": 5,
    "jun": 6, "juni": 6,
    "jul": 7, "juli": 7,
    "aug": 8, "augustus": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

TRANSLATIONS = {
    "ierland": "Ireland",
    "noord-ierland": "Northern Ireland",
    "frankrijk": "France",
    "polen": "Poland",
    "algerije": "Algeria",
    "oezbekistan": "Uzbekistan",
    "zweden": "Sweden",
    "duitsland": "Germany",
    "slovenië": "Slovenia",
    "slovenie": "Slovenia",
    "bosnië": "Bosnia",
    "bosnie": "Bosnia",
    "bosnië en herzegovina": "Bosnia and Herzegovina",
    "noorwegen": "Norway",
    "engeland": "England",
    "spanje": "Spain",
    "italië": "Italy",
    "italie": "Italy",
    "belgië": "Belgium",
    "belgie": "Belgium",
    "griekenland": "Greece",
    "hongarije": "Hungary",
    "tsjechië": "Czechia",
    "tsjechie": "Czechia",
    "kroatië": "Croatia",
    "kroatie": "Croatia",
    "oostenrijk": "Austria",
    "zwitserland": "Switzerland",
    "denemarken": "Denmark",
    "schotland": "Scotland",
    "turkije": "Turkey",
    "roemenië": "Romania",
    "roemenie": "Romania",
    "oekraïne": "Ukraine",
    "oekraine": "Ukraine",
    "ijsland": "Iceland",
    "servië": "Serbia",
    "servie": "Serbia",
    "slowakije": "Slovakia",
    "finland": "Finland",
    "portugal": "Portugal",
    "litouwen": "Lithuania",
    "letland": "Latvia",
    "estland": "Estonia",
    "bulgarije": "Bulgaria",
    "georgië": "Georgia",
    "georgie": "Georgia",
    "luxemburg": "Luxembourg",
    "marokko": "Morocco",
    "tunesië": "Tunisia",
    "tunesie": "Tunisia",
    "japan": "Japan",
    "verenigde staten": "United States",
    "brazilië": "Brazil",
    "brazilie": "Brazil",
    "argentinië": "Argentina",
    "argentinie": "Argentina",
    "zuid-afrika": "South Africa",
    "zuid-korea": "South Korea",
    "australië": "Australia",
    "australie": "Australia",
    "nieuw-zeeland": "New Zealand",
    "canada": "Canada",
    "mexico": "Mexico",
    "colombia": "Colombia",
    "uruguay": "Uruguay",
    "senegal": "Senegal",
    "ghana": "Ghana",
    "kameroen": "Cameroon",
    "egypte": "Egypt",
    "nigeria": "Nigeria",
    "ivoorkust": "Ivory Coast",
    "wales": "Wales",
    "albanië": "Albania",
    "albanie": "Albania",
    "armenië": "Armenia",
    "armenie": "Armenia",
    "azerbeidzjan": "Azerbaijan",
    "cyprus": "Cyprus",
    "faeröer": "Faroe Islands",
    "faeroer": "Faroe Islands",
    "gibraltar": "Gibraltar",
    "israël": "Israel",
    "israel": "Israel",
    "kazachstan": "Kazakhstan",
    "kosovo": "Kosovo",
    "liechtenstein": "Liechtenstein",
    "malta": "Malta",
    "moldavië": "Moldova",
    "moldavie": "Moldova",
    "montenegro": "Montenegro",
    "noord-macedonië": "North Macedonia",
    "noord-macedonie": "North Macedonia",
    "san marino": "San Marino",
    "wit-rusland": "Belarus",
    "andorra": "Andorra",
    "rusland": "Russia",
    "chili": "Chile",
    "peru": "Peru",
    "paraguay": "Paraguay",
    "ecuador": "Ecuador",
    "costa rica": "Costa Rica",
    "jamaica": "Jamaica",
    "qatar": "Qatar",
    "saoedi-arabië": "Saudi Arabia",
    "saoedi-arabie": "Saudi Arabia",
    "iran": "Iran",
    "irak": "Iraq",
    "china": "China",
}

_SORTED_TRANSLATIONS = sorted(TRANSLATIONS.items(), key=lambda kv: len(kv[0]), reverse=True)
_SOURCE_PRIORITY = {"custom": 4, "onsoranje": 3, "fd": 2, "tsdb": 1}
_NL_TEAM_ALIASES = {
    "nederland", "nederlands elftal", "oranjeleeuwinnen",
    "jong oranje", "nederland o21", "nederland vrouwen",
}


def translate_dutch_team(name: str) -> str:
    """Translate a Dutch national or U21 team name to English if known."""
    lower = name.strip().lower()
    if lower in TRANSLATIONS:
        return TRANSLATIONS[lower]
    if lower.startswith("jong "):
        country = lower[5:].strip()
        if country in TRANSLATIONS:
            return f"{TRANSLATIONS[country]} U21"
    return name


def parse_onsoranje_html(html_content: str, category: str) -> list[dict]:
    soup = BeautifulSoup(html_content, "html.parser")
    blocks = soup.find_all(class_="Matchblock")
    matches = []
    
    amsterdam_tz = ZoneInfo("Europe/Amsterdam")
    
    for b in blocks:
        wrapper = b.find(class_="Matchblock-wrapper")
        if not wrapper: continue
        
        href = wrapper.get("href")
        match_id = href.rstrip("/").split("/")[-1] if href else ""
        if not match_id: continue
        
        home_el = b.find(class_="Matchblock-team--home")
        away_el = b.find(class_="Matchblock-team--away")
        
        home = home_el.find(class_="Matchblock-teamname").text.strip() if home_el else ""
        away = away_el.find(class_="Matchblock-teamname").text.strip() if away_el else ""
        
        # Rewrite the Dutch national team name to match standard names for display category mapping
        nl_target = {
            "Elftal vrouwen": "Netherlands Women",
            "Elftal mannen":  "Netherlands",
            "Elftal O21":     "Netherlands U21",
        }.get(category)
        if nl_target:
            if home.lower() in _NL_TEAM_ALIASES: home = nl_target
            if away.lower() in _NL_TEAM_ALIASES: away = nl_target
        
        # Translate opponent team name to English for consistency if known
        home = translate_dutch_team(home)
        away = translate_dutch_team(away)
        
        meta = b.find(class_="Matchblock-metadata")
        date_el = meta.find(class_="Matchblock-metadata--date") if meta else None
        time_el = meta.find(class_="Matchblock-metadata--time") if meta else None
        note_el = meta.find(class_="Matchblock-metadata--note") if meta else None
        
        date_str = date_el.text.strip() if date_el else ""
        time_str = time_el.text.strip() if time_el else ""
        note_str = note_el.text.strip() if note_el else ""
        
        if not date_str: continue
        
        date_match = re.search(r"(\d{1,2})\s+([a-zA-Z]+)\.?\s+(\d{4})", date_str)
        if not date_match:
            log.warning(f"    Failed to parse OnsOranje date string '{date_str}'")
            continue
        try:
            day = int(date_match.group(1))
            month_str = date_match.group(2).lower().rstrip(".")
            year = int(date_match.group(3))
            month = DUTCH_MONTHS[month_str]
        except Exception as e:
            log.warning(f"    Failed to parse OnsOranje date string '{date_str}': {e}")
            continue
            
        time_match = re.search(r"\b(\d{1,2})[:.](\d{2})\b", time_str)
        is_nnb = "n.n.b." in note_str.lower() or not time_match
        
        if is_nnb:
            hour, minute = 12, 0
        else:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2))
                
        dt_local = datetime(year, month, day, hour, minute, tzinfo=amsterdam_tz)
        dt_utc = dt_local.astimezone(timezone.utc)
        tourn_el = b.find(class_="Matchblock-tournament")
        tourn_name = tourn_el.text.strip() if tourn_el else "OnsOranje"
        
        matches.append({
            "id": f"onsoranje_{match_id}",
            "utcDate": dt_utc.isoformat(),
            "competition": {"name": tourn_name},
            "homeTeam": {"name": home},
            "awayTeam": {"name": away},
            "stage": tourn_name if tourn_el else "",
            "category": category,
            "is_nnb": is_nnb,
        })
        
    return matches

def scrape_onsoranje_team(team_url: str, category: str) -> tuple[list[dict], bool]:
    log.info(f"  Fetching from OnsOranje: {category}...")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        r = requests.get(team_url, headers=headers, timeout=15)
        if r.status_code != 200:
            log.warning(f"    Failed to fetch {team_url} (status {r.status_code})")
            return [], False
        body_lower = r.text.lower()
        if not any(marker in body_lower for marker in ("onsoranje", "matchblock", "programma")):
            log.warning(f"    Unexpected HTML content from {team_url} (possible WAF/block)")
            return [], False
        matches = parse_onsoranje_html(r.text, category)
        log.info(f"       -> {len(matches)} match(es) online")
        return matches, True
    except Exception as e:
        log.error(f"    Error fetching from OnsOranje: {e}")
        return [], False

def _norm_club_name(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum())

def get_opponent_key(home: str, away: str) -> str:
    netherlands_terms = ["netherlands", "nederland", "elftal", "oranje"]
    home_lower = home.lower()
    away_lower = away.lower()
    
    is_home_nl = any(term in home_lower for term in netherlands_terms)
    is_away_nl = any(term in away_lower for term in netherlands_terms)
    
    if is_home_nl and not is_away_nl:
        opponent = away_lower
    elif is_away_nl and not is_home_nl:
        opponent = home_lower
    elif not is_home_nl and not is_away_nl:
        # Club / neutral fixture: preserve both teams without country-name substitution
        a, b = sorted([_norm_club_name(home), _norm_club_name(away)])
        return f"{a}__vs__{b}"
    else:
        opponent = home_lower if "netherlands" not in home_lower else away_lower

    opponent = re.sub(
        r"\b(?:women|vrouwen|u21|o21|jong|under\s+21|fc|team|national)\b",
        "",
        opponent,
    )
    opponent = opponent.strip().strip("-").strip()
    
    for dut, eng in _SORTED_TRANSLATIONS:
        eng_lower = eng.lower()
        if (
            re.search(rf"(?<!\w){re.escape(dut)}(?!\w)", opponent)
            or re.search(rf"(?<!\w){re.escape(eng_lower)}(?!\w)", opponent)
        ):
            return eng_lower
            
    return "".join(c for c in opponent if c.isalnum())


def _parse_iso_utc(raw_date: str) -> datetime:
    if raw_date.endswith("Z"):
        raw_date = raw_date[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw_date)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def merge_matches(matches_list: list[dict]) -> dict:
    entries = []
    for raw_m in matches_list:
        m = dict(raw_m)
        opponent = get_opponent_key(m["homeTeam"]["name"], m["awayTeam"]["name"])
        category = get_display_category(m)
        dt = _parse_iso_utc(m["utcDate"])
        source_new = m["id"].split("_")[0]

        found_entry = None
        for entry in entries:
            if entry["opponent"] == opponent and entry["category"] == category:
                ext_dt = _parse_iso_utc(entry["match"]["utcDate"])
                if abs((dt - ext_dt).total_seconds()) <= 129600:
                    # Only merge identical match IDs or cross-source equivalents
                    if m["id"] in entry["ids"] or source_new not in entry["sources"]:
                        found_entry = entry
                        break

        if found_entry:
            old_m = found_entry["match"]
            source_old = old_m["id"].split("_")[0]

            all_aliases = set(old_m.get("aliases", [])) | set(m.get("aliases", []))
            all_aliases.update({old_m["id"], m["id"]})

            prio_new = _SOURCE_PRIORITY.get(source_new, 0)
            prio_old = _SOURCE_PRIORITY.get(source_old, 0)
            primary = dict(m if prio_new >= prio_old else old_m)
            secondary = old_m if prio_new >= prio_old else m

            # Prefer a confirmed kick-off time over an n.n.b. placeholder
            p_nnb = bool(primary.get("is_nnb", False))
            s_nnb = bool(secondary.get("is_nnb", False))
            if p_nnb and not s_nnb:
                primary["utcDate"] = secondary["utcDate"]
                primary["is_nnb"] = False

            all_aliases.discard(primary["id"])
            primary["aliases"] = sorted(all_aliases)

            found_entry["match"] = primary
            found_entry["ids"].add(m["id"])
            found_entry["sources"].add(source_new)
        else:
            entries.append({
                "opponent": opponent,
                "category": category,
                "match": m,
                "ids": {m["id"]},
                "sources": {source_new},
            })

    return {entry["match"]["id"]: entry["match"] for entry in entries}


# ------------------------------------------------------------------------------
#  GOOGLE CALENDAR
# ------------------------------------------------------------------------------

def get_display_category(match: dict) -> str:
    comp_name = match["competition"]["name"]
    home_name = match["homeTeam"]["name"]
    away_name = match["awayTeam"]["name"]

    if comp_name in DISPLAY_NAME_MAPPING:
        return DISPLAY_NAME_MAPPING[comp_name]

    sorted_keys = sorted(DISPLAY_NAME_MAPPING.keys(), key=len, reverse=True)
    for key in sorted_keys:
        if key in home_name or key in away_name:
            return DISPLAY_NAME_MAPPING[key]
    if match.get("category"):
        return match["category"]
    return comp_name


def build_calendar_event(match: dict) -> dict:
    raw_date = match["utcDate"]
    if raw_date.endswith("Z"): raw_date = raw_date[:-1] + "+00:00"
    start_dt = datetime.fromisoformat(raw_date)
    end_dt   = start_dt + timedelta(hours=2)

    home        = match["homeTeam"]["name"]
    away        = match["awayTeam"]["name"]
    competition = match["competition"]["name"]
    category    = get_display_category(match)

    description = f"{home} vs {away}\n\nCompetition: {competition}"
    if match.get("stage"): description += f"\nStage: {match['stage']}"

    return {
        "summary":     f"⚽ {category}",
        "description": description,
        "start": {"dateTime": start_dt.isoformat(), "timeZone": "UTC"},
        "end":   {"dateTime": end_dt.isoformat(),   "timeZone": "UTC"},
        "colorId": EVENT_COLOR_ID,
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": m} for m in REMINDERS],
        },
        "extendedProperties": {
            "private": {
                "footballMatchId": str(match["id"]),
                "addedBy":         "FootballCalendarSync",
            }
        },
    }


def _is_future_calendar_event(item: dict, ref_now: datetime) -> bool:
    start = item.get("start") or {}
    dt_str = start.get("dateTime")
    if dt_str:
        try:
            return _parse_iso_utc(dt_str) >= ref_now - timedelta(hours=6)
        except ValueError:
            return True
    date_str = start.get("date")
    if date_str:
        try:
            d = datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)
            return d >= ref_now - timedelta(days=1)
        except ValueError:
            return True
    return True


def sync_to_calendar(
    service,
    matches: dict,
    failed_sources: set[str] | None = None,
    failed_categories: set[str] | None = None,
    now: datetime | None = None,
) -> tuple[int, int, int]:
    added = updated = errors = 0
    failed_sources = failed_sources or set()
    failed_categories = failed_categories or set()
    ref_now = now or datetime.now(timezone.utc)

    log.info("  Fetching existing events for optimization...")
    existing_by_mid: dict[str, list[dict]] = {}
    try:
        page_token = None
        while True:
            result = service.events().list(
                calendarId=CALENDAR_ID,
                privateExtendedProperty="addedBy=FootballCalendarSync",
                maxResults=2500,
                pageToken=page_token,
            ).execute()
            for item in result.get("items", []):
                m_id = item.get("extendedProperties", {}).get("private", {}).get("footballMatchId")
                if m_id:
                    existing_by_mid.setdefault(m_id, []).append(item)
            page_token = result.get("nextPageToken")
            if not page_token:
                break
        total_existing = sum(len(v) for v in existing_by_mid.values())
        log.info(f"  Found {total_existing} existing events in calendar.")
    except Exception as e:
        log.error(f"  [ABORTED] Could not pre-fetch existing events: {e}")
        return 0, 0, 1

    kept_event_ids: set[str] = set()
    matched_mids: set[str] = set()

    for match_id, match in matches.items():
        matched_mid = None
        existing_id = None
        if existing_by_mid.get(match_id):
            matched_mid = match_id
            existing_id = existing_by_mid[match_id][0]["id"]
        else:
            for alias in match.get("aliases", []):
                if existing_by_mid.get(alias):
                    matched_mid = alias
                    existing_id = existing_by_mid[alias][0]["id"]
                    break

        if matched_mid and existing_id:
            kept_event_ids.add(existing_id)
            matched_mids.add(matched_mid)

        event_body = build_calendar_event(match)
        try:
            if existing_id:
                service.events().patch(calendarId=CALENDAR_ID, eventId=existing_id, body=event_body).execute()
                log.info(f"  [UPDATED] {match['homeTeam']['name']} vs {match['awayTeam']['name']}")
                updated += 1
            else:
                service.events().insert(calendarId=CALENDAR_ID, body=event_body).execute()
                log.info(f"  [ADDED]   {match['homeTeam']['name']} vs {match['awayTeam']['name']}")
                added += 1
        except Exception as e:
            log.info(f"  [FAILED]  {match['homeTeam']['name']} vs {match['awayTeam']['name']} - {e}")
            errors += 1
    
    deleted = 0
    preserved = 0
    preserved_mids: set[str] = set()
    for m_id, ev_list in existing_by_mid.items():
        for item in ev_list:
            ev_id = item["id"]
            if ev_id in kept_event_ids:
                continue

            is_duplicate = (m_id in matched_mids) or (m_id in preserved_mids)
            src = m_id.split("_")[0]
            ev_cat = item.get("summary", "").replace("⚽", "").strip()
            is_failed = (src in failed_sources) or (src == "onsoranje" and ev_cat in failed_categories)

            if not is_duplicate and is_failed and _is_future_calendar_event(item, ref_now):
                preserved_mids.add(m_id)
                preserved += 1
                log.info(f"  [PRESERVED] {m_id} ({ev_cat}) due to upstream fetch failure.")
                continue

            try:
                service.events().delete(calendarId=CALENDAR_ID, eventId=ev_id).execute()
                deleted += 1
            except Exception as e:
                log.warning(f"  [FAILED DELETE] {m_id}: {e}")
    if preserved > 0: log.info(f"  [PRESERVED] {preserved} future event(s) from failed source(s).")
    if deleted > 0: log.info(f"  [PURGED]  {deleted} legacy/unwanted matches from calendar.")
    return added, updated, errors


def main():
    log.info("=" * 60)
    log.info("Football Calendar Sync (Hybrid — TheSportsDB Edition)")
    log.info("=" * 60)

    service = get_calendar_service()
    
    log.info("\nFetching matches from football-data.org...")
    matches, fd_ok = collect_fd_matches()
    
    log.info("\nFetching matches from TheSportsDB (National Teams)...")
    tsdb_matches, tsdb_ok = collect_tsdb_matches()
    
    log.info("\nFetching matches from OnsOranje (National Teams)...")
    onsoranje_matches = []
    failed_categories: set[str] = set()
    
    for team in ONSORANJE_TEAMS:
        matches_list, ok = scrape_onsoranje_team(team["url"], team["category"])
        if ok:
            onsoranje_matches.extend(matches_list)
        else:
            failed_categories.add(team["category"])

    failed_sources: set[str] = set()
    if not fd_ok:
        failed_sources.add("fd")
    if not tsdb_ok:
        failed_sources.add("tsdb")
    if ONSORANJE_TEAMS and len(failed_categories) == len(ONSORANJE_TEAMS):
        failed_sources.add("onsoranje")

    # Combine all matches and apply custom overrides
    all_raw_matches = list(matches.values()) + list(tsdb_matches.values()) + onsoranje_matches
    
    if CUSTOM_MATCHES:
        log.info("\nLoading custom override matches...")
        for m in CUSTOM_MATCHES:
            log.info(f"  Loaded Custom Match: {m['homeTeam']['name']} vs {m['awayTeam']['name']}")
            all_raw_matches.append(m)
            
    # Deduplicate and merge matches
    matches = merge_matches(all_raw_matches)
    
    log.info(f"\nTotal unique matches: {len(matches)}")
    if not matches and not failed_sources and not failed_categories:
        log.info("Nothing to sync.")
        return

    log.info("\nSyncing to Google Calendar...")
    added, updated, errors = sync_to_calendar(
        service,
        matches,
        failed_sources=failed_sources,
        failed_categories=failed_categories,
    )

    log.info("\n" + "=" * 60)
    log.info(f"  Added:   {added}")
    log.info(f"  Updated: {updated}")
    log.info(f"  Errors:  {errors}")
    log.info("=" * 60)

if __name__ == "__main__":
    main()
