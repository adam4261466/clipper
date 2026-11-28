"""Offline tests for Clipper's pure helpers.

Run with:  py -3.13 -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as cfg  # noqa: E402
import hashtags as hashtag_gen  # noqa: E402
import ingest  # noqa: E402
import openshorts  # noqa: E402
import pipeline  # noqa: E402
import published  # noqa: E402
import store  # noqa: E402
import upload  # noqa: E402
import webui  # noqa: E402


def make_paths(root: Path) -> cfg.Paths:
    return cfg.Paths(
        data=root,
        jobs=root / "jobs",
        library=root / "library",
        state=root / "state",
        logs=root / "logs",
        outbox=root / "outbox",
    )


class PlatformTests(unittest.TestCase):
    def test_detect_platform(self) -> None:
        cases = {
            "https://www.youtube.com/watch?v=abc": "youtube",
            "https://youtu.be/abc": "youtube",
            "https://kick.com/someone/videos/abc": "kick",
            "https://www.twitch.tv/videos/12345": "unknown",
            "https://example.com/video": "unknown",
        }
        for url, expected in cases.items():
            self.assertEqual(store.detect_platform(url), expected, url)

    def test_supported(self) -> None:
        self.assertTrue(store.is_probably_supported("https://youtu.be/x"))
        self.assertTrue(store.is_probably_supported("https://kick.com/x/videos/1"))
        self.assertFalse(store.is_probably_supported("https://www.twitch.tv/videos/1"))
        self.assertFalse(store.is_probably_supported("not a url"))

    def test_safe_name(self) -> None:
        self.assertEqual(store.safe_name("Hello: world?!  "), "Hello world")
        self.assertEqual(store.safe_name("   "), "clip")
        self.assertLessEqual(len(store.safe_name("x" * 200, limit=20)), 20)


class PlatformListTests(unittest.TestCase):
    def test_parse_platforms(self) -> None:
        self.assertEqual(upload.parse_platforms("youtube"), ["youtube"])
        self.assertEqual(upload.parse_platforms("youtube,tiktok"), ["youtube", "tiktok"])
        self.assertEqual(upload.parse_platforms("all"), ["youtube", "tiktok"])
        self.assertEqual(upload.parse_platforms(["tiktok", "tiktok"]), ["tiktok"])
        self.assertEqual(upload.parse_platforms("none"), [])
        self.assertEqual(upload.parse_platforms(""), [])

    def test_parse_platforms_rejects_unknown(self) -> None:
        with self.assertRaises(ValueError):
            upload.parse_platforms("vimeo")


class ClipRankingTests(unittest.TestCase):
    def test_sorts_by_score(self) -> None:
        clips = [
            {"title": "a", "predicted_score": 4},
            {"title": "b", "predicted_score": "9.5"},
            {"title": "c"},
        ]
        ordered = openshorts.sort_clips(clips)
        self.assertEqual([clip["title"] for clip in ordered], ["b", "a", "c"])

    def test_keeps_order_without_scores(self) -> None:
        clips = [{"title": "a"}, {"title": "b"}, {"title": "c"}]
        self.assertEqual(openshorts.sort_clips(clips), clips)

    def test_build_clip_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            clips = [
                {
                    "video_title_for_youtube_short": "AI title",
                    "video_description_for_instagram": "Insta description",
                    "video_description_for_tiktok": "TikTok caption",
                    "viral_hook_text": "wait for it",
                    "why": "strong payoff",
                    "predicted_score": 9.1,
                    "start": 10,
                    "end": 40,
                }
            ]
            records = openshorts.build_clip_records(
                clips,
                paths=paths,
                story="story_1",
                default_title="Fallback",
                job_id="job-1",
            )
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["part"], 1)
            self.assertEqual(record["title"], "AI title")
            self.assertEqual(record["description"], "Insta description")
            self.assertEqual(record["tiktok_caption"], "TikTok caption")
            self.assertEqual(record["hook"], "wait for it")
            self.assertTrue(record["path"].endswith("story_1_short_01.mp4"))

    def test_options_are_clamped(self) -> None:
        settings = dict(cfg.DEFAULTS)
        settings.update(
            target_clips=99,
            clip_min_seconds=1,
            clip_max_seconds=1,
            layouts="auto,unknown",
            auto_hook_style="nope",
        )
        client = openshorts.OpenShortsClient(settings)
        options = client.process_options()
        self.assertNotIn("target_clips", options)
        self.assertGreaterEqual(options["clip_min_seconds"], 5)
        self.assertGreater(options["clip_max_seconds"], options["clip_min_seconds"])
        self.assertEqual(options["layouts"], "auto")
        self.assertEqual(options["auto_hook_style"], "pill")


class JobStoreTests(unittest.TestCase):
    def test_crud_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs.json"
            store_obj = store.JobStore(path)
            job = store_obj.create("https://youtu.be/abc", target_clips=5)
            story = job["story"]
            self.assertTrue(store_obj.has_active())
            self.assertEqual(store_obj.get(story)["status"], "queued")

            store_obj.update(story, status="clipping", progress=42.5)
            store_obj.append_log(story, "hello")
            refreshed = store_obj.get(story)
            self.assertEqual(refreshed["status"], "clipping")
            self.assertEqual(refreshed["progress"], 42.5)
            self.assertIn("hello", refreshed["openshorts_logs"])

            # A second instance reads the flushed file.
            self.assertEqual(store.JobStore(path).get(story)["status"], "clipping")

            self.assertTrue(store_obj.delete(story))
            self.assertIsNone(store_obj.get(story))

    def test_unique_story_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store_obj = store.JobStore(Path(tmp) / "jobs.json")
            first = store_obj.create("https://youtu.be/one")
            second = store_obj.create("https://youtu.be/two")
            self.assertNotEqual(first["story"], second["story"])

    def test_two_processes_do_not_clobber(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs.json"
            first = store.JobStore(path)

            # Simulate a second process that loaded the file before any write.
            second = object.__new__(store.JobStore)
            second._initialized = False
            second.__init__(path)

            job_a = first.create("https://youtu.be/a")
            job_b = second.create("https://youtu.be/b")
            second.update(job_a["story"], status="downloading")
            first.update(job_b["story"], status="clipping")

            stories = {job["story"]: job for job in first.all()}
            self.assertIn(job_a["story"], stories)
            self.assertIn(job_b["story"], stories)
            self.assertEqual(stories[job_a["story"]]["status"], "downloading")
            self.assertEqual(stories[job_b["story"]]["status"], "clipping")


class PipelineLockTests(unittest.TestCase):
    def test_file_lock_is_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "state" / "pipeline.lock"
            with store.file_lock(lock) as held:
                self.assertTrue(held)
                with store.file_lock(lock, timeout=0.1) as second:
                    self.assertFalse(second)
            with store.file_lock(lock, timeout=0.1) as again:
                self.assertTrue(again)


class JsonWriteTests(unittest.TestCase):
    """Windows refuses a rename while another process has the file open."""

    def test_replace_file_retries_a_sharing_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "state.tmp"
            target = Path(tmp) / "state.json"
            source.write_text("new", encoding="utf-8")
            target.write_text("old", encoding="utf-8")
            real = os.replace
            calls = []

            def flaky(src, dst):  # noqa: ANN001
                calls.append(1)
                if len(calls) < 3:
                    raise PermissionError(13, "Access is denied")
                return real(src, dst)

            with mock.patch.object(store.os, "replace", flaky), \
                    mock.patch.object(store.time, "sleep", lambda _s: None):
                store.replace_file(source, target)
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            self.assertEqual(len(calls), 3)

    def test_write_json_cleans_up_when_the_rename_keeps_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            with mock.patch.object(
                store.os, "replace", side_effect=PermissionError(13, "denied")
            ), mock.patch.object(store.time, "sleep", lambda _s: None):
                with self.assertRaises(PermissionError):
                    store.write_json(target, {"a": 1})
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])
            self.assertFalse(target.exists())

    def test_write_json_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            store.write_json(target, {"story": "é", "n": 2})
            self.assertEqual(store.read_json(target, {})["story"], "é")

    def test_write_json_replaces_non_finite_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            store.write_json(
                target,
                {
                    "limit": float("inf"),
                    "bad": float("nan"),
                    "nested": [float("-inf"), {"ok": 3}],
                },
            )
            text = target.read_text(encoding="utf-8")
            self.assertNotIn("Infinity", text)
            self.assertNotIn("NaN", text)
            data = store.read_json(target, {})
            self.assertIsNone(data["limit"])
            self.assertIsNone(data["bad"])
            self.assertIsNone(data["nested"][0])
            self.assertEqual(data["nested"][1]["ok"], 3)

    def test_read_json_accepts_legacy_infinity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            target.write_text('{"limit": Infinity}', encoding="utf-8")
            self.assertIsNone(store.read_json(target, {})["limit"])


class MetadataTests(unittest.TestCase):
    def test_write_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = make_paths(root)
            video = paths.library / "story_1" / "video" / "final_video.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"fake")
            store.write_clip_metadata(
                paths,
                "story_1",
                video=video,
                title="Title",
                clips=[{"part": 1, "title": "One"}],
            )
            metadata = store.load_clip_metadata(paths, "story_1")
            self.assertIsNotNone(metadata)
            self.assertEqual(metadata["backend"], "openshorts")
            self.assertEqual(metadata["video_title"], "Title")
            self.assertEqual(len(metadata["clips"]), 1)

    def test_short_names_match_flows_zero_padded_scheme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self.assertEqual(
                store.short_output_path(paths, "story_1", 1).name,
                "story_1_short_01.mp4",
            )
            self.assertEqual(
                store.short_output_path(paths, "story_1", 12).name,
                "story_1_short_12.mp4",
            )

    def test_existing_clip_paths_ignores_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            folder = paths.library / "story_1" / "shorts"
            folder.mkdir(parents=True)
            (folder / "story_1_short_02.mp4").write_bytes(b"data")
            (folder / "story_1_short_03.mp4").write_bytes(b"")
            found = store.existing_clip_paths(paths, "story_1")
            self.assertEqual(list(found), [2])


class UploadScheduleTests(unittest.TestCase):
    def test_parse_clock(self) -> None:
        self.assertEqual(pipeline.parse_clock("09:30"), (9, 30))
        self.assertEqual(pipeline.parse_clock("10:00"), (10, 0))
        self.assertEqual(pipeline.parse_clock(""), (9, 30))
        self.assertEqual(pipeline.parse_clock("junk"), (9, 30))
        self.assertEqual(pipeline.parse_clock("24:00"), (9, 30))
        self.assertEqual(pipeline.parse_clock("7:5"), (7, 5))

    def test_due_after_the_window_but_only_once_a_day(self) -> None:
        at = (9, 30)
        early = datetime(2026, 11, 18, 9, 0)
        late = datetime(2026, 11, 18, 12, 0)
        self.assertFalse(pipeline.upload_due(early, at, {}))
        self.assertTrue(pipeline.upload_due(late, at, {}))
        self.assertFalse(
            pipeline.upload_due(late, at, {"last_run": "2026-11-18"})
        )
        # Yesterday's run does not block today's.
        self.assertTrue(
            pipeline.upload_due(late, at, {"last_run": "2026-11-17"})
        )

    def test_failed_run_is_retried_after_the_delay(self) -> None:
        at = (9, 30)
        state = {
            "last_run": "2026-11-18",
            "ran_at": "2026-11-18T09:30:05",
            "retry_seconds": 3600,
            "error": "Chrome remote debugging is not available",
        }
        self.assertFalse(
            pipeline.upload_due(datetime(2026, 11, 18, 9, 45), at, state)
        )
        self.assertTrue(
            pipeline.upload_due(datetime(2026, 11, 18, 10, 31), at, state)
        )

    def test_successful_run_is_not_retried(self) -> None:
        state = {"last_run": "2026-11-18", "ran_at": "2026-11-18T09:30:05"}
        self.assertFalse(
            pipeline.upload_due(datetime(2026, 11, 18, 23, 0), (9, 30), state)
        )


class UploadLockTests(unittest.TestCase):
    def test_second_acquire_times_out_while_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "upload.lock"
            with store.file_lock(lock) as held:
                self.assertTrue(held)
                with store.file_lock(lock, timeout=0.1) as again:
                    self.assertFalse(again)
            # Released: the lock is available again.
            with store.file_lock(lock, timeout=0.1) as fresh:
                self.assertTrue(fresh)

    def test_run_uploads_refuses_to_overlap_another_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = tmp
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            story = "story_1"
            video = paths.library / story / "video" / "final_video.mp4"
            video.parent.mkdir(parents=True)
            video.write_bytes(b"video")
            store.write_clip_metadata(
                paths,
                story,
                video=video,
                title="t",
                clips=[{"part": 1, "title": "c"}],
            )
            store.short_output_path(paths, story, 1).write_bytes(b"clip")

            real_lock = store.file_lock

            def quick_lock(path, *, timeout=None):  # noqa: ANN001
                return real_lock(path, timeout=0.1)

            with real_lock(paths.state / "upload.lock") as held:
                self.assertTrue(held)
                with mock.patch.object(upload.store, "file_lock", quick_lock), \
                        mock.patch.object(upload, "build_upload_view") as build, \
                        mock.patch("builtins.print"):
                    # A finished story is still refused while another run owns
                    # the view, and the view must not be rebuilt.
                    build.side_effect = AssertionError("view was rebuilt")
                    summary = upload.run_uploads(
                        settings, stories=[story], dry_run=True
                    )
            self.assertEqual(summary["story_count"], 1)
            self.assertIn("already in progress", summary["error"])
            build.assert_not_called()


class UploadViewTests(unittest.TestCase):
    """The upload view must look exactly like flow's own output folder."""

    def _story(self, paths: cfg.Paths, story: str, parts: int) -> None:
        video = paths.library / story / "video" / "final_video.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
        (paths.library / story / "title.txt").write_text("Title", encoding="utf-8")
        store.write_clip_metadata(
            paths,
            story,
            video=video,
            title="Title",
            clips=[{"part": part, "title": f"clip {part}"} for part in range(1, parts + 1)],
        )
        for part in range(1, parts + 1):
            store.short_output_path(paths, story, part).write_bytes(b"clip")

    def test_missing_clip_does_not_block_the_rest_of_the_story(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self._story(paths, "story_1", 2)
            self.assertEqual(upload.finished_stories(paths), ["story_1"])
            store.short_output_path(paths, "story_1", 2).unlink()
            self.assertEqual(upload.finished_stories(paths), ["story_1"])

    def test_deleted_clip_does_not_block_the_rest_of_the_story(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self._story(paths, "story_3", 3)
            store.short_output_path(paths, "story_3", 1).unlink()
            metadata = store.load_clip_metadata(paths, "story_3") or {}
            metadata["clips"][0]["review"] = "deleted"
            store.write_json(store.metadata_path(paths, "story_3"), metadata)

            self.assertEqual(upload.finished_stories(paths), ["story_3"])
            view = upload.build_upload_view(paths, ["story_3"])
            view_meta = json.loads(
                (view / "story_3" / "shorts" / "metadata.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual([part["part"] for part in view_meta["clips"]], [2, 3])
            self.assertFalse(
                (view / "story_3" / "shorts" / "story_3_short_01.mp4").exists()
            )
            self.assertTrue(
                (view / "story_3" / "shorts" / "story_3_short_02.mp4").is_file()
            )

    def test_prune_short_manifests_drops_reviewed_out_parts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            paths.state.mkdir(parents=True, exist_ok=True)
            self._story(paths, "story_4", 3)
            store.short_output_path(paths, "story_4", 1).unlink()
            metadata = store.load_clip_metadata(paths, "story_4") or {}
            metadata["clips"][0]["review"] = "deleted"
            store.write_json(store.metadata_path(paths, "story_4"), metadata)

            path = paths.state / "youtube_shorts_uploads.json"
            store.write_json(
                path,
                {
                    "story_4": {
                        "story": "story_4",
                        "parts": [
                            {"part": 1, "status": "failed"},
                            {"part": 2, "status": "scheduled"},
                        ],
                        "status": "failed",
                    }
                },
            )

            upload.prune_short_manifests(paths, ["story_4"])

            updated = store.read_json(path, {})
            self.assertEqual([part["part"] for part in updated["story_4"]["parts"]], [2])
            self.assertEqual(updated["story_4"]["status"], "scheduled")

    def test_upload_view_uses_flow_clip_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self._story(paths, "story_2", 1)
            view = upload.build_upload_view(paths, ["story_2"])
            self.assertTrue(
                (view / "story_2" / "shorts" / "story_2_short_01.mp4").is_file()
            )
            self.assertTrue((view / "story_2" / "shorts" / "metadata.json").is_file())
            self.assertTrue((view / "story_2" / "video" / "final_video.mp4").is_file())

    def test_unfinished_selection_is_never_scheduled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = tmp
            cfg.ensure_dirs(cfg.paths_for(settings))
            summary = upload.run_uploads(
                settings, stories=["story_missing"], dry_run=True
            )
            self.assertEqual(summary["story_count"], 0)
            self.assertIn("remaining clips", summary["message"])
            self.assertEqual(summary["results"], {})


class PlatformAccountTests(unittest.TestCase):
    """YouTube and TikTok must never share a Chrome profile/account."""

    def test_defaults_use_one_profile_per_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = tmp
            self.assertEqual(
                upload.platform_cdp_url(settings, "youtube"), "http://127.0.0.1:9231"
            )
            self.assertEqual(
                upload.platform_cdp_url(settings, "tiktok"), "http://127.0.0.1:9232"
            )
            youtube_profile = upload.platform_chrome_profile(settings, "youtube")
            tiktok_profile = upload.platform_chrome_profile(settings, "tiktok")
            self.assertEqual(youtube_profile, Path(tmp) / "chrome" / "youtube")
            self.assertEqual(tiktok_profile, Path(tmp) / "chrome" / "tiktok")
            self.assertNotEqual(youtube_profile, tiktok_profile)

    def test_explicit_account_settings_win(self) -> None:
        settings = dict(cfg.DEFAULTS)
        settings.update(
            {
                "youtube_cdp_url": "http://127.0.0.1:9501",
                "youtube_chrome_profile": "D:/profiles/yt",
                "tiktok_cdp_url": "",
                "cdp_url": "http://127.0.0.1:9555",
            }
        )
        self.assertEqual(
            upload.platform_cdp_url(settings, "youtube"), "http://127.0.0.1:9501"
        )
        self.assertEqual(
            upload.platform_chrome_profile(settings, "youtube"), Path("D:/profiles/yt")
        )
        # A blank platform URL falls back to the shared cdp_url; the profile
        # still stays platform-specific.
        self.assertEqual(
            upload.platform_cdp_url(settings, "tiktok"), "http://127.0.0.1:9555"
        )
        self.assertNotEqual(
            upload.platform_chrome_profile(settings, "tiktok"),
            Path("D:/profiles/yt"),
        )

    def test_unknown_platform_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            upload.platform_cdp_url(dict(cfg.DEFAULTS), "vimeo")

    def _story(self, paths: cfg.Paths, story: str) -> None:
        video = paths.library / story / "video" / "final_video.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
        store.write_clip_metadata(
            paths,
            story,
            video=video,
            title="Title",
            clips=[{"part": 1, "title": "clip"}],
        )
        store.short_output_path(paths, story, 1).write_bytes(b"clip")

    def test_run_uploads_drives_one_cdp_per_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = tmp
            settings["youtube_cdp_url"] = "http://127.0.0.1:9501"
            settings["tiktok_cdp_url"] = "http://127.0.0.1:9502"
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            self._story(paths, "story_1")

            chrome = mock.MagicMock()
            chrome.ensure_chrome = mock.MagicMock(return_value=False)
            youtube = mock.MagicMock()
            youtube.upload_all_finished_shorts = mock.MagicMock(
                return_value={"uploaded": [], "failed": []}
            )
            tiktok = mock.MagicMock()
            tiktok.upload_all_finished_tiktok_shorts = mock.MagicMock(
                return_value={"uploaded": [], "failed": []}
            )
            with mock.patch.object(upload, "prepare_flow"), mock.patch.dict(
                sys.modules,
                {
                    "ai": mock.MagicMock(),
                    "ai.chrome_cdp": chrome,
                    "youtube_uploader": youtube,
                    "tiktok_uploader": tiktok,
                },
            ):
                summary = upload.run_uploads(settings, dry_run=False)

            self.assertEqual(summary.get("error"), "")
            started = [
                call.kwargs["cdp_url"] for call in chrome.ensure_chrome.call_args_list
            ]
            self.assertEqual(
                sorted(started),
                ["http://127.0.0.1:9501", "http://127.0.0.1:9502"],
            )
            profiles = [
                call.kwargs["profile"] for call in chrome.ensure_chrome.call_args_list
            ]
            self.assertNotEqual(profiles[0], profiles[1])
            self.assertEqual(
                youtube.upload_all_finished_shorts.call_args.kwargs["cdp_url"],
                "http://127.0.0.1:9501",
            )
            self.assertEqual(
                tiktok.upload_all_finished_tiktok_shorts.call_args.kwargs["cdp_url"],
                "http://127.0.0.1:9502",
            )

    def test_login_opens_each_platform_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = tmp
            chrome = mock.MagicMock()
            chrome.ensure_chrome = mock.MagicMock(return_value=True)
            page = mock.MagicMock(url="https://studio.youtube.com/")
            chrome.get_or_create_page = mock.MagicMock(return_value=page)
            with mock.patch.object(upload, "prepare_flow"), mock.patch.dict(
                sys.modules,
                {"ai": mock.MagicMock(), "ai.chrome_cdp": chrome},
            ):
                opened = upload.open_login(settings, ["youtube", "tiktok"])

            self.assertEqual(
                [item["platform"] for item in opened], ["youtube", "tiktok"]
            )
            profiles = [
                call.kwargs["profile"] for call in chrome.ensure_chrome.call_args_list
            ]
            self.assertEqual(
                sorted(str(profile) for profile in profiles),
                sorted(
                    [
                        str(Path(tmp) / "chrome" / "youtube"),
                        str(Path(tmp) / "chrome" / "tiktok"),
                    ]
                ),
            )


class TiktokConfirmationTests(unittest.TestCase):
    def test_unconfirmed_upload_is_moved_to_failed(self) -> None:
        result = {
            "uploaded": [{"story": "story_1", "part": 1, "video_id": None}],
            "failed": [],
        }
        notes: list[str] = []
        cleaned = upload.require_tiktok_confirmation(result, notes.append)

        self.assertEqual(cleaned["uploaded"], [])
        self.assertEqual(len(cleaned["failed"]), 1)
        self.assertIn("did not confirm", cleaned["failed"][0]["error"])
        self.assertTrue(notes)
        self.assertEqual(result["uploaded"][0]["video_id"], None)

    def test_confirmed_flag_keeps_an_upload_even_without_a_post_id(self) -> None:
        entry = {
            "story": "story_1",
            "part": 1,
            "video_id": None,
            "confirmed": True,
            "confirmation": "content_row_text",
        }
        cleaned = upload.require_tiktok_confirmation(
            {"uploaded": [entry], "failed": []}
        )

        self.assertEqual(cleaned["uploaded"], [entry])
        self.assertEqual(cleaned["failed"], [])

    def test_legacy_post_id_is_still_accepted(self) -> None:
        entry = {"story": "story_1", "part": 1, "video_id": "777"}
        cleaned = upload.require_tiktok_confirmation(
            {"uploaded": [entry], "failed": []}
        )

        self.assertEqual(cleaned["uploaded"], [entry])


class MediaSafetyTests(unittest.TestCase):
    def test_resolve_inside_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            target = paths.library / "story_1" / "shorts" / "clip.mp4"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"data")
            resolved = store.resolve_media(paths, "library/story_1/shorts/clip.mp4")
            self.assertEqual(resolved, target.resolve())

    def test_rejects_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self.assertIsNone(store.resolve_media(paths, "../../secret.txt"))
            self.assertIsNone(store.resolve_media(paths, "library/missing.mp4"))

    def test_media_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = make_paths(root)
            clip = paths.library / "story_1" / "shorts" / "clip.mp4"
            self.assertEqual(
                webui._media_url(paths, clip),
                "/media/library/story_1/shorts/clip.mp4",
            )
            self.assertEqual(webui._media_url(paths, ""), "")
            self.assertEqual(webui._media_url(paths, Path(tmp).anchor), "")


class FlowCoexistenceTests(unittest.TestCase):
    """Clipper and flow may run side by side without stealing each other's state."""

    def test_prepare_flow_isolates_uploader_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flow = root / "flow"
            flow.mkdir()
            (flow / "youtube_uploader.py").write_text("# stub\n", encoding="utf-8")
            settings = dict(cfg.DEFAULTS)
            settings["data_dir"] = str(root / "data")
            settings["flow_dir"] = str(flow)
            state = cfg.paths_for(settings).state

            before = list(sys.path)
            try:
                with mock.patch.dict(os.environ, {}, clear=False):
                    upload.prepare_flow(settings)
                    self.assertEqual(os.environ["FLOW_OUTPUT_ROOT"], str(state))
                    self.assertEqual(
                        os.environ["FLOW_LEDGER_PATH"], str(state / "flow_ledger.json")
                    )
                    self.assertEqual(os.environ["FLOW_MANIFESTS_DIR"], str(state))
                    self.assertEqual(
                        os.environ["FLOW_YOUTUBE_MANIFEST"],
                        str(state / "youtube_uploads.json"),
                    )
                    self.assertTrue(state.is_dir())
            finally:
                sys.path[:] = before

    def test_dropped_connection_is_quiet(self) -> None:
        from http.server import BaseHTTPRequestHandler

        handler = webui.Handler.__new__(webui.Handler)
        handler.close_connection = False
        with mock.patch.object(
            BaseHTTPRequestHandler,
            "handle_one_request",
            side_effect=ConnectionResetError(10054, "reset by peer"),
        ):
            handler.handle_one_request()
        self.assertTrue(handler.close_connection)

    def test_flow_server_probe(self) -> None:
        response = mock.MagicMock()
        response.headers = {"Server": "Flow/1.0 (Python/3.13)"}
        response.__enter__ = mock.Mock(return_value=response)
        response.__exit__ = mock.Mock(return_value=False)
        with mock.patch.object(webui.urllib.request, "urlopen", return_value=response) as call:
            self.assertTrue(webui._flow_server_on("127.0.0.1", 8765))
        call.assert_called_once_with("http://127.0.0.1:8765/", timeout=1.0)

    def test_bind_ui_moves_past_flow(self) -> None:
        fake_server = object()
        with mock.patch.object(
            webui, "_port_in_use", side_effect=lambda host, port: port == 8765
        ), mock.patch.object(webui, "_flow_server_on", return_value=True), mock.patch.object(
            webui, "ThreadingHTTPServer", return_value=fake_server
        ) as ctor:
            server, port = webui._bind_ui("127.0.0.1", 8765, allow_flow_fallback=True)
        self.assertIs(server, fake_server)
        self.assertEqual(port, 8766)
        ctor.assert_called_once_with(("127.0.0.1", 8766), webui.Handler)

    def test_bind_ui_refuses_second_clipper(self) -> None:
        with mock.patch.object(webui, "_port_in_use", return_value=True), mock.patch.object(
            webui, "_flow_server_on", return_value=False
        ):
            with self.assertRaises(SystemExit):
                webui._bind_ui("127.0.0.1", 8765, allow_flow_fallback=True)


class DownloadLanguageTests(unittest.TestCase):
    """yt-dlp should prefer the requested audio track, not every dub."""

    def setUp(self) -> None:
        try:
            import yt_dlp
        except ImportError:
            self.skipTest("yt-dlp is not installed")
        self.yt_dlp = yt_dlp

    @staticmethod
    def _dubbed_formats() -> list[dict[str, Any]]:
        return [
            {
                "format_id": "v",
                "url": "v",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "none",
                "height": 1080,
            },
            {
                "format_id": "a-en",
                "url": "en",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "language": "en",
                "tbr": 128,
            },
            {
                "format_id": "a-es",
                "url": "es",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "language": "es",
                "tbr": 192,
            },
        ]

    @staticmethod
    def _muxed_formats() -> list[dict[str, Any]]:
        return [
            {
                "format_id": "b-en",
                "url": "en",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "mp4a",
                "height": 1080,
                "language": "en",
            },
            {
                "format_id": "b-es",
                "url": "es",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "mp4a",
                "height": 1080,
                "language": "es",
            },
        ]

    def _chosen(self, selector: str, formats: list[dict[str, Any]]) -> list[str]:
        with self.yt_dlp.YoutubeDL({"format": selector, "quiet": True}) as ydl:
            selected = ydl._select_formats(formats, ydl.build_format_selector(selector))
        return [item["format_id"] for item in selected]

    def test_language_codes_normalise_and_disable(self) -> None:
        self.assertIn("download_language", cfg.DEFAULTS)
        self.assertEqual(ingest.download_languages({}), ["en"])
        self.assertEqual(
            ingest.download_languages({"download_language": " English, es; EN "}),
            ["en", "es"],
        )
        for raw in ("", "*", "all", "auto", "none", "off", "disabled"):
            self.assertEqual(ingest.download_languages({"download_language": raw}), [])

    def test_selectors_pick_the_configured_language(self) -> None:
        settings = dict(cfg.DEFAULTS)
        default = ingest.default_format(settings)
        fallback = ingest.fallback_format(settings)
        self.assertIn("ba[language=en]", default)
        self.assertIn("b[language=en]", fallback)
        self.assertEqual(self._chosen(default, self._dubbed_formats()), ["v+a-en"])
        self.assertEqual(self._chosen(fallback, self._muxed_formats()), ["b-en"])

    def test_unlabelled_formats_still_download(self) -> None:
        formats = [
            {
                "format_id": "b",
                "url": "b",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "mp4a",
                "height": 1080,
            }
        ]
        settings = dict(cfg.DEFAULTS)
        self.assertEqual(self._chosen(ingest.default_format(settings), formats), ["b"])
        self.assertEqual(self._chosen(ingest.fallback_format(settings), formats), ["b"])

    def test_disabled_language_adds_no_filters(self) -> None:
        settings = dict(cfg.DEFAULTS)
        settings["download_language"] = "all"
        for selector in (
            ingest.default_format(settings),
            ingest.fallback_format(settings),
        ):
            self.assertNotIn("language=", selector)


class ConfigTests(unittest.TestCase):
    def test_defaults_have_required_keys(self) -> None:
        for key in (
            "data_dir",
            "flow_dir",
            "openshorts_api_url",
            "target_clips",
            "platforms",
            "publish_time",
        ):
            self.assertIn(key, cfg.DEFAULTS)

    def test_masked_settings(self) -> None:
        masked = cfg.masked_settings(
            {"openshorts_gemini_key": "secret", "openshorts_api_key": "k", "target_clips": 5}
        )
        self.assertEqual(masked["openshorts_gemini_key"], "***")
        self.assertEqual(masked["openshorts_api_key"], "***")
        self.assertEqual(masked["target_clips"], 5)

    def test_as_bool_and_int(self) -> None:
        self.assertTrue(cfg.as_bool("yes"))
        self.assertFalse(cfg.as_bool("off"))
        self.assertEqual(cfg.as_int("12", 1), 12)
        self.assertEqual(cfg.as_int("nope", 7), 7)

    def test_default_format(self) -> None:
        fmt = ingest.default_format({"max_height": 720})
        self.assertIn("height<=720", fmt)
        self.assertIn("vcodec^=avc1", fmt)
        self.assertEqual(
            ingest.default_format({"download_format": "bestvideo"}), "bestvideo"
        )

    def test_fallback_format_and_detection(self) -> None:
        self.assertIn("height<=480", ingest.fallback_format({"max_height": 480}))
        self.assertTrue(ingest._format_failure("ERROR: HTTP Error 403: Forbidden"))
        self.assertTrue(ingest._format_failure("Requested format is not available"))
        self.assertFalse(ingest._format_failure("Video unavailable"))

    def test_remote_components(self) -> None:
        self.assertEqual(
            ingest.remote_components({"ytdlp_remote_components": "ejs:github"}),
            {"ejs:github"},
        )
        self.assertEqual(
            ingest.remote_components({"ytdlp_remote_components": " ejs:github; foo "}),
            {"ejs:github", "foo"},
        )
        self.assertEqual(ingest.remote_components({"ytdlp_remote_components": ""}), set())

    def test_js_runtimes_explicit(self) -> None:
        self.assertEqual(
            ingest.js_runtimes({"ytdlp_js_runtimes": "clipper-no-such-runtime"}), {}
        )
        self.assertIsInstance(ingest.js_runtimes({"ytdlp_js_runtimes": "auto"}), dict)

    def test_browser_cookies_setting(self) -> None:
        self.assertIsNone(
            ingest.browser_cookies({"download_cookies_from_browser": "none"})
        )
        self.assertIsNone(
            ingest.browser_cookies({"download_cookies_from_browser": "safari-x"})
        )
        self.assertEqual(
            ingest.browser_cookies({"download_cookies_from_browser": "edge"}),
            ("edge", None),
        )
        self.assertEqual(
            ingest.browser_cookies(
                {"download_cookies_from_browser": r"chrome:C:\temp\Default"}
            ),
            ("chrome", r"C:\temp\Default"),
        )

    def test_browser_cookies_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings["download_cookies_from_browser"] = "auto"
            settings["flow_dir"] = tmp
            profile = Path(tmp) / "chrome-profile" / "Default" / "Network"
            profile.mkdir(parents=True)
            (profile / "Cookies").write_bytes(b"sqlite")
            source = ingest.browser_cookies(settings)
            self.assertIsNotNone(source)
            self.assertEqual(source[0], "chrome")
            self.assertTrue(source[1].endswith("Default"))

            # flow's gemini_accounts.json wins when it points at a real profile.
            elsewhere = Path(tmp) / "custom-profile" / "Default"
            (elsewhere / "Network").mkdir(parents=True)
            (elsewhere / "Network" / "Cookies").write_bytes(b"sqlite")
            (Path(tmp) / "gemini_accounts.json").write_text(
                json.dumps(
                    {
                        "accounts": [
                            {"name": "main", "profile": str(elsewhere), "enabled": True}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            source = ingest.browser_cookies(settings)
            self.assertEqual(source[1], str(elsewhere))

    def test_clean_error_strips_ansi(self) -> None:
        self.assertEqual(
            ingest.clean_error("\x1b[0;31mERROR:\x1b[0m nope"), "ERROR: nope"
        )

    def test_http_chunk_size(self) -> None:
        self.assertEqual(ingest.http_chunk_size({"download_chunk_size": "1M"}), 1048576)
        self.assertEqual(ingest.http_chunk_size({"download_chunk_size": "512K"}), 524288)
        self.assertEqual(ingest.http_chunk_size({"download_chunk_size": "2"}), 2)
        self.assertIsNone(ingest.http_chunk_size({"download_chunk_size": ""}))
        self.assertIsNone(ingest.http_chunk_size({"download_chunk_size": "0"}))
        self.assertIsNone(ingest.http_chunk_size({"download_chunk_size": "junk"}))

    def test_transient_error_detection(self) -> None:
        self.assertTrue(
            ingest._is_transient_error(
                "[download] Got error: HTTP Error 503: Service Unavailable"
            )
        )
        self.assertTrue(ingest._is_transient_error("HTTP Error 429: Too Many Requests"))
        self.assertTrue(ingest._is_transient_error("The read operation timed out"))
        self.assertTrue(ingest._is_transient_error("Connection reset by peer"))
        self.assertFalse(
            ingest._is_transient_error("Sign in to confirm your age")
        )
        self.assertFalse(
            ingest._is_transient_error("Requested format is not available")
        )

    def test_age_gate_hint_depends_on_whether_cookies_were_used(self) -> None:
        self.assertTrue(ingest._needs_sign_in("Sign in to confirm your age"))
        without = ingest._sign_in_hint(False)
        with_cookies = ingest._sign_in_hint(True)
        self.assertIn("signed-in session", without)
        self.assertNotIn("age-verified", without)
        # The misleading advice is replaced when a jar was already supplied.
        self.assertIn("age-verified", with_cookies)
        self.assertIn("clipper.py cookies", with_cookies)
        self.assertNotIn("download_cookies_from_browser", with_cookies)

    def test_download_retries_transient_errors(self) -> None:
        class FakeYDL:
            calls = 0

            def __init__(self, options: dict) -> None:
                self.options = options

            def __enter__(self) -> "FakeYDL":
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

            def extract_info(self, url: str, download: bool = True) -> dict:
                type(self).calls += 1
                raise RuntimeError(
                    "[download] Got error: HTTP Error 503: Service Unavailable"
                )

        fake = type("FakeModule", (), {"YoutubeDL": FakeYDL})
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings.update(
                {
                    "download_cookies": "",
                    "download_cookies_from_browser": "",
                    "download_retries": 3,
                    "download_retry_delay": 0.0,
                }
            )
            logs: list[str] = []
            with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
                with self.assertRaises(ingest.DownloadError):
                    ingest.download(
                        "https://example.com/vod",
                        "story_test",
                        settings=settings,
                        paths=make_paths(Path(tmp)),
                        log=logs.append,
                    )
        self.assertEqual(FakeYDL.calls, 3)  # first try + 2 retries
        self.assertTrue(any("Transient download error" in line for line in logs))

    def test_stale_range_error_detection(self) -> None:
        self.assertTrue(
            ingest._stale_range_error(
                "ERROR: unable to download video data: HTTP Error 416: "
                "Requested range not satisfiable"
            )
        )
        self.assertFalse(ingest._stale_range_error("HTTP Error 403: Forbidden"))

    def test_discard_partials_keeps_finished_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "source.%(ext)s"
            finished = Path(tmp) / "source.mp4"
            finished.write_bytes(b"done")
            keep = Path(tmp) / "notes.txt"
            keep.write_text("keep", encoding="utf-8")
            partials = [
                Path(tmp) / "source.mp4.part",
                Path(tmp) / "source.mp4.ytdl",
                Path(tmp) / "source.f137.mp4.part",
                Path(tmp) / "source.mp4.part-Frag12.part",
            ]
            for path in partials:
                path.write_bytes(b"x")
            removed = ingest.discard_partials(target)
            self.assertEqual(sorted(removed), sorted(partials))
            self.assertTrue(finished.is_file())
            self.assertTrue(keep.is_file())

    def test_stale_partial_restarts_the_download_once(self) -> None:
        class FakeYDL:
            calls = 0
            saw_clean = False

            def __init__(self, options: dict) -> None:
                self.options = options

            def __enter__(self) -> "FakeYDL":
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

            def extract_info(self, url: str, download: bool = True) -> dict:
                type(self).calls += 1
                output = Path(self.options["outtmpl"].replace("%(ext)s", "mp4"))
                partial = Path(str(output) + ".part")
                if type(self).calls == 1:
                    partial.parent.mkdir(parents=True, exist_ok=True)
                    partial.write_bytes(b"stale")
                    raise RuntimeError(
                        "ERROR: unable to download video data: HTTP Error 416: "
                        "Requested range not satisfiable"
                    )
                type(self).saw_clean = not partial.exists()
                output.write_bytes(b"video")
                return {"title": "t", "id": "1", "duration": 60}

        fake = type("FakeModule", (), {"YoutubeDL": FakeYDL})
        with tempfile.TemporaryDirectory() as tmp:
            settings = dict(cfg.DEFAULTS)
            settings.update(
                {
                    "download_cookies": "",
                    "download_cookies_from_browser": "",
                    "download_retries": 3,
                    "download_retry_delay": 0.0,
                }
            )
            logs: list[str] = []
            with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
                info = ingest.download(
                    "https://example.com/vod",
                    "story_test",
                    settings=settings,
                    paths=make_paths(Path(tmp)),
                    log=logs.append,
                )
        self.assertEqual(info["id"], "1")
        self.assertEqual(FakeYDL.calls, 2)
        self.assertTrue(FakeYDL.saw_clean)
        self.assertTrue(any("restarting from scratch" in line for line in logs))

    def test_paths_for(self) -> None:
        paths = cfg.paths_for({"data_dir": r"D:\some\dir"})
        self.assertEqual(paths.library, Path(r"D:\some\dir\library"))
        self.assertEqual(paths.state, Path(r"D:\some\dir\state"))


class OpenShortsCookieTests(unittest.TestCase):
    def test_write_env_preserves_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("GEMINI_API_KEY=abc\nYOUTUBE_COOKIES=old\nKEEP=1\n", encoding="utf-8")
            settings = {"openshorts_env_file": str(env)}
            path, changed = openshorts.write_openshorts_cookies(
                settings, "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n"
            )
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertIn("GEMINI_API_KEY=abc", text)
            self.assertIn("KEEP=1", text)
            self.assertNotIn("YOUTUBE_COOKIES=old", text)
            self.assertIn(r"\n", text)  # one-line escaped dotenv value
            self.assertIn("YOUTUBE_COOKIES=", text)

            _, changed_again = openshorts.write_openshorts_cookies(
                settings, "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tx\n"
            )
            self.assertFalse(changed_again)

    def test_dotenv_value_roundtrip(self) -> None:
        value = "a\nb\"c\\d"
        quoted = openshorts._dotenv_value(value)
        self.assertTrue(quoted.startswith('"') and quoted.endswith('"'))
        self.assertNotIn("\n", quoted)

    def test_upsert_preserves_other_env_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("KEEP=1\nGEMINI_API_KEY=old\n", encoding="utf-8")
            settings = {"openshorts_env_file": str(env)}

            path, changed = openshorts.upsert_openshorts_env(
                settings, {"GEMINI_API_KEY": "new-key", "LLM_BASE_URL": "http://llm"}
            )
            self.assertTrue(changed)
            text = path.read_text(encoding="utf-8")
            self.assertIn("KEEP=1", text)
            self.assertIn("GEMINI_API_KEY=", text)
            self.assertNotIn("old", text)
            self.assertIn("LLM_BASE_URL=", text)

            _, changed_again = openshorts.upsert_openshorts_env(
                settings, {"GEMINI_API_KEY": "new-key", "LLM_BASE_URL": "http://llm"}
            )
            self.assertFalse(changed_again)
            self.assertTrue(openshorts.env_has_gemini_key(settings))

    def test_sync_gemini_key_writes_key_and_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "openshorts.env"
            settings = {
                "data_dir": tmp,
                "openshorts_env_file": str(env),
                "openshorts_gemini_key": "AIza-test-key",
                "openshorts_sync_gemini_key": True,
            }
            logs: list[str] = []
            with mock.patch.object(openshorts, "_backend_running", return_value=False):
                self.assertTrue(openshorts.sync_gemini_key(settings, logs.append))
                self.assertFalse(openshorts.sync_gemini_key(settings, logs.append))

            self.assertIn("GEMINI_API_KEY=", env.read_text(encoding="utf-8"))
            marker = Path(tmp) / "state" / "openshorts_gemini.sha256"
            expected = hashlib.sha256(b"AIza-test-key").hexdigest()
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), expected)

    def test_sync_gemini_key_restarts_once_when_key_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / "openshorts.env"
            settings = {
                "data_dir": tmp,
                "openshorts_env_file": str(env),
                "openshorts_gemini_key": "AIza-first",
                "openshorts_sync_gemini_key": True,
            }
            with mock.patch.object(openshorts, "_backend_running", return_value=False):
                openshorts.sync_gemini_key(settings)

            settings["openshorts_gemini_key"] = "AIza-second"
            with (
                mock.patch.object(openshorts, "_backend_running", return_value=True),
                mock.patch.object(openshorts.subprocess, "run") as restart,
                mock.patch.object(
                    openshorts.OpenShortsClient, "health", return_value=True
                ),
            ):
                self.assertTrue(openshorts.sync_gemini_key(settings))
                restart.assert_called_once()
                self.assertEqual(restart.call_args.args[0][1], "restart")

            with mock.patch.object(openshorts, "_backend_running", return_value=True):
                self.assertFalse(openshorts.sync_gemini_key(settings))


class RecoveryTests(unittest.TestCase):
    def _settings(self, tmp: str) -> dict:
        settings = dict(cfg.DEFAULTS)
        settings["data_dir"] = tmp
        return settings

    def _age_job(self, paths: cfg.Paths, story: str) -> None:
        """Backdate ``updated_at`` the way a crashed process would leave it."""

        registry = paths.state / "jobs.json"
        data = store.read_json(registry, {})
        data[story]["updated_at"] = "2020-01-01T00:00:00+00:00"
        store.write_json(registry, data)

    def test_stale_running_job_is_requeued(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(tmp)
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            jobs = store.JobStore(paths.state / "jobs.json")
            job = jobs.create("https://youtu.be/a")
            jobs.update(job["story"], status="downloading")
            self._age_job(paths, job["story"])
            recovered = pipeline.recover_interrupted(settings)
            self.assertEqual(recovered, [job["story"]])
            self.assertEqual(jobs.get(job["story"])["status"], "queued")

    def test_fresh_running_job_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(tmp)
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            jobs = store.JobStore(paths.state / "jobs.json")
            job = jobs.create("https://youtu.be/b")
            jobs.update(job["story"], status="clipping")
            self.assertEqual(pipeline.recover_interrupted(settings), [])
            self.assertEqual(jobs.get(job["story"])["status"], "clipping")

    def test_startup_recovery_ignores_freshness_when_idle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(tmp)
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            jobs = store.JobStore(paths.state / "jobs.json")
            job = jobs.create("https://youtu.be/d")
            jobs.update(job["story"], status="downloading")
            ctx = pipeline.PipelineContext(settings)
            self.assertTrue(pipeline._stages_idle(ctx))
            recovered = pipeline.recover_interrupted(
                settings, stale_seconds=None
            )
            self.assertEqual(recovered, [job["story"]])
            job = jobs.get(job["story"])
            self.assertEqual(job["status"], "queued")
            self.assertIn("Recovered after restart", job["message"])

    def test_stages_idle_is_false_while_a_lock_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(tmp)
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            ctx = pipeline.PipelineContext(settings)
            with store.file_lock(paths.state / "pipeline.lock") as acquired:
                self.assertTrue(acquired)
                self.assertFalse(pipeline._stages_idle(ctx))
            self.assertTrue(pipeline._stages_idle(ctx))

    def test_interrupted_upload_parks_in_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(tmp)
            paths = cfg.paths_for(settings)
            cfg.ensure_dirs(paths)
            jobs = store.JobStore(paths.state / "jobs.json")
            job = jobs.create("https://youtu.be/c")
            jobs.update(job["story"], status="uploading")
            self._age_job(paths, job["story"])
            pipeline.recover_interrupted(settings)
            self.assertEqual(jobs.get(job["story"])["status"], "ready")


class PauseResumeTests(unittest.TestCase):
    """A pause is a deliberate stop that must not throw finished work away."""

    def _ctx(self, tmp: str) -> pipeline.PipelineContext:
        settings = dict(cfg.DEFAULTS)
        settings.update(
            {
                "data_dir": tmp,
                "download_cookies": "",
                "download_cookies_from_browser": "",
            }
        )
        return pipeline.PipelineContext(settings)

    def _age_job(self, paths: cfg.Paths, story: str) -> None:
        registry = paths.state / "jobs.json"
        data = store.read_json(registry, {})
        data[story]["updated_at"] = "2020-01-01T00:00:00+00:00"
        store.write_json(registry, data)

    def _noop(self, *args: object, **kwargs: object) -> None:
        return None

    def _guarded(
        self, ctx: pipeline.PipelineContext, story: str, runner: object
    ) -> dict:
        return pipeline._guarded_run(
            ctx,
            story,
            runner,  # type: ignore[arg-type]
            emit=self._noop,
            progress=self._noop,
            skip_download=False,
        )

    def test_open_shorts_cancellation_becomes_a_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/paused")
            story = job["story"]
            clip = store.short_output_path(ctx.paths, story, 1)
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"clip")
            ctx.store.update(
                story,
                status="clipping",
                pause_requested=True,
                openshorts_job_id="os-9",
                openshorts_chunks=[
                    {
                        "index": 1,
                        "start": 0,
                        "end": 1200,
                        "job_id": "os-1",
                        "clips": 1,
                        "status": "done",
                    }
                ],
            )

            def runner(*args: object, **kwargs: object) -> dict:
                raise openshorts.OpenShortsCancelled(
                    "Cancelled while OpenShorts was working."
                )

            result = self._guarded(ctx, story, runner)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(result["error"], "")
            self.assertFalse(result["pause_requested"])
            self.assertTrue(clip.is_file())
            self.assertEqual(result["openshorts_job_id"], "os-9")
            self.assertEqual(len(result["openshorts_chunks"]), 1)

    def test_plain_cancellation_still_cancels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/stopped")
            story = job["story"]
            ctx.store.update(story, status="downloading", cancel_requested=True)

            def runner(*args: object, **kwargs: object) -> dict:
                raise ingest.DownloadCancelled("Cancelled by user")

            result = self._guarded(ctx, story, runner)
            self.assertEqual(result["status"], "cancelled")

    def test_pause_parks_a_waiting_job_and_resume_requeues_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/waiting")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"fake mp4")
            ctx.store.update(story, status="downloaded")

            result = pipeline.pause(story, settings=ctx.settings)
            self.assertEqual(result["status"], "paused")
            self.assertIsNone(pipeline.next_clippable(ctx))

            resumed = pipeline.resume(story, settings=ctx.settings)
            self.assertEqual(resumed["status"], "downloaded")

    def test_resume_without_an_archive_requeues_the_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/partial")
            story = job["story"]
            ctx.store.update(story, status="paused")

            resumed = pipeline.resume(story, settings=ctx.settings)
            self.assertEqual(resumed["status"], "queued")
            self.assertFalse(resumed["pause_requested"])

    def test_pause_is_a_noop_for_finished_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/done")
            ctx.store.update(job["story"], status="ready")
            self.assertIsNone(pipeline.pause(job["story"], settings=ctx.settings))
            self.assertEqual(ctx.store.get(job["story"])["status"], "ready")

    def test_resume_refuses_a_job_that_is_not_paused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/running")
            ctx.store.update(job["story"], status="clipping")
            with self.assertRaises(ValueError):
                pipeline.resume(job["story"], settings=ctx.settings)

    def test_resume_cancels_a_pause_that_has_not_been_picked_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/keep-going")
            story = job["story"]
            ctx.store.update(story, status="clipping", pause_requested=True)

            result = pipeline.resume(story, settings=ctx.settings)
            self.assertEqual(result["status"], "clipping")
            self.assertFalse(result["pause_requested"])

    def test_cancel_clears_a_pending_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/hurry")
            story = job["story"]
            ctx.store.update(story, status="clipping", pause_requested=True)

            self.assertTrue(pipeline.cancel(story, settings=ctx.settings))
            current = ctx.store.get(story)
            self.assertTrue(current["cancel_requested"])
            self.assertFalse(current["pause_requested"])

    def test_paused_job_is_not_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/stay-paused")
            story = job["story"]
            ctx.store.update(story, status="paused")
            self._age_job(ctx.paths, story)

            self.assertEqual(pipeline.recover_interrupted(ctx.settings), [])
            self.assertEqual(ctx.store.get(story)["status"], "paused")

    def test_recovery_honours_a_pause_requested_before_the_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/crash")
            story = job["story"]
            ctx.store.update(story, status="clipping", pause_requested=True)
            self._age_job(ctx.paths, story)

            recovered = pipeline.recover_interrupted(ctx.settings)
            self.assertEqual(recovered, [story])
            current = ctx.store.get(story)
            self.assertEqual(current["status"], "paused")
            self.assertFalse(current["pause_requested"])


class TwoStageTests(unittest.TestCase):
    """Download and clip stages must be independently runnable."""

    def _ctx(self, tmp: str) -> pipeline.PipelineContext:
        settings = dict(cfg.DEFAULTS)
        settings.update(
            {
                "data_dir": tmp,
                "download_cookies": "",
                "download_cookies_from_browser": "",
            }
        )
        return pipeline.PipelineContext(settings)

    def test_claim_next_takes_oldest_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jobs = store.JobStore(Path(tmp) / "jobs.json")
            first = jobs.create("https://youtu.be/a")
            second = jobs.create("https://youtu.be/b")

            claimed = jobs.claim_next(["queued"], to_status="downloading")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["story"], first["story"])
            self.assertEqual(claimed["status"], "downloading")

            again = jobs.claim_next(["queued"], to_status="downloading")
            self.assertEqual(again["story"], second["story"])
            self.assertIsNone(jobs.claim_next(["queued"]))
            self.assertIsNone(jobs.claim_next(["clipping"]))

    def test_download_stage_reuses_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/x")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            source = job_dir / store.SOURCE_NAME
            source.write_bytes(b"fake mp4")
            store.write_json(
                job_dir / "source.json",
                {"title": "Archived VOD", "channel": "tester", "source_path": str(source)},
            )

            result = pipeline.run_job(story, ctx=ctx, stage="download")
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(result["title"], "Archived VOD")
            self.assertEqual(result["source_path"], str(source))
            self.assertTrue(source.is_file())

    def test_clip_stage_needs_the_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/y")
            story = job["story"]
            ctx.store.update(story, status="downloaded")

            result = pipeline.run_job(story, ctx=ctx, stage="clip")
            self.assertEqual(result["status"], "failed")
            self.assertIn("Re-run the download stage", result["error"])

    def test_run_queue_downloads_while_clipping(self) -> None:
        """The CLI queue must fetch a new VOD during an OpenShorts run."""

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            older = ctx.store.create("https://youtu.be/older")
            newer = ctx.store.create("https://youtu.be/newer")
            ctx.store.update(older["story"], status="downloaded")
            clip_started = threading.Event()
            overlapped = threading.Event()

            def fake_run_job(story: str, *, stage: str = "all", **kwargs: object) -> dict:
                if stage == "download":
                    # If the queue is serial this wait times out and the flag
                    # below stays unset.
                    if clip_started.wait(10):
                        overlapped.set()
                    ctx.store.update(story, status="downloaded")
                else:
                    clip_started.set()
                    ctx.store.update(story, status="ready")
                return ctx.store.get(story) or {}

            with mock.patch.object(pipeline, "run_job", side_effect=fake_run_job):
                done = pipeline.run_queue(settings=ctx.settings)

            self.assertTrue(
                overlapped.is_set(),
                "the download had to wait for the clip run; the queue is serial",
            )
            self.assertEqual(
                {older["story"], newer["story"]}, set(done)
            )

    def test_run_queue_limit_still_clips_the_started_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/only-one")
            calls: list[tuple[str, str]] = []

            def fake_run_job(story: str, *, stage: str = "all", **kwargs: object) -> dict:
                calls.append((story, stage))
                ctx.store.update(
                    story, status="downloaded" if stage == "download" else "ready"
                )
                return ctx.store.get(story) or {}

            with mock.patch.object(pipeline, "run_job", side_effect=fake_run_job):
                pipeline.run_queue(settings=ctx.settings, limit=1)

            self.assertIn((job["story"], "download"), calls)
            self.assertIn((job["story"], "clip"), calls)

    def test_live_worker_does_not_steal_another_processes_clip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/busy")
            ctx.store.update(job["story"], status="clipping")

            self.assertIsNone(pipeline.next_clippable(ctx, include_resumable=False))
            picked = pipeline.next_clippable(ctx)
            self.assertEqual(picked["story"], job["story"])

    def test_next_work_prefers_pending_clips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            clipping = ctx.store.create("https://youtu.be/old")
            ctx.store.update(clipping["story"], status="downloaded")
            queued = ctx.store.create("https://youtu.be/new")

            work = pipeline.next_work(ctx)
            self.assertEqual(work["story"], clipping["story"])
            ctx.store.update(clipping["story"], status="ready")
            work = pipeline.next_work(ctx)
            self.assertEqual(work["story"], queued["story"])

    def test_reclip_keeps_archive_with_the_clip_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            archived = ctx.store.create("https://youtu.be/kept")
            story = archived["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"fake mp4")

            result = pipeline.reclip(story, settings=ctx.settings)
            # No second download pass is needed for a kept archive.
            self.assertEqual(result["status"], "downloaded")

            missing = ctx.store.create("https://youtu.be/gone")
            result = pipeline.reclip(missing["story"], settings=ctx.settings)
            self.assertEqual(result["status"], "queued")

    def test_redownload_drops_the_old_archive_and_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/fresh")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            chunks = job_dir / "chunks"
            chunks.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"old mp4")
            (chunks / "000000-001158.mp4").write_bytes(b"old chunk")

            result = pipeline.redownload(story, settings=ctx.settings)
            self.assertEqual(result["status"], "queued")
            self.assertFalse((job_dir / store.SOURCE_NAME).exists())
            self.assertFalse((chunks / "000000-001158.mp4").exists())

    def test_retry_keeps_finished_clips_and_chunk_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/resume")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"fake mp4")
            clip = store.short_output_path(ctx.paths, story, 1)
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"clip")
            ctx.store.update(
                story,
                status="failed",
                error="[WinError 5] Access is denied",
                openshorts_job_id="job-7",
                openshorts_chunks=[
                    {"index": 1, "start": 0, "end": 1200, "clips": 1, "status": "done"}
                ],
            )

            result = pipeline.retry(story, settings=ctx.settings)
            self.assertEqual(result["status"], "downloaded")
            self.assertEqual(result["error"], "")
            self.assertEqual(result["openshorts_job_id"], "job-7")
            self.assertEqual(len(result["openshorts_chunks"]), 1)
            self.assertTrue(clip.is_file())
            self.assertEqual(clip.read_bytes(), b"clip")

    def test_retry_requeues_the_download_without_an_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/nothing-yet")
            result = pipeline.retry(job["story"], settings=ctx.settings)
            self.assertEqual(result["status"], "queued")

    def test_reclip_forgets_previous_chunk_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/rechunk")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"fake mp4")
            ctx.store.update(
                story,
                openshorts_chunks=[
                    {"index": 1, "start": 0, "end": 1200, "clips": 3, "status": "done"}
                ],
            )
            result = pipeline.reclip(story, settings=ctx.settings)
            self.assertEqual(result["openshorts_chunks"], [])
            self.assertFalse(result["openshorts_job_id"])

    def test_reclip_deletes_every_existing_clip(self) -> None:
        """Re-clip is deliberately destructive; Retry is the safe alternative."""

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._ctx(tmp)
            job = ctx.store.create("https://youtu.be/startover")
            story = job["story"]
            job_dir = ctx.paths.job_dir(story)
            job_dir.mkdir(parents=True)
            (job_dir / store.SOURCE_NAME).write_bytes(b"fake mp4")
            clip = store.short_output_path(ctx.paths, story, 11)
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"clip 11")
            ctx.store.update(story, status="failed", clip_count=1)

            pipeline.reclip(story, settings=ctx.settings)

            self.assertFalse(clip.is_file())
            self.assertFalse(store.metadata_path(ctx.paths, story).is_file())
            self.assertTrue((job_dir / store.SOURCE_NAME).is_file())


class ChunkPlanTests(unittest.TestCase):
    """Long VODs are split into bounded OpenShorts runs."""

    def _settings(self, minutes: float = 90.0) -> dict:
        settings = dict(cfg.DEFAULTS)
        settings["openshorts_chunk_minutes"] = minutes
        return settings

    def test_short_source_is_a_single_range(self) -> None:
        ranges = pipeline.plan_source_ranges(
            {"duration": 1800}, Path("missing.mp4"), self._settings()
        )
        self.assertEqual(ranges, [(0.0, 1800.0)])

    def test_long_source_splits_evenly(self) -> None:
        ranges = pipeline.plan_source_ranges(
            {"duration": 6 * 3600}, Path("missing.mp4"), self._settings()
        )
        self.assertEqual(len(ranges), 4)
        self.assertEqual(ranges[0][0], 0.0)
        self.assertEqual(ranges[-1][1], 6 * 3600)
        for (start, end), (next_start, next_end) in zip(ranges, ranges[1:]):
            self.assertAlmostEqual(end, next_start)
            self.assertAlmostEqual(next_end - next_start, end - start)

    def test_unknown_duration_is_one_whole_range(self) -> None:
        with mock.patch.object(store, "probe_duration", return_value=0.0):
            ranges = pipeline.plan_source_ranges(
                {}, Path("missing.mp4"), self._settings()
            )
        self.assertEqual(ranges, [(0.0, 0.0)])

    def test_probe_fills_in_a_missing_duration(self) -> None:
        with mock.patch.object(store, "probe_duration", return_value=4 * 3600.0):
            ranges = pipeline.plan_source_ranges(
                {}, Path("source.mp4"), self._settings()
            )
        self.assertEqual(len(ranges), 3)
        self.assertEqual(ranges[-1][1], 4 * 3600.0)

    def test_chunk_length_has_a_floor(self) -> None:
        ranges = pipeline.plan_source_ranges(
            {"duration": 3600}, Path("source.mp4"), self._settings(1)
        )
        self.assertEqual(len(ranges), 6)

    def test_chunk_target_clips_shares_and_clamps(self) -> None:
        ranges = [(0.0, 3600.0), (3600.0, 7200.0)]
        self.assertEqual(pipeline._chunk_target_clips(10, 0, 3600, ranges), 5)
        self.assertIsNone(pipeline._chunk_target_clips(None, 0, 3600, ranges))
        self.assertIsNone(pipeline._chunk_target_clips(0, 0, 3600, ranges))
        self.assertEqual(
            pipeline._chunk_target_clips(2, 0, 60, [(0, 60), (60, 7200)]), 1
        )
        self.assertEqual(pipeline._chunk_target_clips(1000, 0, 10, [(0, 10)]), 15)

    def test_clip_records_keep_counting_across_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            records = openshorts.build_clip_records(
                [{"title": "a"}, {"title": "b"}],
                paths=paths,
                story="story_1",
                default_title="t",
                job_id="j",
                offset=3,
            )
            self.assertEqual([record["part"] for record in records], [4, 5])
            self.assertEqual(Path(records[0]["path"]).name, "story_1_short_04.mp4")

    def test_download_clips_renumbers_after_a_failure(self) -> None:
        class FakeClient:
            def download_clip(self, clip, destination):  # noqa: ANN001
                if clip["title"] == "bad":
                    raise openshorts.OpenShortsError("boom")
                target = Path(destination)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"clip")
                return target

        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            logs: list[str] = []
            records = pipeline._download_clips(
                FakeClient(),
                [{"title": "a"}, {"title": "bad"}, {"title": "c"}],
                paths=paths,
                story="story_1",
                title="t",
                job_id="j",
                offset=0,
                progress=lambda *_args: None,
                emit=logs.append,
                check=lambda: None,
            )
            self.assertEqual([record["part"] for record in records], [1, 2])
            self.assertTrue(store.short_output_path(paths, "story_1", 1).is_file())
            self.assertTrue(store.short_output_path(paths, "story_1", 2).is_file())
            self.assertFalse(store.short_output_path(paths, "story_1", 3).exists())
            self.assertTrue(any("Skipping clip 2" in line for line in logs))

    def test_existing_clip_records_resume_a_contiguous_library(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            folder = paths.library / "story_1" / store.SHORTS_DIR_NAME
            folder.mkdir(parents=True)
            for part in (1, 2):
                store.short_output_path(paths, "story_1", part).write_bytes(b"clip")
            store.write_clip_metadata(
                paths,
                "story_1",
                video=folder / "final_video.mp4",
                title="t",
                clips=[
                    {"part": 1, "title": "one", "path": "x"},
                    {"part": 2, "title": "two", "path": "y"},
                ],
            )
            records = pipeline._existing_clip_records(paths, "story_1")
            self.assertEqual([record["title"] for record in records], ["one", "two"])
            self.assertEqual([record["part"] for record in records], [1, 2])

            # A gap means the library cannot be trusted; start over.
            store.short_output_path(paths, "story_1", 1).unlink()
            self.assertEqual(pipeline._existing_clip_records(paths, "story_1"), [])


    def test_prepare_chunk_reuses_an_existing_cut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            folder = paths.job_dir("story_1") / "chunks"
            folder.mkdir(parents=True)
            existing = folder / "000000-005400.mp4"
            existing.write_bytes(b"chunk")
            with mock.patch.object(pipeline.subprocess, "run") as run:
                path = pipeline._prepare_chunk(
                    "story_1", paths, Path(tmp) / "source.mp4", 0, 5400, lambda _l: None
                )
            self.assertEqual(path, existing)
            run.assert_not_called()

    def test_prepare_chunk_cuts_a_range_with_a_stream_copy(self) -> None:
        calls: list[list[str]] = []

        def fake_run(command, **kwargs):  # noqa: ANN001
            calls.append(list(command))
            target = Path(command[-1])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"cut")
            return mock.Mock(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            source = Path(tmp) / "source.mp4"
            source.write_bytes(b"source")
            logs: list[str] = []
            with mock.patch.object(pipeline.subprocess, "run", side_effect=fake_run):
                path = pipeline._prepare_chunk(
                    "story_1", paths, source, 5400, 10800, logs.append
                )
            self.assertEqual(path.name, "005400-010800.mp4")
            self.assertTrue(path.is_file())
            # The temp file must keep an .mp4 suffix so ffmpeg can pick a muxer.
            self.assertFalse(path.with_name(path.stem + ".part.mp4").exists())
        command = calls[0]
        self.assertIn("-ss", command)
        self.assertEqual(command[command.index("-ss") + 1], "5400.000")
        self.assertEqual(command[command.index("-t") + 1], "5400.000")
        self.assertEqual(command[command.index("-c") + 1], "copy")
        self.assertEqual(command[-2], "make_zero")
        self.assertEqual(Path(command[-1]), path.with_name(path.stem + ".part.mp4"))
        self.assertTrue(any("Cutting 1:30-3:00" in line for line in logs))

    def test_discard_chunk_removes_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chunk = Path(tmp) / "000000-005400.mp4"
            chunk.write_bytes(b"chunk")
            partial = Path(tmp) / "000000-005400.part.mp4"
            partial.write_bytes(b"half")
            logs: list[str] = []
            pipeline._discard_chunk(chunk, logs.append)
            self.assertFalse(chunk.exists())
            self.assertFalse(partial.exists())
            pipeline._discard_chunk(chunk, logs.append)  # missing is fine

    def test_clock_formats_hours_and_minutes(self) -> None:
        self.assertEqual(pipeline._clock(0), "0:00")
        self.assertEqual(pipeline._clock(3599.9), "0:59")
        self.assertEqual(pipeline._clock(5400), "1:30")
        self.assertEqual(pipeline._clock(-5), "0:00")


class IngestModeTests(unittest.TestCase):
    """The local archive is preferred over a second OpenShorts download."""

    class FakeClient:
        def __init__(self, too_large: bool = False) -> None:
            self.too_large = too_large
            self.calls: list[str] = []

        def submit_file(self, source, options, emit) -> str:  # noqa: ANN001
            self.calls.append("file")
            if self.too_large:
                raise openshorts.OpenShortsTooLarge("source is too big")
            return "job-from-file"

        def submit_url(self, url, options, emit) -> str:  # noqa: ANN001
            self.calls.append("url")
            return "job-from-url"

    def _settings(self, tmp: str, mode: str) -> dict:
        settings = dict(cfg.DEFAULTS)
        settings.update(
            {
                "data_dir": tmp,
                "download_cookies": "",
                "download_cookies_from_browser": "",
                "openshorts_sync_cookies": False,
                "openshorts_input": mode,
            }
        )
        return settings

    def _submit(self, tmp: str, mode: str, client) -> tuple[str, list[str]]:
        settings = self._settings(tmp, mode)
        paths = make_paths(Path(tmp))
        logs: list[str] = []
        job_id = pipeline.submit_to_openshorts(
            client,
            source=Path(tmp) / "source.mp4",
            url="https://youtu.be/abc",
            options={},
            settings=settings,
            paths=paths,
            emit=logs.append,
        )
        return job_id, logs

    def test_default_mode_uploads_the_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(cfg.DEFAULTS["openshorts_input"], "file")
            client = self.FakeClient()
            job_id, _ = self._submit(tmp, "file", client)
            self.assertEqual(job_id, "job-from-file")
            self.assertEqual(client.calls, ["file"])

    def test_url_mode_never_touches_the_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self.FakeClient()
            job_id, _ = self._submit(tmp, "url", client)
            self.assertEqual(job_id, "job-from-url")
            self.assertEqual(client.calls, ["url"])

    def test_auto_falls_back_when_the_upload_is_too_large(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self.FakeClient(too_large=True)
            job_id, logs = self._submit(tmp, "auto", client)
            self.assertEqual(job_id, "job-from-url")
            self.assertEqual(client.calls, ["file", "url"])
            self.assertTrue(any("Falling back to URL" in line for line in logs))

    def test_unknown_mode_is_treated_as_file(self) -> None:
        self.assertEqual(
            pipeline.resolve_ingest_mode({"openshorts_input": "ftp"}), "file"
        )
        self.assertEqual(pipeline.resolve_ingest_mode({}), "file")
        self.assertEqual(
            pipeline.resolve_ingest_mode({"openshorts_input": "AUTO"}), "auto"
        )


class HashtagParsingTests(unittest.TestCase):
    def test_keywords_join_title_and_hook_without_repeating(self) -> None:
        self.assertEqual(
            hashtag_gen.keywords_for("GTA 6 review", "GTA 6 review"),
            "GTA 6 review",
        )
        self.assertEqual(
            hashtag_gen.keywords_for("GTA 6 review", "shocking take"),
            "GTA 6 review, shocking take",
        )

    def test_parse_response_handles_array_objects_and_strings(self) -> None:
        cases = [
            (["#Gaming #GamerLife #gaming"], ["#Gaming", "#GamerLife"]),
            ([{"text": "#gaming, #GTA6."}], ["#gaming", "#GTA6"]),
            ({"data": {"hashtags": ["#Gaming", "#GTA6"]}}, ["#Gaming", "#GTA6"]),
            ('"#Gaming #GTA6"', ["#Gaming", "#GTA6"]),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(hashtag_gen.parse_response(payload), expected)

    def test_extract_hashtags_strips_punctuation_and_dedupes(self) -> None:
        self.assertEqual(
            hashtag_gen.extract_hashtags("#One, #two! #ONE #three؟"),
            ["#One", "#two", "#three"],
        )

    def test_append_hashtags_keeps_existing_ones_and_adds_missing(self) -> None:
        text = "Great clip #Gaming."
        result = hashtag_gen.append_hashtags(text, ["#gaming", "#GTA6"])
        self.assertEqual(result, "Great clip #Gaming.\n\n#GTA6")

        same = hashtag_gen.append_hashtags("#Gaming #gamer", ["#gaming", "#GTA6"])
        self.assertEqual(same, "#Gaming #gamer #GTA6")

    def test_tags_from_hashtags_and_limit(self) -> None:
        tags = hashtag_gen.tags_from_hashtags(["#Gaming", "#GTA6", "gaming"])
        self.assertEqual(tags, ["Gaming", "GTA6"])
        self.assertEqual(hashtag_gen.format_tags(tags), "Gaming,GTA6")
        self.assertLessEqual(
            len(hashtag_gen.format_tags(["x" * 40] * 30)), 500
        )


class FakeVeedResponse:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def __enter__(self) -> "FakeVeedResponse":
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")


class HashtagCacheTests(unittest.TestCase):
    def test_generate_caches_per_clip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            paths.state.mkdir(parents=True, exist_ok=True)
            settings = dict(cfg.DEFAULTS)
            payload = ["#Gaming #GTA6 #gaming"]

            with mock.patch(
                "hashtags.urllib.request.urlopen",
                return_value=FakeVeedResponse(payload),
            ) as opener:
                first = hashtag_gen.generate_for_clip(
                    paths,
                    settings,
                    story="story_1",
                    part=1,
                    title="GTA 6 review",
                    hook="shocking take",
                )
                second = hashtag_gen.generate_for_clip(
                    paths,
                    settings,
                    story="story_1",
                    part=1,
                    title="GTA 6 review",
                    hook="shocking take",
                )
                self.assertEqual(opener.call_count, 1)

            self.assertEqual(first, (["#Gaming", "#GTA6"], ["Gaming", "GTA6"]))
            self.assertEqual(second, first)
            cache = json.loads((paths.state / "hashtags.json").read_text("utf-8"))
            self.assertEqual(len(cache), 1)
            self.assertTrue(next(iter(cache.values()))["hashtags"])

    def test_rejected_hook_falls_back_to_title_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            paths.state.mkdir(parents=True, exist_ok=True)
            logs: list[str] = []
            rejected = HTTPError(
                "https://example.test",
                400,
                "Bad Request",
                {},
                BytesIO(b'{"message":"The prompt contains offensive content"}'),
            )
            with mock.patch(
                "hashtags.urllib.request.urlopen",
                side_effect=[rejected, FakeVeedResponse(["#TitleOnly"])],
            ) as opener:
                hashtags, tags = hashtag_gen.generate_for_clip(
                    paths,
                    dict(cfg.DEFAULTS),
                    story="story_1",
                    part=1,
                    title="A clean title",
                    hook="an offensive hook",
                    log=logs.append,
                )
            self.assertEqual(opener.call_count, 2)
            self.assertEqual(hashtags, ["#TitleOnly"])
            self.assertEqual(tags, ["TitleOnly"])
            self.assertTrue(any("retrying" in line for line in logs))
            cache = json.loads((paths.state / "hashtags.json").read_text("utf-8"))
            self.assertEqual(next(iter(cache.values()))["keywords"], "A clean title")

    def test_provider_failure_is_not_fatal_or_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            paths.state.mkdir(parents=True, exist_ok=True)
            logs: list[str] = []
            with mock.patch(
                "hashtags.urllib.request.urlopen",
                side_effect=OSError("offline"),
            ):
                result = hashtag_gen.generate_for_clip(
                    paths,
                    dict(cfg.DEFAULTS),
                    story="story_1",
                    part=2,
                    title="Title",
                    hook="Hook",
                    log=logs.append,
                )
            self.assertEqual(result, ([], []))
            self.assertTrue(any("offline" in line for line in logs))
            self.assertFalse((paths.state / "hashtags.json").exists())


class HashtagEnrichmentTests(unittest.TestCase):
    @staticmethod
    def metadata(paths: cfg.Paths) -> None:
        store.write_json(
            store.metadata_path(paths, "story_1"),
            {
                "backend": "openshorts",
                "clips": [
                    {
                        "part": 1,
                        "title": "AI title",
                        "hook": "AI hook",
                        "description": "Opening line #OldTag.",
                        "tiktok_caption": "Opening line #OldTag.",
                    }
                ],
            },
        )

    def test_enrich_metadata_adds_hashtags_tags_and_appends_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self.metadata(paths)

            with mock.patch(
                "hashtags.generate_for_clip",
                return_value=(["#OldTag", "#Gaming"], ["OldTag", "Gaming"]),
            ) as generate:
                first = hashtag_gen.enrich_metadata(
                    paths, dict(cfg.DEFAULTS), "story_1"
                )
                second = hashtag_gen.enrich_metadata(
                    paths, dict(cfg.DEFAULTS), "story_1"
                )
                self.assertEqual(generate.call_count, 1)

            clip = first["clips"][0]
            self.assertEqual(clip["hashtags"], ["#OldTag", "#Gaming"])
            self.assertEqual(clip["hashtags_source"], "veed")
            self.assertEqual(clip["tags"], ["OldTag", "Gaming"])
            self.assertIn("#Gaming", clip["description"])
            self.assertIn("#Gaming", clip["tiktok_caption"])
            self.assertEqual(second["clips"][0]["description"], clip["description"])
            self.assertEqual(
                clip["description"].count("#Gaming"), 1
            )

    def test_disabled_generation_keeps_existing_hashtags_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self.metadata(paths)
            settings = dict(cfg.DEFAULTS)
            settings["generate_hashtags"] = False

            with mock.patch("hashtags.generate_for_clip") as generate:
                result = hashtag_gen.enrich_metadata(paths, settings, "story_1")
                generate.assert_not_called()

            clip = result["clips"][0]
            self.assertEqual(clip["hashtags"], ["#OldTag"])
            self.assertEqual(clip["tags"], ["OldTag"])

    def test_enrich_metadata_credits_source_channel_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            self.metadata(paths)
            jobs = store.JobStore(paths.state / "jobs.json")
            jobs.create("https://www.youtube.com/watch?v=abc", story="story_1")
            jobs.update(
                "story_1",
                channel="@TmarTn2",
                url="https://www.youtube.com/watch?v=abc",
            )
            settings = dict(cfg.DEFAULTS)

            with mock.patch(
                "hashtags.generate_for_clip", return_value=(["#Gaming"], ["Gaming"])
            ):
                result = hashtag_gen.enrich_metadata(paths, settings, "story_1")

            clip = result["clips"][0]
            self.assertEqual(clip["title"], "AI title | @TmarTn2")
            self.assertIn("Source: @TmarTn2 — https://www.youtube.com/watch?v=abc", clip["description"])
            self.assertIn("Source: @TmarTn2", clip["tiktok_caption"])
            self.assertIn("#TmarTn2", clip["hashtags"])
            self.assertIn("TmarTn2", clip["tags"])
            self.assertEqual(result["source_channel"], "TmarTn2")
            self.assertEqual(result["source_url"], "https://www.youtube.com/watch?v=abc")

            again = hashtag_gen.enrich_metadata(paths, settings, "story_1")
            again_clip = again["clips"][0]
            self.assertEqual(again_clip["title"], clip["title"])
            self.assertEqual(
                again_clip["description"].count("Source: @TmarTn2"), 1
            )

    def test_credit_helpers_handle_handles_and_long_titles(self) -> None:
        self.assertEqual(hashtag_gen.channel_handle(" @TmarTn2 "), "TmarTn2")
        self.assertEqual(hashtag_gen.channel_hashtag("@TmarTn2"), "#TmarTn2")
        self.assertEqual(hashtag_gen.channel_hashtag("Two Words"), "#TwoWords")
        self.assertEqual(
            hashtag_gen.credit_title("Short title", "@TmarTn2"),
            "Short title | @TmarTn2",
        )
        long_title = "x" * 100
        credited = hashtag_gen.credit_title(long_title, "@TmarTn2")
        self.assertEqual(len(credited), 100)
        self.assertTrue(credited.endswith("| @TmarTn2"))
        self.assertEqual(
            hashtag_gen.credit_description("Line", "", ""),
            "Line",
        )


class UploadViewMetadataTests(unittest.TestCase):
    def test_build_upload_view_enriches_selected_stories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(Path(tmp))
            story_dir = paths.library / "story_1" / "shorts"
            story_dir.mkdir(parents=True)
            (story_dir / "metadata.json").write_text("{}", encoding="utf-8")
            settings = dict(cfg.DEFAULTS)

            with mock.patch(
                "upload.hashtag_gen.enrich_metadata"
            ) as enrich:
                upload.build_upload_view(
                    paths, ["story_1"], settings=settings
                )
                enrich.assert_called_once()
                self.assertEqual(enrich.call_args.args[2], "story_1")


class ScheduleSettingsTests(unittest.TestCase):
    def test_clipper_owns_8766_and_flow_owns_8765(self) -> None:
        self.assertEqual(cfg.DEFAULTS["http_port"], 8766)

    def test_default_is_three_shorts_per_day(self) -> None:
        self.assertEqual(cfg.DEFAULTS["shorts_per_day"], 3)
        self.assertEqual(cfg.as_int(cfg.DEFAULTS["shorts_per_day"], 1), 3)

    def test_upload_fallback_is_also_three_shorts_per_day(self) -> None:
        with mock.patch.object(
            upload, "account_settings", return_value=({}, "")
        ), mock.patch.object(upload.cfg, "paths_for", return_value=object()), \
                mock.patch.object(upload.cfg, "ensure_dirs"), \
                mock.patch.object(upload, "finished_stories", return_value=[]):
            summary = upload.run_uploads({}, platforms="youtube,tiktok")
        self.assertEqual(summary["shorts_per_day"], 3)


class PublishedShortsTests(unittest.TestCase):
    @staticmethod
    def settings(root: Path) -> dict[str, Any]:
        return {"data_dir": str(root), "flow_dir": str(root)}

    @staticmethod
    def manifests(root: Path) -> None:
        output = root / "output"
        output.mkdir(parents=True, exist_ok=True)
        store.write_json(
            output / "youtube_shorts_uploads.json",
            {
                "story_1": {
                    "title": "First story",
                    "scheduled_at": "2026-11-20 10:00:00",
                    "parts": [
                        {
                            "part": 1,
                            "title": "First Short",
                            "status": "scheduled",
                            "scheduled_at": "2026-11-20 10:00:00",
                            "video_id": "abc123",
                        },
                        {
                            "part": 2,
                            "title": "Second Short",
                            "status": "uploaded",
                            "scheduled_at": "2026-11-21 10:00:00",
                        },
                    ],
                }
            },
        )
        store.write_json(
            output / "tiktok_shorts_uploads.json",
            {
                "story_2": {
                    "title": "TikTok story",
                    "parts": [
                        {
                            "part": 1,
                            "title": "TikTok Short",
                            "status": "scheduled",
                            "scheduled_at": "2026-11-19 10:00:00",
                        }
                    ],
                }
            },
        )

    def test_load_and_filter_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            settings = self.settings(root)
            rows = published.load_rows(settings, "all")
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["platform"], "tiktok")
            self.assertEqual(
                [row["part"] for row in published.load_rows(settings, ["youtube"])],
                [1, 2],
            )
            filtered = published.filter_rows(
                rows, platform="youtube", status="scheduled", query="first short"
            )
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["video_id"], "abc123")

    def test_clipper_manifest_wins_over_flow_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            state = root / "state"
            state.mkdir(parents=True, exist_ok=True)
            store.write_json(
                state / "youtube_shorts_uploads.json",
                {
                    "story_clipper": {
                        "title": "Clipper story",
                        "parts": [
                            {
                                "part": 1,
                                "title": "Saved on D drive",
                                "status": "scheduled",
                                "scheduled_at": "2026-11-22 08:30:00",
                            }
                        ],
                    }
                },
            )
            settings = self.settings(root)
            rows = published.load_rows(settings, ["youtube"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["story"], "story_clipper")
            self.assertEqual(rows[0]["source"], "clipper")
            self.assertEqual(rows[0]["scheduled_at"], "2026-11-22 08:30:00")

    def test_library_rows_lists_local_clips_with_schedule_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            clip_dir = root / "library" / "story_1" / "shorts"
            clip_dir.mkdir(parents=True, exist_ok=True)
            clip = clip_dir / "story_1_short_01.mp4"
            clip.write_bytes(b"fake mp4")
            store.write_clip_metadata(
                make_paths(root),
                "story_1",
                video=root / "jobs" / "story_1" / "source.mp4",
                title="First story",
                clips=[{"part": 1, "title": "Local clip", "score": 9}],
            )
            settings = self.settings(root)
            rows = published.library_rows(settings)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "Local clip")
            self.assertEqual(rows[0]["status"], "scheduled")
            self.assertEqual(rows[0]["part"], 1)
            self.assertTrue(rows[0]["media"].startswith("/media/"))

    def test_review_keep_and_unreview_update_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            clip = root / "library" / "story_1" / "shorts" / "story_1_short_01.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"fake mp4")
            paths = make_paths(root)
            store.write_clip_metadata(
                paths,
                "story_1",
                video=root / "jobs" / "story_1" / "source.mp4",
                title="First story",
                clips=[{"part": 1, "title": "Local clip", "score": 9}],
            )
            settings = self.settings(root)

            changed = published.review_clip(settings, "story_1", 1, "keep")
            self.assertEqual(changed["review"], "kept")
            self.assertFalse(changed["deleted"])
            self.assertTrue(clip.is_file())
            row = published.library_rows(settings)[0]
            self.assertEqual(row["review"], "kept")
            self.assertTrue(row["reviewed_at"])

            published.review_clip(settings, "story_1", 1, "unreview")
            row = published.library_rows(settings)[0]
            self.assertEqual(row["review"], "")
            self.assertEqual(row["reviewed_at"], "")

    def test_review_delete_removes_clip_and_skips_upload_planning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            clip = root / "library" / "story_1" / "shorts" / "story_1_short_01.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"fake mp4")
            paths = make_paths(root)
            store.write_clip_metadata(
                paths,
                "story_1",
                video=root / "jobs" / "story_1" / "source.mp4",
                title="First story",
                clips=[{"part": 1, "title": "Local clip", "score": 9}],
            )
            settings = self.settings(root)
            self.assertEqual(upload.finished_stories(paths), ["story_1"])

            changed = published.review_clip(settings, "story_1", 1, "delete")

            self.assertTrue(changed["deleted"])
            self.assertEqual(changed["review"], "deleted")
            self.assertFalse(clip.is_file())
            self.assertEqual(published.library_rows(settings), [])
            self.assertEqual(upload.finished_stories(paths), [])
            metadata = store.load_clip_metadata(paths, "story_1") or {}
            self.assertEqual(metadata["clips"][0]["review"], "deleted")

    def test_review_rejects_bad_story_part_and_action(self) -> None:
        settings = self.settings(Path("."))
        with self.assertRaises(ValueError):
            published.review_clip(settings, "../escape", 1, "keep")
        with self.assertRaises(ValueError):
            published.review_clip(settings, "story_1", 0, "keep")
        with self.assertRaises(ValueError):
            published.review_clip(settings, "story_1", 1, "explode")

    def test_review_delete_works_for_a_file_only_part(self) -> None:
        """A download can land before OpenShorts rewrites the manifest."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            paths = make_paths(root)
            clip = root / "library" / "story_1" / "shorts" / "story_1_short_07.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"fake mp4")
            store.write_clip_metadata(
                paths,
                "story_1",
                video=root / "jobs" / "story_1" / "source.mp4",
                title="First story",
                clips=[{"part": 1, "title": "Older clip", "score": 9}],
            )
            settings = self.settings(root)
            self.assertEqual([row["part"] for row in published.library_rows(settings)], [7])

            changed = published.review_clip(settings, "story_1", 7, "delete")

            self.assertTrue(changed["deleted"])
            self.assertFalse(clip.is_file())
            metadata = store.load_clip_metadata(paths, "story_1") or {}
            record = next(
                item for item in metadata["clips"] if int(item.get("part") or 0) == 7
            )
            self.assertEqual(record["review"], "deleted")

    def test_review_keep_works_without_any_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            clip = root / "library" / "story_1" / "shorts" / "story_1_short_03.mp4"
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"fake mp4")
            settings = self.settings(root)

            changed = published.review_clip(settings, "story_1", 3, "keep")

            self.assertEqual(changed["review"], "kept")
            self.assertTrue(clip.is_file())
            row = next(row for row in published.library_rows(settings) if row["part"] == 3)
            self.assertEqual(row["review"], "kept")

    def test_manual_status_corrects_stale_manifest_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            state = root / "state"
            state.mkdir(parents=True, exist_ok=True)
            store.write_json(
                state / "youtube_shorts_uploads.json",
                {
                    "story_1": {
                        "story": "story_1",
                        "status": "scheduled",
                        "parts": [
                            {
                                "part": 1,
                                "title": "First Short",
                                "status": "scheduled",
                                "scheduled_at": "2026-11-19 10:00:00",
                            },
                            {
                                "part": 2,
                                "title": "Failed Short",
                                "status": "failed",
                                "error": "YouTube did not confirm the schedule",
                            },
                        ],
                    }
                },
            )
            settings = self.settings(root)
            rows = published.load_rows(settings, ["youtube"])
            items = [
                {"story": row["story"], "part": row["part"], "platform": row["platform"], "source": row["source"]}
                for row in rows
            ]

            changed = published.set_manual_status(
                settings,
                items,
                "published",
                video_url="https://youtube.com/watch?v=live123",
            )

            self.assertEqual(len(changed), 2)
            updated = published.load_rows(settings, ["youtube"])
            self.assertEqual([row["status"] for row in updated], ["published", "published"])
            self.assertEqual(updated[0]["video_url"], "https://youtube.com/watch?v=live123")
            manifest = store.read_json(state / "youtube_shorts_uploads.json", {})
            self.assertEqual(manifest["story_1"]["status"], "published")
            self.assertNotIn("error", manifest["story_1"]["parts"][1])
            self.assertTrue(
                any(
                    p.name.startswith("youtube_shorts_uploads.json.bak-")
                    for p in state.iterdir()
                )
            )

    def test_date_helpers_and_plan_slots(self) -> None:
        self.assertEqual(published.normalize_platform("youtube_shorts"), "youtube")
        self.assertEqual(published.parse_when("2026-11-20 10:00").minute, 0)
        self.assertEqual(
            published.start_datetime("2026-11-20", "10:30").strftime("%Y-%m-%d %H:%M"),
            "2026-11-20 10:30",
        )
        with self.assertRaises(ValueError):
            published.start_datetime("20-11-2026", "10:00")
        with self.assertRaises(ValueError):
            published.parse_when("not a date")

        rows = [{"story": "story_1", "part": 1, "title": "One"}]
        plan = published.plan_slots(rows, datetime(2026, 11, 20, 10), 2)
        self.assertEqual(
            published.public_plan(plan)[0]["scheduled_at"], "2026-11-20 10:00"
        )
        more = published.plan_slots(rows * 2, datetime(2026, 11, 20, 10), 1)
        self.assertEqual(more[1]["slot"].date().isoformat(), "2026-11-21")

    def test_update_manifest_changes_only_the_selected_part(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifests(root)
            settings = self.settings(root)
            row = {
                "story": "story_1",
                "part": 2,
                "scheduled_at": "2026-11-21 10:00:00",
            }
            slot = datetime(2026, 11, 25, 10, 0)
            backup = published.update_manifest(
                settings,
                row,
                slot,
                {"status": "scheduled", "video_id": "xyz789", "video_url": "url"},
            )
            self.assertIsNotNone(backup)
            self.assertTrue(Path(backup).is_file())
            manifest = store.read_json(
                published.manifest_path(settings, "youtube"), {}
            )
            parts = manifest["story_1"]["parts"]
            self.assertEqual(parts[1]["video_id"], "xyz789")
            self.assertEqual(parts[1]["scheduled_date"], "2026-11-25")
            self.assertEqual(parts[0]["video_id"], "abc123")
            self.assertEqual(parts[0]["scheduled_at"], "2026-11-20 10:00:00")

    def test_reschedule_dry_run_with_explicit_slot(self) -> None:
        row = {
            "story": "story_1",
            "part": 1,
            "platform": "youtube",
            "title": "First Short",
            "status": "scheduled",
            "scheduled_at": "2026-11-20 10:00:00",
            "video_id": "abc123",
        }
        slot = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d %H:%M")
        with (
            mock.patch.object(published, "load_rows", return_value=[row]),
            mock.patch.object(published, "_open_studio") as studio,
        ):
            summary = published.reschedule(
                self.settings(Path("unused")), story="story_1", part=1, when=slot
            )
            studio.assert_not_called()
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["plan"][0]["scheduled_at"], slot)

    def test_reschedule_bulk_dry_run_only_plans_editable_videos(self) -> None:
        rows = [
            {"story": "story_1", "part": 1, "title": "One", "platform": "youtube"},
            {"story": "story_1", "part": 2, "title": "Two", "platform": "youtube"},
        ]
        videos = [
            {"video_id": "one", "title": "One", "state": "Scheduled", "visibility": "Public"},
            {"video_id": "two", "title": "Two", "state": "Published", "visibility": "Public"},
        ]
        inplace = mock.MagicMock()
        inplace.read_videos.return_value = videos
        inplace.is_editable.side_effect = lambda video: video["state"] == "Scheduled"
        uploader = mock.MagicMock()
        uploader.page = None  # exercise the offline fallback, not the live tab scan
        with (
            mock.patch.object(published, "load_rows", return_value=rows),
            mock.patch.object(
                published,
                "_open_studio",
                return_value=(mock.MagicMock(), inplace, uploader),
            ),
        ):
            summary = published.reschedule(
                self.settings(Path("unused")),
                start_date="2026-11-20",
                publish_time="10:00",
            )
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["plan"][0]["story"], "story_1")
        self.assertEqual(summary["plan"][0]["part"], 1)

    def test_reschedule_apply_reuses_youtube_uploader(self) -> None:
        row = {
            "story": "story_1",
            "part": 1,
            "platform": "youtube",
            "title": "First Short",
            "status": "scheduled",
            "scheduled_at": "2026-11-20 10:00:00",
            "video_id": "abc123",
        }
        videos = [
            {
                "video_id": "abc123",
                "title": "First Short",
                "state": "Scheduled",
                "visibility": "Public",
            }
        ]
        slot = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
        yt = mock.MagicMock()
        inplace = mock.MagicMock()
        inplace.read_videos.return_value = videos
        inplace.is_editable.return_value = True
        uploader = mock.MagicMock()
        uploader.page = None  # exercise the offline fallback, not the live tab scan
        uploader.schedule_existing_video.return_value = {
            "status": "scheduled",
            "scheduled_at": slot + ":00",
            "video_id": "abc123",
            "video_url": "https://youtu.be/abc123",
        }
        with (
            mock.patch.object(published, "load_rows", return_value=[row]),
            mock.patch.object(
                published, "_open_studio", return_value=(yt, inplace, uploader)
            ),
            mock.patch.object(
                published, "update_manifest", return_value=Path("backup.json")
            ) as update,
        ):
            summary = published.reschedule(
                self.settings(Path("unused")),
                story="story_1",
                part=1,
                when=slot,
                apply=True,
            )

        self.assertFalse(summary["dry_run"])
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["failed"], 0)
        uploader.schedule_existing_video.assert_called_once()
        self.assertEqual(
            uploader.schedule_existing_video.call_args.args[0], "abc123"
        )
        self.assertEqual(
            uploader.schedule_existing_video.call_args.kwargs["expected_title"],
            "First Short",
        )
        update.assert_called_once()
        uploader.close.assert_called_once()

    def test_open_studio_uses_clipper_youtube_profile_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp) / "flow"
            flow.mkdir(parents=True, exist_ok=True)
            (flow / "youtube_uploader.py").write_text("", encoding="utf-8")
            settings = {
                "data_dir": tmp,
                "flow_dir": str(flow),
                "cdp_url": "http://127.0.0.1:9222",
                "youtube_cdp_url": "http://127.0.0.1:9231",
            }
            self.assertEqual(
                published.flow_cdp_url(settings), "http://127.0.0.1:9231"
            )
            fake_yt = mock.MagicMock()
            fake_yt.YouTubeStudioUploader.return_value = mock.MagicMock()
            with (
                mock.patch.object(upload, "prepare_flow", return_value=flow),
                mock.patch.object(sys, "path", list(sys.path)),
                mock.patch.dict(
                    sys.modules,
                    {
                        "youtube_uploader": fake_yt,
                        "reschedule_youtube_inplace": mock.MagicMock(),
                    },
                ),
            ):
                published._open_studio(settings)
                published._open_studio(settings, "http://127.0.0.1:9555")
            self.assertEqual(
                fake_yt.YouTubeStudioUploader.call_args_list[0].kwargs["cdp_url"],
                "http://127.0.0.1:9231",
            )
            self.assertEqual(
                fake_yt.YouTubeStudioUploader.call_args_list[1].kwargs["cdp_url"],
                "http://127.0.0.1:9555",
            )

    def test_read_shorts_videos_clicks_shorts_tab_and_parses_rows(self) -> None:
        class FakeElement:
            def __init__(self, text: str = "", href: str = "") -> None:
                self._text = text
                self._href = href
                self.clicked = False

            def inner_text(self, timeout: int | None = None) -> str:
                return self._text

            def get_attribute(self, name: str, timeout: int | None = None) -> str:
                return self._href

            def click(self, timeout: int | None = None) -> None:
                self.clicked = True

        class FakeLocator:
            def __init__(self, items: list[FakeElement]) -> None:
                self._items = items
                self.first = items[0] if items else FakeElement()

            def count(self) -> int:
                return len(self._items)

            def nth(self, index: int) -> FakeElement:
                return self._items[index]

            def get_attribute(
                self, name: str, timeout: int | None = None
            ) -> str:
                return self.first.get_attribute(name, timeout=timeout)

        class FakeRow(FakeElement):
            def __init__(self, text: str, href: str) -> None:
                super().__init__(text)
                self._title = FakeElement(href=href)

            def locator(self, selector: str) -> FakeLocator:
                assert selector == "a#video-title"
                return FakeLocator([self._title])

        class FakePage:
            def __init__(
                self,
                url: str,
                tabs: list[FakeElement],
                rows: list[FakeRow],
            ) -> None:
                self.url = url
                self.tabs = tabs
                self.rows = rows
                self.visits: list[str] = []

            def goto(self, url: str, **_kwargs: Any) -> None:
                self.url = url
                self.visits.append(url)

            def wait_for_timeout(self, _ms: int) -> None:
                return None

            def locator(self, selector: str) -> FakeLocator:
                if selector == "tp-yt-paper-tab":
                    return FakeLocator(self.tabs)
                if selector == "ytcp-video-row":
                    return FakeLocator(self.rows)
                return FakeLocator([])

        tabs = [FakeElement("Videos"), FakeElement("Shorts")]
        rows = [
            FakeRow(
                "Thumb\nFirst Short\nPublic\nNov 20, 2026\nScheduled",
                "/video/short1/edit",
            ),
            FakeRow(
                "Thumb\nDuplicate Short\nPublic\nNov 21, 2026\nScheduled",
                "/video/short1/edit",
            ),
        ]
        page = FakePage(
            "https://studio.youtube.com/channel/UC123/videos/upload", tabs, rows
        )
        inplace = mock.Mock(
            DATE_RE=published.DATE_RE,
            VIDEO_HREF_RE=published.VIDEO_HREF_RE,
            row_state=lambda lines: published._row_state(lines, published.DATE_RE),
        )
        videos = published._read_shorts_videos(inplace, mock.Mock(page=page))
        self.assertTrue(tabs[1].clicked)
        self.assertEqual(
            page.visits, ["https://studio.youtube.com/channel/UC123/videos/upload"]
        )
        self.assertEqual(
            videos,
            [
                {
                    "video_id": "short1",
                    "title": "First Short",
                    "visibility": "Public",
                    "date_text": "Nov 20, 2026",
                    "state": "Scheduled",
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
