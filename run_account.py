"""Run Clipper as one brand account (its own queue, logins and schedule).

Examples::

    py -3 run_account.py --account clipper-gaming-youtube --kind serve -- --port 8765
    py -3 run_account.py --account clipper-podcast-youtube --kind serve -- --port 8770
    py -3 run_account.py --all --kind serve --detach
    py -3 run_account.py --all --kind serve --stop
    py -3 run_account.py --account clipper-gaming-youtube --kind scout -- --dry-run
    py -3 run_account.py --all --kind status

Each process exports the account's data folder, Chrome profiles and CDP ports
before starting ``clipper.py``, so two brands can run side by side.  Give every
concurrent ``serve`` process its own ``--port``.  ``--detach`` starts hidden
background servers with one log and PID file per brand; ``--stop`` stops them.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import accounts

CLIPPER_ROOT = Path(__file__).resolve().parent
LOG_DIR = CLIPPER_ROOT / "logs"
COMMANDS = {
    "serve",
    "run",
    "add",
    "queue",
    "scout",
    "upload",
    "login",
    "shorts",
    "doctor",
    "settings",
}

# One Clipper window per brand.  8766 is kept free and 8767 belongs to Flow.
DEFAULT_SERVE_PORTS = {"gaming": 8765, "podcast": 8770}
RESERVED_PORTS = {8766, 8767}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv:
        index = argv.index("--")
        head, extra = argv[:index], argv[index + 1 :]
    else:
        head, extra = argv, []

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--account", default="", help="Registry account id.")
    parser.add_argument("--all", action="store_true", help="Run for every Clipper brand.")
    parser.add_argument("--kind", required=True, choices=sorted(COMMANDS | {"status"}))
    parser.add_argument("--json", action="store_true", help="Print JSON for status.")
    parser.add_argument("--detach", action="store_true", help="Start serve hidden in the background.")
    parser.add_argument("--stop", action="store_true", help="Stop detached serve processes.")
    known, unknown = parser.parse_known_args(head)
    known.extra = [*unknown, *extra]
    if known.all == bool(known.account):
        parser.error("give --account ID or --all, not both")
    if (known.detach or known.stop) and known.kind != "serve":
        parser.error("--detach and --stop only work with --kind serve")
    if known.detach and known.stop:
        parser.error("use --detach or --stop, not both")
    return known


def _account_ids(args: argparse.Namespace) -> list[str]:
    if args.all:
        return [str(item["id"]) for item in accounts.list_accounts() if item.get("enabled", True)]
    return [str(args.account)]


def _brand_ids() -> list[str]:
    """One representative account id per enabled Clipper brand."""

    return [
        str(group["id"])
        for group in accounts.groups("clipper")
        if group.get("id") and group.get("enabled", True)
    ]


def _status(account_id: str) -> dict[str, Any]:
    account = accounts.get(account_id)
    if not account:
        raise KeyError(account_id)
    return {"account": account, "stats": accounts.stats(account_id)}


def _log_paths(account_id: str) -> tuple[Path, Path]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR / f"serve-{account_id}.log", LOG_DIR / f"serve-{account_id}.pid"


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return True
    return False


def _serve_port(account_id: str, extra: list[str]) -> tuple[int, list[str]]:
    """Take an explicit --port, else use this brand's dedicated port."""

    extra = list(extra)
    for index, value in enumerate(extra):
        if value == "--port" and index + 1 < len(extra):
            return int(extra[index + 1]), extra
        if value.startswith("--port="):
            return int(value.split("=", 1)[1]), extra
    account = accounts.get(account_id) or {}
    brand = str(account.get("brand") or "")
    port = DEFAULT_SERVE_PORTS.get(brand)
    if port is None:
        port = 8771
        while port in RESERVED_PORTS or _port_in_use(port):
            port += 1
    return port, [*extra, "--port", str(port)]


