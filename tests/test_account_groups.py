"""The Clipper UI publishes by brand, not by platform-specific account."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import accounts  # noqa: E402


class BrandGroupTests(unittest.TestCase):
    def test_platform_accounts_collapse_into_one_brand(self) -> None:
        registry_accounts = [
            {
                "id": "gaming-tt",
                "workflow": "clipper",
                "brand": "gaming",
                "brand_label": "Gaming Clips",
                "platform": "tiktok",
                "enabled": True,
            },
            {
                "id": "gaming-yt",
                "workflow": "clipper",
                "brand": "gaming",
                "brand_label": "Gaming Clips",
                "platform": "youtube",
                "enabled": True,
            },
            {
                "id": "podcast-yt",
                "workflow": "clipper",
                "brand": "podcast",
                "brand_label": "podcast",
                "platform": "youtube",
                "enabled": True,
            },
        ]
        with mock.patch.object(accounts, "list_accounts", return_value=registry_accounts):
            groups = accounts.groups("clipper")

        self.assertEqual([group["brand"] for group in groups], ["gaming", "podcast"])
        gaming = groups[0]
        self.assertEqual(gaming["label"], "Gaming Clips")
        self.assertEqual(gaming["id"], "gaming-yt")
        self.assertEqual(gaming["platforms"], ["youtube", "tiktok"])
        self.assertEqual(gaming["account_ids"], ["gaming-yt", "gaming-tt"])

    def test_disabled_platform_is_not_offered(self) -> None:
        registry_accounts = [
            {
                "id": "podcast-yt", "workflow": "clipper", "brand": "podcast",
                "platform": "youtube", "enabled": True,
            },
            {
                "id": "podcast-tt", "workflow": "clipper", "brand": "podcast",
                "platform": "tiktok", "enabled": False,
            },
        ]
        with mock.patch.object(accounts, "list_accounts", return_value=registry_accounts):
            groups = accounts.groups("clipper")

        self.assertEqual(groups[0]["platforms"], ["youtube"])
        self.assertTrue(groups[0]["enabled"])

    def test_explicit_scout_fields_override_legacy_defaults(self) -> None:
        account = {
            "id": "gaming-yt",
            "workflow": "clipper",
            "brand": "gaming",
            "platform": "youtube",
            "data_dir": "D:\\ClipperData",
            "cdp": "http://127.0.0.1:9231",
            "profile": "D:\\ClipperData\\chrome\\youtube",
            "scout_search_query": "",
            "scout_language": "ar",
        }
        settings = {"scout_search_query": "gaming", "scout_language": "en"}
        registry = mock.Mock()
        registry.list_accounts.return_value = [account]
        with mock.patch.object(accounts, "get", return_value=account), \
                mock.patch.object(accounts, "_require_registry", return_value=registry):
            accounts.apply_to_settings(settings, "gaming-yt")
        self.assertEqual(settings["scout_search_query"], "")
        self.assertEqual(settings["scout_language"], "ar")


if __name__ == "__main__":
    unittest.main()
