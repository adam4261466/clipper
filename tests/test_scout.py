"""Offline tests for the Gaming scout's pure helpers.

Run with:  py -3.13 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scout  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_duration(self) -> None:
        self.assertEqual(scout.parse_duration(675), 675.0)
        self.assertEqual(scout.parse_duration("675"), 675.0)
        self.assertEqual(scout.parse_duration("11:15"), 675.0)
        self.assertEqual(scout.parse_duration("1:02:03"), 3723.0)
        self.assertEqual(scout.parse_duration(""), 0.0)
        self.assertEqual(scout.parse_duration("live"), 0.0)

    def test_published_iso(self) -> None:
        value = scout.parse_published("2026-11-21T10:00:00Z", "")
        self.assertIsNotNone(value)
        self.assertEqual(value.tzinfo, timezone.utc)

    def test_published_relative(self) -> None:
        now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
        value = scout.parse_published("", "Streamed 3 days ago", now=now)
        self.assertIsNotNone(value)
        self.assertAlmostEqual((now - value).total_seconds() / 3600, 72, delta=0.01)

    def test_published_absolute(self) -> None:
        value = scout.parse_published("", "Nov 20, 2026")
        self.assertIsNotNone(value)
        self.assertEqual(value.date().isoformat(), "2026-11-20")

    def test_clock(self) -> None:
        self.assertEqual(scout.parse_clock("09:00"), (9, 0))
        self.assertEqual(scout.parse_clock("bad", (7, 30)), (7, 30))
        self.assertEqual(scout.parse_clock("25:00", (7, 30)), (7, 30))

    def test_video_id(self) -> None:
        self.assertEqual(scout._video_id("https://www.youtube.com/watch?v=abc123_-"), "abc123_-")
        self.assertEqual(scout._video_id("https://youtu.be/abc123"), "")

    def test_parse_count(self) -> None:
        self.assertEqual(scout.parse_count("248,960 views"), 248960.0)
        self.assertEqual(scout.parse_count("1.2M views"), 1200000.0)
        self.assertEqual(scout.parse_count("2,729 watching"), 2729.0)
        self.assertEqual(scout.parse_count(""), 0.0)

    def test_listing_age_is_conservative(self) -> None:
        self.assertEqual(scout.listing_age_hours("17h ago"), 17.0)
        self.assertEqual(scout.listing_age_hours("1d ago"), 36.0)
        self.assertEqual(scout.listing_age_hours("2d ago"), 60.0)
        self.assertEqual(scout.listing_age_hours(""), 24.0)

    def test_gaming_topic(self) -> None:
        self.assertTrue(scout.is_gaming_topic({"title": "GTA 6 gameplay walkthrough"}))
        self.assertTrue(scout.is_gaming_topic({"title": "Testing a gaming PC", "channel": ""}))
        self.assertFalse(scout.is_gaming_topic({"title": "I Tested The World's Most Dangerous Animals"}))
        self.assertFalse(scout.is_gaming_topic({"title": "Hunger Games movie quiz"}))


class RankingTests(unittest.TestCase):
    def test_percentile_ranks(self) -> None:
        self.assertEqual(scout.percentile_ranks([10, 20, 30]), [0.0, 0.5, 1.0])
        self.assertEqual(scout.percentile_ranks([5, 5, 5]), [0.5, 0.5, 0.5])
        self.assertEqual(scout.percentile_ranks([]), [])

    def test_rank_prefers_live_viewers(self) -> None:
        items = [
            {"id": "quiet", "views": 100000, "live_viewers": 100, "game_viewers": 90000,
             "like_ratio": 0.02, "subscribers": 1000},
            {"id": "busy", "views": 50000, "live_viewers": 25000, "game_viewers": 71000,
             "like_ratio": 0.08, "subscribers": 20000},
        ]
        ranked = scout.rank_candidates(items)
        self.assertEqual(ranked[0]["id"], "busy")
        self.assertGreater(ranked[0]["score"], ranked[1]["score"])

    def test_eligible(self) -> None:
        items = [
            {"id": "good", "views": 1000, "duration": 700, "age_hours": 12},
            {"id": "short", "views": 1000, "duration": 300, "age_hours": 12},
            {"id": "old", "views": 1000, "duration": 700, "age_hours": 72},
            {"id": "noviews", "views": 0, "duration": 700, "age_hours": 12},
        ]
        result = scout.eligible_candidates(
            items, max_age_hours=48.0, min_duration_seconds=600.0
        )
        self.assertEqual([item["id"] for item in result], ["good"])
        capped = scout.eligible_candidates(
            [{"id": "huge", "views": 1000, "duration": 80000, "age_hours": 12}],
            max_age_hours=48.0,
            min_duration_seconds=600.0,
            max_duration_seconds=14400.0,
        )
        self.assertEqual(capped, [])


class ScheduleTests(unittest.TestCase):
    def test_due(self) -> None:
        now = datetime(2026, 11, 22, 9, 5)
        at = (9, 0)
        self.assertTrue(scout.scout_due(now, at, {}, 3600))
        self.assertFalse(
            scout.scout_due(now, at, {"last_run": "2026-11-22", "error": ""}, 3600)
        )
        self.assertTrue(
            scout.scout_due(
                now,
                at,
                {
                    "last_run": "2026-11-22",
                    "ran_at": "2026-11-22T08:00:00",
                    "error": "CDP down",
                },
                1800,
            )
        )

    def test_source_urls(self) -> None:
        urls = scout.source_urls({})
        self.assertEqual(urls, ["https://www.youtube.com/gaming/games"])
        self.assertFalse(any("search_query=" in url for url in urls))
        self.assertFalse(any("feed/trending" in url for url in urls))

    def test_legacy_ignores_the_base_search_query(self) -> None:
        urls = scout.source_urls({"scout_search_query": "gaming"})
        self.assertEqual(urls, ["https://www.youtube.com/gaming/games"])
        self.assertFalse(scout.is_search_scout({"scout_search_query": "gaming"}))

    def test_brand_search_query_builds_a_youtube_search(self) -> None:
        settings = {
            "account_id": "clipper-podcast-youtube",
            "scout_search_query": "true crime podcast",
        }
        self.assertTrue(scout.is_search_scout(settings))
        self.assertEqual(
            scout.source_urls(settings),
            ["https://www.youtube.com/results?search_query=true+crime+podcast"],
        )

    def test_brand_language_adds_youtube_locale(self) -> None:
        settings = {
            "account_id": "clipper-podcast-youtube",
            "scout_search_query": "true crime podcast",
            "scout_language": "English",
        }
        self.assertEqual(scout.scout_language(settings), "en")
        self.assertEqual(scout.scout_language_info(settings)["region"], "us")
        self.assertEqual(
            scout.source_urls(settings),
            ["https://www.youtube.com/results?search_query=true+crime+podcast+English&hl=en&gl=us"],
        )

    def test_unknown_language_keeps_the_default_locale(self) -> None:
        settings = {
            "account_id": "clipper-podcast-youtube",
            "scout_search_query": "podcast",
            "scout_language": "klingon",
        }
        self.assertEqual(scout.scout_language(settings), "")
        self.assertEqual(
            scout.source_urls(settings),
            ["https://www.youtube.com/results?search_query=podcast"],
        )

    def test_language_filter_rejects_clear_mismatches(self) -> None:
        self.assertFalse(scout.language_matches(
            {"title": "سليمان الريسوني | لماذا يكره المغاربة", "channel": "قناة"}, "en"
        ))
        self.assertFalse(scout.language_matches(
            {"title": "EXCLU : Toute la vérité sur la rupture avec Julien",
             "channel": "Talk"}, "en"
        ))
        self.assertTrue(scout.language_matches(
            {"title": "The Power of Silence | Easy English Podcast Conversation",
             "channel": "Learn English"}, "en"
        ))
        self.assertTrue(scout.language_matches(
            {"title": "No language clues here", "channel": "Unknown"}, "en"
        ))

    def test_language_filter_accepts_matching_script(self) -> None:
        self.assertTrue(scout.language_matches(
            {"title": "لماذا يكره المغاربة أندريه أزولاي", "channel": ""}, "ar"
        ))
        self.assertTrue(scout.language_matches(
            {"title": "Подкаст о главном", "channel": ""}, "ru"
        ))

    def test_parse_search_listing(self) -> None:
        items = [
            {"id": "abc123", "title": "A podcast", "views": "1.2M views",
             "published": "2d ago"},
            {"id": "skipme", "title": "Already seen", "views": "9M views",
             "published": "1d ago"},
            {"title": "No id"},
        ]
        rows = scout.parse_search_listing(items, "podcast", skip_ids={"skipme"})
        self.assertEqual([row["id"] for row in rows], ["abc123"])
        self.assertEqual(rows[0]["game"], "podcast")
        self.assertEqual(rows[0]["listing_views"], 1_200_000)
        self.assertEqual(rows[0]["live_viewers"], 0.0)
        self.assertGreater(rows[0]["list_score"], 0)

    def test_collect_candidates_keeps_results_already_in_seen_list(self) -> None:
        # A repeated forced run sees the same YouTube listing.  Those IDs must
        # still be collected; run_scout decides freshness and reports
        # "nothing new" instead of a bogus "No YouTube results found" failure.
        settings = {
            "account_id": "podcast",
            "scout_search_query": "podcast",
            "scout_cdp_url": "http://127.0.0.1:9300",
        }
        listing = [{
            "id": "abc123", "title": "English Podcast", "url":
                "https://www.youtube.com/watch?v=abc123",
            "views": "10K views", "published": "1d ago",
        }]

        def fake_wait(ws, expression, **kwargs):
            if expression == scout.EXTRACT_LIST:
                return json.dumps(listing)
            return json.dumps({
                "title": "English Podcast", "views": 10000,
                "duration": "20:00", "published": "1d ago",
            })

        with mock.patch.object(scout, "_open_scout_tab", return_value={
                "id": "tab1", "webSocketDebuggerUrl": "ws://test"}), \
                mock.patch.object(scout, "wait_for_value", side_effect=fake_wait), \
                mock.patch.object(scout, "cdp_navigate"), \
                mock.patch.object(scout, "cdp_close"), \
                mock.patch.object(scout.time, "sleep"):
            rows = scout.collect_candidates(
                settings, limit=5, skip_ids={"abc123"}
            )
        self.assertEqual([row["id"] for row in rows], ["abc123"])

    def test_parse_top_games(self) -> None:
        cards = [
            {"name": "Counter-Strike 2", "viewers": "71K watching worldwide",
             "url": "/channel/UCD-6YWTBwjRFHKBDNpbQgyQ/live"},
            {"name": "Grand Theft Auto VI", "viewers": "87K watching worldwide",
             "url": "https://www.youtube.com/gtavi/live"},
            {"name": "Counter-Strike 2 duplicate", "viewers": "1K watching worldwide",
             "url": "/channel/UCD-6YWTBwjRFHKBDNpbQgyQ/live?x=1"},
            {"name": "Not a hub", "viewers": "9K", "url": "/watch?v=abc123"},
        ]
        games = scout.parse_top_games(cards, limit=5)
        self.assertEqual([game["name"] for game in games],
                         ["Grand Theft Auto VI", "Counter-Strike 2"])
        self.assertEqual(games[0]["viewer_count"], 87000)
        self.assertEqual(games[0]["url"], "https://www.youtube.com/gtavi/live")
        self.assertEqual([game["rank"] for game in games], [1, 2])
        self.assertEqual(scout.parse_top_games(cards, limit=1)[0]["name"],
                         "Grand Theft Auto VI")


class ForceRunTests(unittest.TestCase):
    def make_env(self, tmp: str, *, last_run: str) -> tuple[dict, dict, dict]:
        settings = {
            "data_dir": tmp,
            "account_id": "podcast",
            "scout_search_query": "podcast",
            "scout_run_at": "00:00",
            "scout_batch_size": 5,
            "scout_auto_upload": False,
            "scout_min_duration_seconds": 600,
            "scout_max_age_hours": 48,
        }
        candidate = {
            "id": "abc123",
            "url": "https://www.youtube.com/watch?v=abc123",
            "title": "English Podcast",
            "views": 10000,
            "duration": 1200,
            "age_hours": 5,
            "likes": 100,
            "comments": 10,
            "subscribers": 1000,
            "game": "podcast",
            "is_live": False,
        }
        state = {
            "seen": {"abc123": last_run},
            "picked": {},
            "last_run": last_run,
            "last_report": [],
            "error": "",
        }
        state_dir = Path(tmp) / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "scout.json").write_text(json.dumps(state), encoding="utf-8")
        return settings, candidate, state

    def test_force_requeues_seen_once_but_skips_picked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, candidate, _ = self.make_env(tmp, last_run="2026-11-28")
            with mock.patch.object(scout, "collect_candidates", return_value=[candidate]):
                first = scout.run_scout(settings, force=True)
                second = scout.run_scout(settings, force=True)
            self.assertEqual(len(first["picked"]), 1)
            self.assertEqual(first["picked"][0]["url"], candidate["url"])
            # The second click must not queue the same job again.
            self.assertEqual(second["picked"], [])

    def test_daily_run_keeps_seen_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, candidate, _ = self.make_env(tmp, last_run="2026-11-27")
            with mock.patch.object(scout, "collect_candidates", return_value=[candidate]):
                result = scout.run_scout(settings, force=False)
            self.assertEqual(result["picked"], [])
            self.assertEqual(result["candidates"], 1)


if __name__ == "__main__":
    unittest.main()
