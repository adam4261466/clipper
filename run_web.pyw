"""The one entry point for Clipper.

Double-click (or run) ``run_web.bat`` to start one hidden Clipper process per
brand and open each brand's own dashboard.  All Start/Stop controls stay inside
that brand's Control center.  ``run_web.bat stop`` stops both brand processes.
"""

from __future__ import annotations

import sys
import time
import urllib.request
import webbrowser

import run_account

STOP_ARGS = {"stop", "--stop", "-stop"}


def listening(port: int, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/state", timeout=timeout
        ) as response:
            response.read(1)
        return True
    except Exception:
        return False


def brand_ports() -> list[tuple[str, int]]:
    return [
        (account_id, run_account._serve_port(account_id, [])[0])
        for account_id in run_account._brand_ids()
    ]


def start_dashboards() -> int:
    args = run_account.parse_args(["--all", "--kind", "serve", "--detach"])
    brands = brand_ports()
    for account_id, port in brands:
        if not listening(port):
            run_account.run_detached(account_id, args)
    for account_id, port in brands:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not listening(port):
            time.sleep(0.3)
        if listening(port):
            webbrowser.open(f"http://127.0.0.1:{port}/")
    return 0


def stop_dashboards() -> int:
    args = run_account.parse_args(["--all", "--kind", "serve", "--stop"])
    stopped = False
    for account_id in run_account._brand_ids():
        stopped = run_account.stop_detached(account_id) or stopped
    return 0 if stopped else 1


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(arg.lower() in STOP_ARGS for arg in argv):
        return stop_dashboards()
    return start_dashboards()


if __name__ == "__main__":
    raise SystemExit(main())
