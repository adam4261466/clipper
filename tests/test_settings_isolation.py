"""A brand's saved settings must not overwrite the legacy/other brand file."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as cfg  # noqa: E402


class SettingsIsolationTests(unittest.TestCase):
    def test_brand_settings_are_saved_in_their_own_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "settings.json"
            brand = Path(tmp) / "brand" / "settings.json"

            def fake_path(account_id=None):
                return brand if account_id else base

            with mock.patch.object(cfg, "SETTINGS_PATH", base), \
                    mock.patch.object(cfg, "account_settings_path", side_effect=fake_path):
                cfg.save_settings({"target_clips": 7}, account_id="podcast")
                self.assertFalse(base.exists())
                self.assertTrue(brand.exists())
                self.assertEqual(cfg.load_settings(account_id="podcast")["target_clips"], 7)

                cfg.save_settings({"target_clips": 3})
                self.assertEqual(json.loads(base.read_text(encoding="utf-8"))["target_clips"], 3)
                self.assertEqual(cfg.load_settings(account_id="podcast")["target_clips"], 7)
                self.assertEqual(cfg.load_settings()["target_clips"], 3)


if __name__ == "__main__":
    unittest.main()
