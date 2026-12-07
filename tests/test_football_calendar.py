import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "code"))

import config  # noqa: E402
import football_calendar as fc  # noqa: E402


class TestFootballCalendar(unittest.TestCase):
    def test_consecutive_nations_league_matches_and_tsdb_merge(self):
        """Two NL Nations League matches 3 days apart + TSDB duplicate for 1st must yield 2 matches."""
        oo_html = """
        <div class="Matchblock">
          <a class="Matchblock-wrapper" href="/teams/185184/programma/wedstrijd/334753">
            <div class="Matchblock-tournament">UEFA Nations League 2026/'27, kwartfinale</div>
            <div class="Matchblock-team--home"><span class="Matchblock-teamname">Nederland</span></div>
            <div class="Matchblock-team--away"><span class="Matchblock-teamname">Portugal</span></div>
            <div class="Matchblock-metadata">
              <span class="Matchblock-metadata--date">27 mrt 2027</span>
              <span class="Matchblock-metadata--time">20:45</span>
            </div>
          </a>
        </div>
        <div class="Matchblock">
          <a class="Matchblock-wrapper" href="/teams/185184/programma/wedstrijd/334754">
            <div class="Matchblock-tournament">UEFA Nations League 2026/'27, kwartfinale</div>
            <div class="Matchblock-team--home"><span class="Matchblock-teamname">Portugal</span></div>
            <div class="Matchblock-team--away"><span class="Matchblock-teamname">Nederland</span></div>
            <div class="Matchblock-metadata">
              <span class="Matchblock-metadata--date">30 mrt 2027</span>
              <span class="Matchblock-metadata--time">20:45</span>
            </div>
          </a>
        </div>
        """
        ons_matches = fc.parse_onsoranje_html(oo_html, "Elftal mannen")
        self.assertEqual(len(ons_matches), 2)

        tsdb_match = {
            "id": "tsdb_2631070",
            "utcDate": "2027-03-27T19:45:00+00:00",
            "competition": {"name": "UEFA Nations League"},
            "homeTeam": {"name": "Netherlands"},
            "awayTeam": {"name": "Portugal"},
            "stage": "Round 1",
            "is_nnb": False,
        }

        merged = fc.merge_matches([tsdb_match] + ons_matches)
        self.assertEqual(len(merged), 2)
        self.assertIn("onsoranje_334753", merged)
        self.assertIn("onsoranje_334754", merged)
        self.assertIn("tsdb_2631070", merged["onsoranje_334753"].get("aliases", []))

    def test_same_source_distinct_cl_knockout_matches_not_merged(self):
        """Distinct same-source CL knockout matches on the same day must not be swallowed."""
        m1 = {
            "id": "fd_1001",
            "utcDate": "2027-04-07T19:00:00Z",
            "competition": {"name": "UEFA Champions League"},
            "homeTeam": {"name": "Sporting Clube de Portugal"},
            "awayTeam": {"name": "Arsenal FC"},
            "stage": "QUARTER_FINALS",
        }
        m2 = {
            "id": "fd_1002",
            "utcDate": "2027-04-07T19:00:00Z",
            "competition": {"name": "UEFA Champions League"},
            "homeTeam": {"name": "Portugal Club Test"},
            "awayTeam": {"name": "Real Madrid CF"},
            "stage": "QUARTER_FINALS",
        }
        merged = fc.merge_matches([m1, m2])
        self.assertEqual(len(merged), 2)
        self.assertIn("fd_1001", merged)
        self.assertIn("fd_1002", merged)

    def test_northern_ireland_vs_ireland_opponent_key(self):
        """Noord-Ierland must map to northern ireland, distinct from Ierland -> ireland."""
        k_ni = fc.get_opponent_key("Netherlands", "Noord-Ierland")
        k_ni_en = fc.get_opponent_key("Netherlands", "Northern Ireland")
        k_ie = fc.get_opponent_key("Netherlands", "Ierland")
        self.assertNotEqual(k_ni, k_ie)
        self.assertEqual(k_ni, k_ni_en)

    def test_cross_source_translations_and_36h_window(self):
        """Dutch/English opponent names deduplicate within 36h, while 72h apart stay separate."""
        pairs = [
            ("Morocco", "Marokko", "Elftal mannen", "Netherlands"),
            ("Greece", "Griekenland", "Elftal mannen", "Netherlands"),
            ("Germany U21", "Jong Duitsland", "Elftal O21", "Netherlands U21"),
        ]
        for eng, dut, cat, nl_name in pairs:
            m_ext = {
                "id": f"fd_{eng}",
                "utcDate": "2026-06-30T19:00:00Z",
                "competition": {"name": "FIFA World Cup" if cat == "Elftal mannen" else cat},
                "homeTeam": {"name": nl_name},
                "awayTeam": {"name": eng},
                "stage": "LAST_32",
            }
            m_oo = {
                "id": f"onsoranje_{dut}",
                "utcDate": "2026-06-30T19:00:00+00:00",
                "competition": {"name": cat},
                "homeTeam": {"name": nl_name},
                "awayTeam": {"name": dut},
                "stage": cat,
                "category": cat,
                "is_nnb": False,
            }
            merged = fc.merge_matches([m_ext, m_oo])
            self.assertEqual(len(merged), 1, f"Duplicate for {eng}/{dut}: {list(merged.keys())}")

        # 25h apart (within 36h, e.g. TBD timezone shift) -> deduplicated
        m_a = {
            "id": "tsdb_25h",
            "utcDate": "2026-09-01T23:00:00+00:00",
            "competition": {"name": "UEFA Nations League"},
            "homeTeam": {"name": "Netherlands"},
            "awayTeam": {"name": "Morocco"},
            "stage": "1",
            "is_nnb": True,
        }
        m_b = {
            "id": "onsoranje_25h",
            "utcDate": "2026-09-03T00:00:00+00:00",
            "competition": {"name": "UEFA Nations League"},
            "homeTeam": {"name": "Netherlands"},
            "awayTeam": {"name": "Marokko"},
            "stage": "UEFA Nations League",
            "is_nnb": False,
        }
        self.assertEqual(len(fc.merge_matches([m_a, m_b])), 1)

        # 72h apart -> kept separate
        m_c = dict(m_a, id="tsdb_72h", utcDate="2026-09-01T19:00:00+00:00", is_nnb=False)
        m_d = dict(m_b, id="onsoranje_72h", utcDate="2026-09-04T19:00:00+00:00", is_nnb=False)
        self.assertEqual(len(fc.merge_matches([m_c, m_d])), 2)

    def test_tsdb_empty_time_vs_confirmed_time_merge(self):
        """TSDB empty strTime must be is_nnb=True and not overwrite OO noon; confirmed time must win over OO nnb."""
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        tsdb_notime = fc.tsdb_to_match(
            {
                "idEvent": "99999",
                "dateEvent": "2026-12-20",
                "strTime": "",
                "strLeague": "UEFA Nations League",
                "strHomeTeam": "Netherlands",
                "awayTeam": "Germany",
                "strAwayTeam": "Germany",
            },
            "Elftal mannen",
            now=now,
        )
        self.assertIsNotNone(tsdb_notime)
        self.assertTrue(tsdb_notime.get("is_nnb"))

        oo_noon_utc = datetime(2026, 12, 20, 12, 0, tzinfo=ZoneInfo("Europe/Amsterdam")).astimezone(timezone.utc)
        oo_nnb = {
            "id": "onsoranje_888",
            "utcDate": oo_noon_utc.isoformat(),
            "competition": {"name": "UEFA Nations League"},
            "homeTeam": {"name": "Netherlands"},
            "awayTeam": {"name": "Germany"},
            "stage": "",
            "is_nnb": True,
        }
        merged_nnb = fc.merge_matches([tsdb_notime, oo_nnb])
        self.assertEqual(len(merged_nnb), 1)
        self.assertEqual(
            datetime.fromisoformat(list(merged_nnb.values())[0]["utcDate"]),
            oo_noon_utc,
        )

        # Conversely, confirmed TSDB time replaces OnsOranje is_nnb=True placeholder
        tsdb_confirmed = fc.tsdb_to_match(
            {
                "idEvent": "99998",
                "dateEvent": "2026-12-20",
                "strTime": "19:45:00",
                "strLeague": "UEFA Nations League",
                "strHomeTeam": "Netherlands",
                "strAwayTeam": "Germany",
            },
            "Elftal mannen",
            now=now,
        )
        merged_conf = fc.merge_matches([tsdb_confirmed, oo_nnb])
        self.assertEqual(len(merged_conf), 1)
        winner = list(merged_conf.values())[0]
        self.assertEqual(winner["id"], "onsoranje_888")
        self.assertEqual(
            datetime.fromisoformat(winner["utcDate"]),
            datetime(2026, 12, 20, 19, 45, tzinfo=timezone.utc),
        )
        self.assertFalse(winner.get("is_nnb"))

    def test_collect_fd_matches_playoffs_cancelled_nnb_and_error_flag(self):
        """collect_fd_matches includes PLAYOFFS, skips CANCELLED, marks TBD midnight as is_nnb, and tracks failures."""
        def fake_fd_get(ep, params=None):
            if ep == "teams/64/matches":
                return (
                    [
                        {
                            "id": 10,
                            "utcDate": "2027-01-10T00:00:00Z",
                            "status": "SCHEDULED",
                            "competition": {"name": "Premier League"},
                            "homeTeam": {"name": "Liverpool FC"},
                            "awayTeam": {"name": "Arsenal FC"},
                            "stage": "REGULAR_SEASON",
                        },
                        {
                            "id": 11,
                            "utcDate": "2027-01-12T20:00:00Z",
                            "status": "CANCELLED",
                            "competition": {"name": "Premier League"},
                            "homeTeam": {"name": "Liverpool FC"},
                            "awayTeam": {"name": "Chelsea FC"},
                            "stage": "REGULAR_SEASON",
                        },
                    ],
                    True,
                )
            if ep == "competitions/CL/matches":
                return (
                    [
                        {
                            "id": 777,
                            "utcDate": "2027-02-17T20:00:00Z",
                            "status": "TIMED",
                            "competition": {"name": "UEFA Champions League"},
                            "homeTeam": {"name": "Real Madrid CF"},
                            "awayTeam": {"name": "Manchester City FC"},
                            "stage": "PLAYOFFS",
                        }
                    ],
                    True,
                )
            if ep == "competitions/WC/matches":
                return ([], False)
            return ([], True)

        with patch.object(fc, "fd_get", side_effect=fake_fd_get), patch.object(fc.time, "sleep"):
            collected, ok = fc.collect_fd_matches()

        self.assertFalse(ok)
        self.assertIn("fd_777", collected)
        self.assertIn("fd_10", collected)
        self.assertTrue(collected["fd_10"].get("is_nnb"))
        self.assertNotIn("fd_11", collected)

    def test_parse_onsoranje_html_edge_cases(self):
        """parse_onsoranje_html handles trailing slash, full/dotted months, 'uur'/dot times, and Jong <Country>."""
        html = """
        <div class="Matchblock">
          <a class="Matchblock-wrapper" href="/teams/185184/programma/wedstrijd/555111/">
            <div class="Matchblock-tournament">UEFA Nations League</div>
            <div class="Matchblock-team--home"><span class="Matchblock-teamname">Nederland</span></div>
            <div class="Matchblock-team--away"><span class="Matchblock-teamname">Portugal</span></div>
            <div class="Matchblock-metadata">
              <span class="Matchblock-metadata--date">27 maart 2027</span>
              <span class="Matchblock-metadata--time">20:45 uur</span>
            </div>
          </a>
        </div>
        <div class="Matchblock">
          <a class="Matchblock-wrapper" href="/teams/185185/programma/wedstrijd/555222/">
            <div class="Matchblock-tournament">EK-eindronde</div>
            <div class="Matchblock-team--home"><span class="Matchblock-teamname">Jong Duitsland</span></div>
            <div class="Matchblock-team--away"><span class="Matchblock-teamname">Jong Oranje</span></div>
            <div class="Matchblock-metadata">
              <span class="Matchblock-metadata--date">10 sept. 2027</span>
              <span class="Matchblock-metadata--time">18.30</span>
            </div>
          </a>
        </div>
        """
        m_men = fc.parse_onsoranje_html(html, "Elftal mannen")
        self.assertEqual(len(m_men), 2)
        self.assertEqual(m_men[0]["id"], "onsoranje_555111")
        self.assertFalse(m_men[0]["is_nnb"])
        self.assertEqual(m_men[0]["homeTeam"]["name"], "Netherlands")
        self.assertEqual(m_men[0]["awayTeam"]["name"], "Portugal")

        m_u21 = fc.parse_onsoranje_html(html, "Elftal O21")
        self.assertEqual(m_u21[1]["id"], "onsoranje_555222")
        self.assertFalse(m_u21[1]["is_nnb"])
        self.assertEqual(m_u21[1]["homeTeam"]["name"], "Germany U21")
        self.assertEqual(m_u21[1]["awayTeam"]["name"], "Netherlands U21")

    def test_tsdb_to_match_formats_and_extended_lookahead(self):
        """tsdb_to_match parses multiple strTime formats and uses TSDB_LOOKAHEAD_DAYS (180d)."""
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        for t_str in ["19:45", "19:45:00", "19:45:00Z", "19:45:00+00:00"]:
            ev = {
                "idEvent": "555222",
                "dateEvent": "2027-03-27",  # 110 days ahead (> 60d, <= 180d)
                "strTime": t_str,
                "strLeague": "UEFA Nations League",
                "strHomeTeam": "Netherlands",
                "strAwayTeam": "Portugal",
                "intRound": "1",
            }
            m = fc.tsdb_to_match(ev, "Elftal mannen", now=now)
            self.assertIsNotNone(m, f"Failed for strTime={t_str!r}")
            self.assertFalse(m.get("is_nnb"))
            self.assertEqual(
                datetime.fromisoformat(m["utcDate"]),
                datetime(2027, 3, 27, 19, 45, tzinfo=timezone.utc),
            )
        self.assertGreaterEqual(getattr(config, "TSDB_LOOKAHEAD_DAYS", 0), 180)

    def test_sync_to_calendar_aborts_on_list_failure(self):
        """If events().list() fails, sync_to_calendar must abort without inserting duplicates or purging."""
        mock_svc = MagicMock()
        mock_svc.events().list().execute.side_effect = RuntimeError("transient 503")
        m1 = {
            "id": "fd_1",
            "utcDate": "2027-01-10T15:00:00Z",
            "competition": {"name": "Premier League"},
            "homeTeam": {"name": "Liverpool FC"},
            "awayTeam": {"name": "Arsenal FC"},
            "stage": "REGULAR_SEASON",
        }
        added, updated, errors = fc.sync_to_calendar(mock_svc, {"fd_1": m1})
        self.assertGreaterEqual(errors, 1)
        self.assertEqual(added, 0)
        self.assertEqual(mock_svc.events().insert.call_count, 0)
        self.assertEqual(mock_svc.events().delete.call_count, 0)

    def test_sync_to_calendar_paginates_and_cleans_duplicates(self):
        """sync_to_calendar must follow nextPageToken and delete extra duplicate events for same match ID."""
        mock_svc = MagicMock()
        page1 = {
            "items": [
                {
                    "id": "g1_a",
                    "start": {"dateTime": "2027-01-10T15:00:00Z"},
                    "summary": "⚽ Premier League",
                    "extendedProperties": {"private": {"footballMatchId": "fd_1001"}},
                },
                {
                    "id": "g1_dup",
                    "start": {"dateTime": "2027-01-10T15:00:00Z"},
                    "summary": "⚽ Premier League",
                    "extendedProperties": {"private": {"footballMatchId": "fd_1001"}},
                },
            ],
            "nextPageToken": "tok2",
        }
        page2 = {
            "items": [
                {
                    "id": "g2",
                    "start": {"dateTime": "2027-01-17T15:00:00Z"},
                    "summary": "⚽ Premier League",
                    "extendedProperties": {"private": {"footballMatchId": "fd_1002"}},
                }
            ]
        }
        mock_svc.events().list().execute.side_effect = [page1, page2]

        m1 = {
            "id": "fd_1001",
            "utcDate": "2027-01-10T15:00:00Z",
            "competition": {"name": "Premier League"},
            "homeTeam": {"name": "Liverpool FC"},
            "awayTeam": {"name": "Arsenal FC"},
            "stage": "REGULAR_SEASON",
        }
        m2 = {
            "id": "fd_1002",
            "utcDate": "2027-01-17T15:00:00Z",
            "competition": {"name": "Premier League"},
            "homeTeam": {"name": "Liverpool FC"},
            "awayTeam": {"name": "Chelsea FC"},
            "stage": "REGULAR_SEASON",
        }

        added, updated, errors = fc.sync_to_calendar(mock_svc, {"fd_1001": m1, "fd_1002": m2})
        self.assertEqual(errors, 0)
        self.assertEqual(added, 0)
        self.assertEqual(updated, 2)
        self.assertEqual(mock_svc.events().insert.call_count, 0)
        self.assertEqual(mock_svc.events().delete.call_count, 1)
        mock_svc.events().delete.assert_called_with(calendarId=config.CALENDAR_ID, eventId="g1_dup")

    def test_sync_to_calendar_preserves_future_events_of_failed_sources(self):
        """Future events from a failed source/category must be preserved, while healthy obsolete & past events are purged."""
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        mock_svc = MagicMock()
        mock_svc.events().list().execute.return_value = {
            "items": [
                # Failed OnsOranje category ("Elftal mannen"), future -> PRESERVE
                {
                    "id": "ev_oo_men_future",
                    "start": {"dateTime": "2027-03-27T19:45:00Z"},
                    "summary": "⚽ Elftal mannen",
                    "extendedProperties": {"private": {"footballMatchId": "onsoranje_334753"}},
                },
                # Failed FD source, future -> PRESERVE
                {
                    "id": "ev_fd_future",
                    "start": {"dateTime": "2027-01-10T15:00:00Z"},
                    "summary": "⚽ Premier League",
                    "extendedProperties": {"private": {"footballMatchId": "fd_999"}},
                },
                # Healthy OnsOranje category ("Elftal vrouwen"), future obsolete -> PURGE
                {
                    "id": "ev_oo_women_obsolete",
                    "start": {"dateTime": "2027-03-02T11:00:00Z"},
                    "summary": "⚽ Elftal vrouwen",
                    "extendedProperties": {"private": {"footballMatchId": "onsoranje_old_w"}},
                },
                # Past event even from failed source -> PURGE
                {
                    "id": "ev_fd_past",
                    "start": {"dateTime": "2026-12-01T15:00:00Z"},
                    "summary": "⚽ Premier League",
                    "extendedProperties": {"private": {"footballMatchId": "fd_past"}},
                },
            ]
        }

        added, updated, errors = fc.sync_to_calendar(
            mock_svc,
            matches={},
            failed_sources={"fd"},
            failed_categories={"Elftal mannen"},
            now=now,
        )
        self.assertEqual(errors, 0)
        deleted_ids = {
            call.kwargs["eventId"]
            for call in mock_svc.events().delete.call_args_list
        }
        self.assertEqual(deleted_ids, {"ev_oo_women_obsolete", "ev_fd_past"})

    def test_scrape_onsoranje_team_failure_and_waf_detection(self):
        """scrape_onsoranje_team returns ([], False) on non-200, exception, or non-OnsOranje/WAF HTML."""
        resp_503 = MagicMock(status_code=503, text="Service Unavailable")
        with patch.object(fc.requests, "get", return_value=resp_503):
            matches, ok = fc.scrape_onsoranje_team("https://example.com", "Elftal mannen")
            self.assertEqual(matches, [])
            self.assertFalse(ok)

        resp_waf = MagicMock(status_code=200, text="<html><body>Checking your browser... Cloudflare</body></html>")
        with patch.object(fc.requests, "get", return_value=resp_waf):
            matches, ok = fc.scrape_onsoranje_team("https://example.com", "Elftal mannen")
            self.assertEqual(matches, [])
            self.assertFalse(ok)

        with patch.object(fc.requests, "get", side_effect=RuntimeError("timeout")):
            matches, ok = fc.scrape_onsoranje_team("https://example.com", "Elftal mannen")
            self.assertEqual(matches, [])
            self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
