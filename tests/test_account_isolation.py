"""Published/library views are scoped to the selected account/brand."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import accounts  # noqa: E402
import published  # noqa: E402
import store  # noqa: E402
import webui  # noqa: E402


def _row(story: str, title: str) -> dict[str, Any]:
    return {
        story: {
            "story": story,
            "status": "scheduled",
            "parts": [
                {
                    "part": 1,
                    "status": "scheduled",
                    "scheduled_at": "2030-01-01 10:00:00",
                    "title": title,
                }
            ],
        }
    }


class AccountIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.legacy = root / "legacy"
        self.podcast = root / "podcast"
        self.flow = root / "flow"
        for folder in (self.legacy / "state", self.podcast / "state", self.flow / "output"):
            folder.mkdir(parents=True)

        store.write_json(
            self.flow / "output" / "youtube_shorts_uploads.json",
            _row("flow_story", "Flow row"),
        )
        self.settings: dict[str, Any] = {
            "data_dir": str(self.legacy),
            "flow_dir": str(self.flow),
            "account_id": "",
        }

    def _apply_podcast(self, settings: dict[str, Any], account_id: str) -> None:
        settings["account_id"] = account_id
        settings["data_dir"] = str(self.podcast)

    def test_brand_never_inherits_flow_manifest(self) -> None:
        settings = dict(self.settings, account_id="clipper-podcast-youtube")
        with mock.patch.object(accounts, "apply_to_settings", side_effect=self._apply_podcast):
            self.assertEqual(published.manifest_paths(settings, "youtube"), [])
            self.assertEqual(published.load_rows(settings, "youtube"), [])

    def test_brand_only_reads_its_own_manifest(self) -> None:
        own = self.podcast / "state" / "youtube_shorts_uploads.json"
        store.write_json(own, _row("podcast_story", "Podcast row"))
        settings = dict(self.settings, account_id="clipper-podcast-youtube")
        with mock.patch.object(accounts, "apply_to_settings", side_effect=self._apply_podcast):
            rows = published.load_rows(settings, "youtube")
        self.assertEqual([row["story"] for row in rows], ["podcast_story"])

    def test_legacy_keeps_flow_fallback(self) -> None:
        paths = published.manifest_paths(self.settings, "youtube")
        self.assertEqual([source for source, _ in paths], ["flow"])
        rows = published.load_rows(self.settings, "youtube")
        self.assertEqual([row["story"] for row in rows], ["flow_story"])

    def test_brand_writes_to_its_own_manifest(self) -> None:
        settings = dict(self.settings, account_id="clipper-podcast-youtube")
        with mock.patch.object(accounts, "apply_to_settings", side_effect=self._apply_podcast):
            path = published.manifest_path(settings, "youtube")
        self.assertEqual(path, self.podcast / "state" / "youtube_shorts_uploads.json")


class HandlerSettingsTests(unittest.TestCase):
    def test_explicit_legacy_clears_a_saved_brand(self) -> None:
        handler = object.__new__(webui.Handler)
        saved = {"account_id": "clipper-podcast-youtube", "data_dir": "D:\\ClipperData"}
        with mock.patch.object(webui.cfg, "load_settings", return_value=saved):
            settings = webui.Handler.settings(handler, "")
        self.assertEqual(settings["account_id"], "")
        self.assertIsNot(settings, saved)

    def test_no_override_keeps_the_saved_default(self) -> None:
        handler = object.__new__(webui.Handler)
        saved = {"account_id": "clipper-podcast-youtube"}
        with mock.patch.object(webui.cfg, "load_settings", return_value=saved):
            settings = webui.Handler.settings(handler, None)
        self.assertEqual(settings["account_id"], "clipper-podcast-youtube")

    def test_media_preview_uses_the_selected_account(self) -> None:
        handler = object.__new__(webui.Handler)
        handler.settings = mock.Mock(return_value={"data_dir": "podcast"})
        target = Path("podcast/library/story/short.mp4")
        with mock.patch.object(
            webui.cfg, "paths_for", return_value=SimpleNamespace(data=Path("podcast"))
        ), mock.patch.object(
            webui.store, "resolve_media", return_value=target
        ) as resolve, mock.patch.object(handler, "serve_file") as served:
            handler.serve_media("library/story/short.mp4", "clipper-podcast-youtube")
        handler.settings.assert_called_once_with("clipper-podcast-youtube")
        resolve.assert_called_once()
        served.assert_called_once_with(target)


if __name__ == "__main__":
    unittest.main()
