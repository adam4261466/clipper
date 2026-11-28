"""Offline tests for scheduling summaries and published-Short deletion.

Run with:  py -3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as cfg  # noqa: E402
import published  # noqa: E402
import store  # noqa: E402
import upload  # noqa: E402


class StartDateTests(unittest.TestCase):
    def test_stale_date_moves_to_tomorrow(self) -> None:
        stale = (date.today() - timedelta(days=5)).isoformat()
        messages: list[str] = []
        self.assertEqual(
            upload.normalize_start_date(stale, messages.append),
            (date.today() + timedelta(days=1)).isoformat(),
        )
        self.assertTrue(any("past" in message for message in messages))

    def test_future_date_is_kept_and_empty_uses_uploader_default(self) -> None:
        future = (date.today() + timedelta(days=4)).isoformat()
        self.assertEqual(upload.normalize_start_date(future), future)
        self.assertEqual(upload.normalize_start_date(""), "")

    def test_invalid_date_is_ignored(self) -> None:
        self.assertEqual(upload.normalize_start_date("not-a-date"), "")


class SchedulingSummaryTests(unittest.TestCase):
    def test_zero_planned_says_nothing_was_queued(self) -> None:
        note = upload.publish_summary_note(
            {"planned": {"youtube": 0, "tiktok": 0}}
        )
        self.assertIn("No new clips queued", note)
        self.assertIn("already scheduled", note)

    def test_counts_are_reported_per_platform(self) -> None:
        note = upload.publish_summary_note(
            {"planned": {"youtube": 2, "tiktok": 0}}
        )
        self.assertIn("Scheduled 2 new Short(s)", note)
        self.assertIn("YouTube: 2", note)
        self.assertNotIn("TikTok:", note)

    def test_error_is_reported(self) -> None:
        note = upload.publish_summary_note({"error": "Chrome missing"})
        self.assertIn("Chrome missing", note)


class DeletePublishedTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        self.openshorts = root / "openshorts"
        (self.data / "state").mkdir(parents=True)
        (self.openshorts / "output").mkdir(parents=True)
        (self.openshorts / "uploads").mkdir(parents=True)
        (root / "flow" / "output").mkdir(parents=True)
        self.settings: dict[str, Any] = {
            "data_dir": str(self.data),
            "flow_dir": str(root / "flow"),
            "openshorts_dir": str(self.openshorts),
            "account_id": "",
        }
        self.story = "story_test123"
        self.job_id = "abc123def456"
        paths = cfg.paths_for(self.settings)
        clip = store.short_output_path(paths, self.story, 1)
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"x" * 2048)
        store.write_json(
            store.metadata_path(paths, self.story),
            {"video_title": "Test", "clips": [{"part": 1, "title": "Part 1"}]},
        )
        store.write_json(
            self.data / "state" / "youtube_shorts_uploads.json",
            {
                self.story: {
                    "story": self.story,
                    "status": "scheduled",
                    "parts": [
                        {
                            "part": 1,
                            "status": "scheduled",
                            "scheduled_at": "2030-01-01 10:00:00",
                            "title": "Part 1",
                        }
                    ],
                }
            },
        )
        store.write_json(
            self.data / "state" / "jobs.json",
            {
                self.story: {
                    "story": self.story,
                    "openshorts_job_id": self.job_id,
                    "status": "failed",
                }
            },
        )
        job_dir = self.openshorts / "output" / self.job_id
        job_dir.mkdir()
        (job_dir / "clip.mp4").write_bytes(b"y" * 4096)
        (self.openshorts / "uploads" / f"{self.job_id}_source.mp4").write_bytes(
            b"z" * 1024
        )

    def _items(self) -> list[dict[str, Any]]:
        return [
            {
                "story": self.story,
                "part": 1,
                "platform": "youtube",
                "source": "clipper",
            }
        ]

    def test_deletes_manifest_clip_and_finished_openshorts_job(self) -> None:
        result = published.delete_published(self.settings, self._items())
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["clips_removed"], 1)
        self.assertGreater(result["bytes_freed"], 0)

        manifest = store.read_json(
            self.data / "state" / "youtube_shorts_uploads.json", {}
        )
        self.assertEqual(manifest, {})
        clip = store.short_output_path(
            cfg.paths_for(self.settings), self.story, 1
        )
        self.assertFalse(clip.exists())
        self.assertFalse((self.openshorts / "output" / self.job_id).exists())
        self.assertEqual(
            list((self.openshorts / "uploads").glob(f"{self.job_id}_*")), []
        )
        metadata = store.load_clip_metadata(
            cfg.paths_for(self.settings), self.story
        )
        self.assertEqual(metadata["clips"][0]["review"], "deleted")

    def test_active_openshorts_job_is_kept(self) -> None:
        jobs_path = self.data / "state" / "jobs.json"
        jobs = store.read_json(jobs_path, {})
        jobs[self.story]["status"] = "clipping"
        store.write_json(jobs_path, jobs)

        result = published.delete_published(self.settings, self._items())

        self.assertTrue(
            any("kept" in note for note in result["notes"]), result["notes"]
        )
        self.assertTrue((self.openshorts / "output" / self.job_id).exists())
        self.assertEqual(
            store.read_json(
                self.data / "state" / "youtube_shorts_uploads.json", {}
            ),
            {},
        )

    def test_other_remaining_short_keeps_job_data(self) -> None:
        manifest_path = self.data / "state" / "youtube_shorts_uploads.json"
        manifest = store.read_json(manifest_path, {})
        record = manifest[self.story]
        second = dict(record["parts"][0])
        second["part"] = 2
        second["status"] = "scheduled"
        record["parts"].append(second)
        store.write_json(manifest_path, manifest)

        result = published.delete_published(self.settings, self._items())

        self.assertTrue(
            any("other Shorts" in note for note in result["notes"]),
            result["notes"],
        )
        self.assertTrue((self.openshorts / "output" / self.job_id).exists())
        remaining = store.read_json(manifest_path, {})
        self.assertEqual(
            [part["part"] for part in remaining[self.story]["parts"]], [2]
        )


class FreeScheduledSpaceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        self.openshorts = root / "openshorts"
        (self.data / "state").mkdir(parents=True)
        (self.openshorts / "output").mkdir(parents=True)
        (self.openshorts / "uploads").mkdir(parents=True)
        (root / "flow" / "output").mkdir(parents=True)
        self.settings: dict[str, Any] = {
            "data_dir": str(self.data),
            "flow_dir": str(root / "flow"),
            "openshorts_dir": str(self.openshorts),
            "account_id": "",
        }
        self.story = "story_test456"
        self.job_id = "job456789"
        self.paths = cfg.paths_for(self.settings)
        self.clips: dict[int, Path] = {}
        for number in (1, 2):
            clip = store.short_output_path(self.paths, self.story, number)
            clip.parent.mkdir(parents=True, exist_ok=True)
            clip.write_bytes(b"x" * (2048 * number))
            self.clips[number] = clip
        view = (
            self.data / "state" / "upload_view" / self.story / "shorts"
            / f"{self.story}_short_01.mp4"
        )
        view.parent.mkdir(parents=True)
        view.write_bytes(b"v" * 1024)
        self.view = view
        store.write_json(
            store.metadata_path(self.paths, self.story),
            {
                "video_title": "Test",
                "clips": [
                    {"part": 1, "title": "Part 1"},
                    {"part": 2, "title": "Part 2"},
                ],
            },
        )
        self.youtube_path = self.data / "state" / "youtube_shorts_uploads.json"
        self.tiktok_path = self.data / "state" / "tiktok_shorts_uploads.json"
        store.write_json(
            self.youtube_path,
            {self.story: {"parts": [{"part": 1, "status": "scheduled", "video_id": "yt1"}]}},
        )
        store.write_json(
            self.tiktok_path,
            {
                self.story: {
                    "parts": [
                        {"part": 1, "status": "scheduled", "video_id": "tt1"},
                        {"part": 2, "status": "scheduled", "video_id": "tt2"},
                    ]
                }
            },
        )
        store.write_json(
            self.data / "state" / "jobs.json",
            {
                self.story: {
                    "story": self.story,
                    "openshorts_job_id": self.job_id,
                    "status": "completed",
                }
            },
        )
        self.job_dir = self.openshorts / "output" / self.job_id
        self.job_dir.mkdir()
        (self.job_dir / "clip.mp4").write_bytes(b"y" * 4096)
        self.source = self.paths.jobs / self.story / "source.mp4"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"s" * 8192)
        self.chunks = self.paths.jobs / self.story / "chunks"
        self.chunks.mkdir()
        (self.chunks / "000000-001000.mp4").write_bytes(b"c" * 4096)
        self.final = (
            self.paths.library / self.story / "video" / "final_video.mp4"
        )
        self.final.parent.mkdir(parents=True)
        self.final.write_bytes(b"f" * 8192)

    def test_frees_only_shared_clip_and_keeps_manifest_rows(self) -> None:
        result = published.free_scheduled_space(self.settings)

        self.assertEqual(result["deleted"], 1)
        self.assertEqual(result["clips_removed"], 1)
        self.assertTrue(result["manifests_kept"])
        self.assertGreater(result["bytes_freed"], 0)
        self.assertFalse(self.clips[1].exists())
        self.assertFalse(self.view.exists())
        self.assertTrue(self.clips[2].exists())
        self.assertTrue(self.job_dir.exists())
        self.assertTrue(
            any("other Shorts" in note for note in result["notes"]),
            result["notes"],
        )
        youtube = store.read_json(self.youtube_path, {})
        tiktok = store.read_json(self.tiktok_path, {})
        self.assertEqual([part["part"] for part in youtube[self.story]["parts"]], [1])
        self.assertEqual(
            [part["part"] for part in tiktok[self.story]["parts"]], [1, 2]
        )
        metadata = store.load_clip_metadata(self.paths, self.story)
        self.assertEqual(metadata["clips"][0]["review"], "deleted")
        self.assertNotIn("review", metadata["clips"][1])
        self.assertEqual(result["eligible_stories"], [])
        self.assertTrue(self.source.exists())
        self.assertTrue(self.chunks.exists())
        self.assertTrue(self.final.exists())

    def test_require_both_false_also_frees_tiktok_only_clip(self) -> None:
        result = published.free_scheduled_space(
            self.settings, require_both=False
        )

        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["clips_removed"], 2)
        self.assertFalse(self.clips[1].exists())
        self.assertFalse(self.clips[2].exists())
        self.assertFalse(self.job_dir.exists())
        youtube = store.read_json(self.youtube_path, {})
        tiktok = store.read_json(self.tiktok_path, {})
        self.assertEqual([part["part"] for part in youtube[self.story]["parts"]], [1])
        self.assertEqual(
            [part["part"] for part in tiktok[self.story]["parts"]], [1, 2]
        )

    def test_frees_openshorts_when_every_remaining_part_is_shared(self) -> None:
        tiktok = store.read_json(self.tiktok_path, {})
        tiktok[self.story]["parts"] = [tiktok[self.story]["parts"][0]]
        store.write_json(self.tiktok_path, tiktok)
        self.clips[2].unlink()

        result = published.free_scheduled_space(self.settings)

        self.assertEqual(result["deleted"], 1)
        self.assertFalse(self.job_dir.exists())
        self.assertTrue(
            any("Removed OpenShorts data" in note for note in result["notes"]),
            result["notes"],
        )

    def test_frees_heavy_media_for_finished_both_story(self) -> None:
        tiktok = store.read_json(self.tiktok_path, {})
        tiktok[self.story]["parts"] = [tiktok[self.story]["parts"][0]]
        store.write_json(self.tiktok_path, tiktok)
        self.clips[2].unlink()

        result = published.free_scheduled_space(self.settings)

        self.assertEqual(result["eligible_stories"], [self.story])
        self.assertEqual(result["finished_stories"], [self.story])
        self.assertGreater(result["bytes_freed"], 8192 + 4096 + 8192)
        self.assertFalse(self.source.exists())
        self.assertFalse(self.chunks.exists())
        self.assertFalse(self.final.exists())
        self.assertTrue(
            any("source, final and chunk" in note for note in result["notes"]),
            result["notes"],
        )

    def test_one_time_exception_flag_arms_and_consumes(self) -> None:
        self.assertFalse(published.pending_free_space_exception(self.settings))
        published.arm_free_space_exception(self.settings)
        self.assertTrue(published.pending_free_space_exception(self.settings))
        self.assertTrue(published.consume_free_space_exception(self.settings))
        self.assertFalse(published.pending_free_space_exception(self.settings))
        self.assertFalse(published.consume_free_space_exception(self.settings))

    def test_exception_treats_tiktok_only_rows_as_both(self) -> None:
        published.arm_free_space_exception(self.settings)

        result = published.free_scheduled_space(
            self.settings, assume_tiktok_on_youtube=True
        )

        self.assertTrue(result["assumed_tiktok_on_youtube"])
        self.assertEqual(result["deleted"], 2)
        self.assertEqual(result["eligible_stories"], [self.story])
        self.assertEqual(result["finished_stories"], [self.story])
        self.assertFalse(self.clips[1].exists())
        self.assertFalse(self.clips[2].exists())
        self.assertFalse(self.source.exists())
        self.assertFalse(self.chunks.exists())
        self.assertFalse(self.final.exists())
        self.assertFalse(self.job_dir.exists())
        youtube = store.read_json(self.youtube_path, {})
        tiktok = store.read_json(self.tiktok_path, {})
        self.assertEqual([part["part"] for part in youtube[self.story]["parts"]], [1])
        self.assertEqual(
            [part["part"] for part in tiktok[self.story]["parts"]], [1, 2]
        )


if __name__ == "__main__":
    unittest.main()
