"""Offline tests for the per-brand Clipper launcher."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import run_account  # noqa: E402


class LauncherTests(unittest.TestCase):
    def test_each_brand_has_its_own_default_port(self) -> None:
        self.assertEqual(run_account._serve_port("clipper-gaming-youtube", [])[0], 8765)
        self.assertEqual(run_account._serve_port("clipper-podcast-youtube", [])[0], 8770)

    def test_explicit_port_wins_and_is_not_duplicated(self) -> None:
        port, extra = run_account._serve_port(
            "clipper-podcast-youtube", ["--port", "8790", "--no-browser"]
        )
        self.assertEqual(port, 8790)
        self.assertEqual(extra, ["--port", "8790", "--no-browser"])

    def test_brands_are_deduplicated(self) -> None:
        ids = run_account._brand_ids()
        self.assertIn("clipper-gaming-youtube", ids)
        self.assertIn("clipper-podcast-youtube", ids)
        self.assertNotIn("clipper-gaming-tiktok", ids)
        self.assertNotIn("clipper-podcast-tiktok", ids)

    def test_detach_parsing(self) -> None:
        args = run_account.parse_args(["--all", "--kind", "serve", "--detach"])
        self.assertTrue(args.detach)
        self.assertTrue(args.all)


if __name__ == "__main__":
    unittest.main()