def _child_env(account_id: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(accounts.apply_environment(account_id))
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return env


def run_detached(account_id: str, args: argparse.Namespace) -> int:
    """Start one hidden Clipper server; return its PID."""

    accounts.get(account_id)  # validate before touching ports or files
    port, extra = _serve_port(account_id, args.extra)
    if "--no-browser" not in extra:
        extra.append("--no-browser")
    log_path, pid_path = _log_paths(account_id)
    command = [sys.executable, "clipper.py", "serve", *extra]
    kwargs: dict[str, Any] = {
        "cwd": CLIPPER_ROOT,
        "env": _child_env(account_id),
        "stdin": subprocess.DEVNULL,
        "stdout": open(log_path, "ab", buffering=0),
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(command, **kwargs)
    finally:
        # The child keeps its own duplicate of the handle; the parent can close
        # it immediately.
        kwargs["stdout"].close()
    pid_path.write_text(str(process.pid), encoding="utf-8")
    print(
        f"[{account_id}] http://127.0.0.1:{port}  pid={process.pid}  log={log_path}"
    )
    return process.pid


def stop_detached(account_id: str) -> bool:
    _, pid_path = _log_paths(account_id)
    if not pid_path.exists():
        print(f"[{account_id}] no PID file ({pid_path})")
        return False
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = 0
    stopped = False
    if pid:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True, text=True, check=False,
            )
            stopped = result.returncode == 0
            if not stopped:
                print(f"[{account_id}] {result.stderr.strip()}", file=sys.stderr)
        else:
            try:
                os.kill(pid, 15)
                stopped = True
            except OSError as exc:
                print(f"[{account_id}] {exc}", file=sys.stderr)
    pid_path.unlink(missing_ok=True)
    print(f"[{account_id}] {'stopped' if stopped else 'was not running'} (pid={pid or '?'})")
    return stopped


def run_one(account_id: str, args: argparse.Namespace) -> int:
    account = accounts.get(account_id)
    if not account:
        raise KeyError(account_id)

    if args.kind == "status":
        if args.json:
            print(json.dumps(_status(account_id), indent=2, ensure_ascii=False, default=str))
        else:
            stats = _status(account_id)["stats"]
            print(f"{account_id}: {account['label']} ({account['handle'] or 'no handle'})")
            print(
                "  queued={queued} running={running} scheduled={scheduled} "
                "uploaded={uploaded} failed={failed} cdp_ready={cdp_ready}".format(**stats)
            )
        return 0

    command = [sys.executable, "clipper.py", args.kind, *args.extra]
    print(f"[{account_id}] $ {' '.join(command)}")
    return subprocess.run(command, cwd=CLIPPER_ROOT, env=_child_env(account_id), check=False).returncode


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ids = _brand_ids() if args.all and args.kind == "serve" else _account_ids(args)

    if args.kind == "serve" and args.stop:
        stopped = False
        for account_id in ids:
            stopped = stop_detached(account_id) or stopped
        return 0 if stopped else 1

    if args.kind == "serve" and args.detach:
        failures: list[str] = []
        for account_id in ids:
            try:
                run_detached(account_id, args)
            except (KeyError, ValueError, RuntimeError, OSError) as exc:
                print(f"[{account_id}] {type(exc).__name__}: {exc}", file=sys.stderr)
                failures.append(account_id)
        if failures:
            print(f"Failed to start: {', '.join(failures)}", file=sys.stderr)
            return 1
        return 0

    if args.all and args.kind == "status":
        rows = [_status(account_id) for account_id in ids]
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
        else:
            for row in rows:
                print(f"{row['account']['id']}: stats={row['stats']}")
        return 0

    if args.all and args.kind == "serve":
        print(
            "Each brand needs its own process and HTTP port. Start them separately:\n"
            "  py -3 run_account.py --all --kind serve --detach\n"
            "  py -3 run_account.py --account ID --kind serve -- --port 8770",
            file=sys.stderr,
        )
        return 2

    failures: list[str] = []
    for account_id in ids:
        try:
            code = run_one(account_id, args)
        except (KeyError, ValueError, RuntimeError) as exc:
            print(f"[{account_id}] {type(exc).__name__}: {exc}", file=sys.stderr)
            failures.append(account_id)
            continue
        if code:
            failures.append(account_id)
    if failures:
        print(f"Failed for: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
