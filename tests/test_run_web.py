"""run_web is the only launcher; it owns both brand windows and nothing else."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_loader = importlib.machinery.SourceFileLoader("run_web", str(ROOT / "run_web.pyw"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
run_web = importlib.util.module_from_spec(_spec)
_loader.exec_module(run_web)


class RunWebTests(unittest.TestCase):
    def test_start_opens_one_tab_per_running_brand(self) -> None:
        with mock.patch.object(run_web, "brand_ports", return_value=[("gaming", 8765), ("podcast", 8770)]), \
                mock.patch.object(run_web, "listening", return_value=True), \
                mock.patch.object(run_web.run_account, "parse_args"), \
                mock.patch.object(run_web.run_account, "run_detached") as start, \
                mock.patch.object(run_web.webbrowser, "open") as open_browser:
            self.assertEqual(run_web.main([]), 0)
            start.assert_not_called()
            self.assertEqual(
                [call.args[0] for call in open_browser.call_args_list],
                ["http://127.0.0.1:8765/", "http://127.0.0.1:8770/"],
            )

    def test_start_only_starts_the_missing_brand(self) -> None:
        state = {"started": False}

        def fake_start(account_id, args):
            state["started"] = True

        with mock.patch.object(run_web, "brand_ports", return_value=[("gaming", 8765), ("podcast", 8770)]), \
                mock.patch.object(run_web, "listening", side_effect=lambda port, timeout=2.0: port == 8765 or state["started"]), \
                mock.patch.object(run_web.run_account, "parse_args"), \
                mock.patch.object(run_web.run_account, "run_detached", side_effect=fake_start) as start, \
                mock.patch.object(run_web.webbrowser, "open"):
            self.assertEqual(run_web.main([]), 0)
            self.assertEqual([call.args[0] for call in start.call_args_list], ["podcast"])

    def test_stop_stops_both_brands_without_opening_tabs(self) -> None:
        with mock.patch.object(run_web.run_account, "parse_args"), \
                mock.patch.object(run_web.run_account, "_brand_ids", return_value=["gaming", "podcast"]), \
                mock.patch.object(run_web.run_account, "stop_detached", return_value=True) as stop, \
                mock.patch.object(run_web.webbrowser, "open") as open_browser:
            self.assertEqual(run_web.main(["stop"]), 0)
            self.assertEqual([call.args[0] for call in stop.call_args_list], ["gaming", "podcast"])
            open_browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
