"""Minimal stdlib web UI for Clipper.

No Flask/FastAPI: one ``ThreadingHTTPServer`` serving a single-page app plus a
small JSON API.  Start it with ``py -3.13 clipper.py serve`` and open
http://127.0.0.1:8766 (8765 is reserved for the FLOW control center).
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import socket
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import URLError

import accounts
import config as cfg
import pipeline
import published
import store
import upload

WEB_DIR = cfg.PROJECT_ROOT / "web"
INDEX_PATH = WEB_DIR / "index.html"
JOB_ROUTE = re.compile(r"^/api/jobs/(?P<story>[A-Za-z0-9_\-]+)(?:/(?P<action>[a-z\-]+))?$")

MIME_FALLBACK = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
}


class Activity:
    """Tracks the single long-running upload task started from the UI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.kind = ""
        self.story = ""
        self.message = ""
        self.started_at = ""
        self.log: list[str] = []

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "kind": self.kind,
                "story": self.story,
                "message": self.message,
                "started_at": self.started_at,
                "log": self.log[-200:],
            }

    def start(self, kind: str, story: str, target: Any) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.kind = kind
            self.story = story
            self.message = "Starting..."
            self.started_at = store.now_iso()
            self.log = []
        thread = threading.Thread(
            target=self._run, args=(target,), name=f"clipper-{kind}", daemon=True
        )
        thread.start()
        return True

    def _run(self, target: Any) -> None:
        try:
            target()
        except Exception as exc:  # noqa: BLE001 - report to the UI
            self.note(f"ERROR: {exc}")
        finally:
            with self._lock:
                self.running = False
                self.message = "Finished" if self.message != "ERROR" else self.message

    def note(self, message: str) -> None:
        line = str(message).rstrip()
        if not line:
            return
        with self._lock:
            self.message = line
            self.log.append(f"{datetime.now():%H:%M:%S} {line}")
            self.log = self.log[-400:]


ACTIVITY = Activity()


# --------------------------------------------------------------------------- #
# Request handling
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "Clipper/1.0"
    protocol_version = "HTTP/1.1"

    # -- helpers -----------------------------------------------------------
    def pinned_account_id(self) -> str:
        """Brand this server process was launched for (empty for legacy UI)."""

        return str(os.environ.get("CLIPPER_ACCOUNT_ID") or "").strip()

    def settings(self, account_id: str | None = None) -> dict[str, Any]:
        """Load settings for one request.

        ``None`` keeps the saved default (CLI/background work).  An explicit
        empty string means the UI picked **Default (legacy)** and must not
        inherit a previously saved brand's account id or data folder.

        A process launched by ``run_account.py`` is pinned to one brand: every
        request is refused if it tries to address a different brand, so two
        windows can never drive the same process globals or data folder.
        """

        if account_id is None:
            return cfg.load_settings()
        resolved = str(account_id).strip()
        pinned = self.pinned_account_id()
        if pinned and resolved != pinned:
            allowed = {pinned}
            try:
                for group in accounts.groups("clipper"):
                    if pinned == group.get("id") or pinned in (group.get("account_ids") or []):
                        allowed.update(group.get("account_ids") or [])
                        if group.get("id"):
                            allowed.add(str(group["id"]))
            except Exception:  # noqa: BLE001 - registry is optional
                pass
            if resolved not in allowed:
                raise ValueError(
                    f"This Clipper window is pinned to {pinned}; "
                    f"open the other brand's window to manage {resolved or 'legacy'}."
                )
        settings = dict(cfg.load_settings(apply_account=False, account_id=resolved))
        settings["account_id"] = resolved
        if resolved:
            accounts.apply_to_settings(settings, resolved)
        return settings

    def send_json(self, payload: Any, status: int = 200) -> None:
        # A flow uploader can return float('inf'); never emit bare Infinity,
        # which makes the browser's response.json() throw and blanks the UI.
        body = json.dumps(
            store.json_safe(payload), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, message: str, status: int = 400) -> None:
        self.send_json({"error": message}, status)

    def read_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 4 * 1024 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter console
        return

    def handle_one_request(self) -> None:
        # Browsers close idle keep-alive sockets; don't dump tracebacks.
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    # -- routing -----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        parsed = urllib.parse.urlsplit(self.path)
        route = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        raw_account = query.get("account_id", [None])[0]
        account_id = None if raw_account is None else str(raw_account).strip()

        if route in ("/", "/index.html"):
            return self.serve_index()
        if route == "/api/state":
            return self.api_state(account_id)
        if route == "/api/accounts":
            return self.api_accounts()
        if route == "/api/settings":
            settings = self.settings(account_id)
            return self.send_json(
                {
                    "settings": cfg.masked_settings(settings),
                    "gemini_key": bool(cfg.flow_gemini_key(settings)),
                    "data_dir": str(cfg.paths_for(settings).data),
                }
            )
        if route == "/api/queue":
            summary = pipeline.status_summary(self.settings(account_id))
            return self.send_json(
                {"queue": [j for j in summary["jobs"] if j.get("status") == "queued"]}
            )
        if route == "/api/published":
            settings = self.settings(account_id)
            rows = published.load_rows(settings, query.get("platform", ["all"])[0])
            rows = published.filter_rows(
                rows,
                status=query.get("status", [""])[0],
                query=query.get("query", [""])[0],
            )
            return self.send_json(
                {
                    "rows": rows,
                    "flow_dir": str(cfg.flow_dir(settings)),
                }
            )
        if route == "/api/library":
            settings = self.settings(account_id)
            return self.send_json(
                {
                    "rows": published.library_rows(settings),
                    "library_dir": str(cfg.paths_for(settings).library),
                }
            )
        match = JOB_ROUTE.match(route)
        if match and not match.group("action"):
            settings = self.settings(account_id)
            job = pipeline.PipelineContext(settings).store.get(match.group("story"))
            if job is None:
                return self.send_error_json("Job not found", 404)
            return self.send_json({"job": job})
        if route.startswith("/media/"):
            return self.serve_media(route[len("/media/") :], account_id)
        if route == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        return self.send_error_json("Not found", 404)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        route = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        body = self.read_body()

        if route == "/api/jobs":
            return self.api_add_job(body)
        if route == "/api/jobs/bulk":
            return self.api_add_bulk(body)
        if route == "/api/upload":
            return self.api_upload(body)
        if route == "/api/scout":
            return self.api_scout(body)
        if route == "/api/library/review":
            return self.api_library_review(body)
        if route == "/api/shorts/status":
            return self.api_shorts_status(body)
        if route == "/api/worker":
            return self.api_worker(body)
        if route == "/api/settings":
            return self.api_save_settings(body)
        if route == "/api/login":
            return self.api_login(body)
        if route == "/api/published/reschedule":
            return self.api_published_reschedule(body)
        if route == "/api/published/delete":
            return self.api_published_delete(body)
        if route == "/api/published/free-space":
            return self.api_published_free_space(body)

        match = JOB_ROUTE.match(route)
        if match:
            story = match.group("story")
            action = match.group("action") or ""
            return self.api_job_action(story, action, body)
        return self.send_error_json("Not found", 404)

    def do_DELETE(self) -> None:  # noqa: N802 - http.server API
        match = JOB_ROUTE.match(urllib.parse.unquote(self.path))
        if not match or match.group("action"):
            return self.send_error_json("Not found", 404)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        account_id = query.get("account_id", [None])[0]
        ctx = pipeline.PipelineContext(self.settings(account_id))
        story = match.group("story")
        if not ctx.store.delete(story):
            return self.send_error_json("Job not found", 404)
        return self.send_json({"deleted": story})

    # -- endpoints ---------------------------------------------------------
    def api_accounts(self) -> None:
        """Accounts the UI may add/upload/login for, plus the legacy option."""

        entries: list[dict[str, Any]] = []
        for account in accounts.list_accounts("clipper"):
            entries.append(
                {
                    "id": str(account.get("id") or ""),
                    "label": str(account.get("label") or account.get("id") or ""),
                    "platform": str(account.get("platform") or ""),
                    "enabled": bool(account.get("enabled", True)),
                }
            )
        entries.append({"id": "", "label": "Default (legacy)"})
        brand_groups = accounts.groups("clipper")
        pinned = self.pinned_account_id()
        if pinned:
            brand_groups = [
                group for group in brand_groups
                if pinned == group.get("id")
                or pinned in (group.get("account_ids") or [])
            ]
            allowed = set()
            for group in brand_groups:
                allowed.update(group.get("account_ids") or [])
                if group.get("id"):
                    allowed.add(str(group["id"]))
            allowed.add(pinned)
            entries = [entry for entry in entries if entry["id"] in allowed]
        return self.send_json(
            {
                "accounts": entries,
                "groups": brand_groups,
                "active": pinned or accounts.current_account_id(self.settings()),
                "pinned": bool(pinned),
            }
        )

    def api_state(self, account_id: str | None = None) -> None:
        settings = self.settings(account_id)
        paths = cfg.paths_for(settings)
        summary = pipeline.status_summary(settings)
        summary["jobs"] = [_decorate_job(job, paths) for job in summary["jobs"]]
        summary["activity"] = ACTIVITY.snapshot()
        try:
            import scout

            summary["scout"] = scout.status(settings)
        except Exception:  # noqa: BLE001 - scouting is optional for the UI
            summary["scout"] = {}
        summary["settings"] = cfg.masked_settings(settings)
        summary["platforms"] = upload.parse_platforms(settings.get("platforms"))
        try:
            summary["published"] = published.load_rows(settings, "all")
        except Exception:  # noqa: BLE001 - a missing manifest is not fatal
            summary["published"] = []
        try:
            summary["library"] = published.library_rows(settings)
        except Exception:  # noqa: BLE001 - an empty library is not fatal
            summary["library"] = []
        summary["data_dir"] = str(paths.data)
        summary["flow_dir"] = str(cfg.flow_dir(settings))
        try:
            manifests = published.manifest_paths(settings, "youtube")
            source, manifest = manifests[0] if manifests else ("clipper", None)
            summary["published_source"] = source
            summary["published_dir"] = (
                str(manifest.parent) if manifest is not None else str(paths.state)
            )
        except Exception:  # noqa: BLE001 - fall back to Clipper's own folder
            summary["published_source"] = "clipper"
            summary["published_dir"] = str(paths.state)
        summary["library_dir"] = str(paths.library)
        summary["free_space_exception_pending"] = (
            published.pending_free_space_exception(settings)
        )
        summary["now"] = store.now_iso()
        return self.send_json(summary)

    def api_library_review(self, body: dict[str, Any]) -> None:
        """Keep, reset, or delete generated Shorts from the library table."""

        action = str(body.get("action") or "").strip().lower()
        if action == "unkeep":
            action = "unreview"
        raw = body.get("items")
        if raw is None:
            raw = [{"story": body.get("story"), "part": body.get("part")}]
        if not isinstance(raw, list) or not raw:
            return self.send_error_json("No Shorts selected.")

        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)
        changed: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                return self.send_error_json("Invalid Short selection.")
            try:
                changed.append(
                    published.review_clip(
                        settings, item.get("story"), item.get("part"), action
                    )
                )
            except Exception as exc:  # noqa: BLE001 - report the bad row to the UI
                return self.send_error_json(str(exc))
        return self.send_json({"ok": True, "count": len(changed), "changed": changed})

    def api_shorts_status(self, body: dict[str, Any]) -> None:
        """Manually correct a stale Published / scheduled Shorts status."""

        raw = body.get("items")
        if raw is None:
            raw = [
                {
                    "story": body.get("story"),
                    "part": body.get("part"),
                    "platform": body.get("platform"),
                    "source": body.get("source"),
                }
            ]
        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)
        try:
            changed = published.set_manual_status(
                settings,
                raw,
                body.get("status"),
                video_id=str(body.get("video_id") or "").strip(),
                video_url=str(body.get("video_url") or "").strip(),
            )
        except Exception as exc:  # noqa: BLE001 - report the bad row to the UI
            return self.send_error_json(str(exc))
        return self.send_json({"ok": True, "count": len(changed), "changed": changed})

    def api_published_delete(self, body: dict[str, Any]) -> None:
        """Delete published Shorts from local manifests and OpenShorts storage."""

        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)
        raw = body.get("items")
        if raw is None:
            raw = [
                {
                    "story": body.get("story"),
                    "part": body.get("part"),
                    "platform": body.get("platform"),
                    "source": body.get("source"),
                }
            ]
        try:
            result = published.delete_published(
                settings,
                raw,
                remove_local=bool(body.get("remove_local", True)),
                remove_openshorts=bool(body.get("remove_openshorts", True)),
                log=ACTIVITY.note,
            )
        except Exception as exc:  # noqa: BLE001 - report the bad row to the UI
            return self.send_error_json(str(exc))
        return self.send_json({"ok": True, **result})

    def api_published_free_space(self, body: dict[str, Any]) -> None:
        """Free local media for Shorts scheduled on both platforms."""

        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
            exception_pending = published.pending_free_space_exception(settings)
            result = published.free_scheduled_space(
                settings,
                log=ACTIVITY.note,
                require_both=bool(body.get("require_both", False)),
                assume_tiktok_on_youtube=exception_pending,
            )
            exception_used = exception_pending and published.consume_free_space_exception(
                settings
            )
        except Exception as exc:  # noqa: BLE001 - report to the UI
            return self.send_error_json(str(exc))
        result["exception_applied"] = bool(result.get("assumed_tiktok_on_youtube"))
        result["exception_consumed"] = bool(exception_used)
        return self.send_json({"ok": True, **result})

    def api_add_job(self, body: dict[str, Any]) -> None:
        url = str(body.get("url") or "").strip()
        if not url:
            return self.send_error_json("A URL is required.")
        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
            job = pipeline.add_job(
                url,
                settings=settings,
                target_clips=_optional_int(body.get("target_clips")),
                clip_min_seconds=_optional_float(body.get("clip_min_seconds")),
                clip_max_seconds=_optional_float(body.get("clip_max_seconds")),
                auto_upload=bool(body.get("auto_upload")),
                account_id=account_id or None,
            )
        except ValueError as exc:
            return self.send_error_json(str(exc))
        # Adding only queues work now; the control center decides when stages
        # run.  "Download & clip" is an explicit start request, so it still
        # kicks the stages, while "Add to queue" stays idle.
        if bool(body.get("start")):
            pipeline.start_worker(settings=settings, log=ACTIVITY.note)
        return self.send_json({"job": job, "worker_alive": pipeline.worker_alive()})

    def api_add_bulk(self, body: dict[str, Any]) -> None:
        raw = body.get("urls")
        text = "\n".join(raw) if isinstance(raw, list) else str(raw or "")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
            jobs = pipeline.enqueue_many(
                lines,
                settings=settings,
                target_clips=_optional_int(body.get("target_clips")),
                auto_upload=bool(body.get("auto_upload")),
                account_id=account_id or None,
            )
        except ValueError as exc:
            return self.send_error_json(str(exc))
        return self.send_json({"added": len(jobs), "jobs": jobs})

    def api_job_action(self, story: str, action: str, body: dict[str, Any]) -> None:
        try:
            settings = self.settings(body.get("account_id"))
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)
        try:
            if action == "cancel":
                ok = pipeline.cancel(story, settings=settings)
                return self.send_json({"cancelled": ok})
            if action == "pause":
                job = pipeline.pause(story, settings=settings)
                if job is None:
                    return self.send_error_json(
                        f"{story} is not downloading or clipping", 409
                    )
                return self.send_json({"job": job})
            if action == "resume":
                return self.send_json({"job": pipeline.resume(story, settings=settings)})
            if action == "redownload":
                return self.send_json({"job": pipeline.redownload(story, settings=settings)})
            if action == "retry":
                return self.send_json({"job": pipeline.retry(story, settings=settings)})
            if action == "reclip":
                return self.send_json({"job": pipeline.reclip(story, settings=settings)})
            if action == "run":
                started = pipeline.start_worker(log=ACTIVITY.note)
                return self.send_json({"started": started})
            if action == "upload":
                return self._upload_job(story, body, settings)
        except KeyError as exc:
            return self.send_error_json(str(exc), 404)
        except ValueError as exc:
            return self.send_error_json(str(exc), 409)
        return self.send_error_json(f"Unknown action {action!r}", 400)

    def api_upload(self, body: dict[str, Any]) -> None:
        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)

        def task() -> None:
            summary = upload.run_uploads(
                settings,
                platforms=body.get("platforms"),
                dry_run=bool(body.get("dry_run", settings.get("dry_run_upload"))),
                shorts_per_day=body.get("shorts_per_day"),
                account_id=account_id or None,
                log=ACTIVITY.note,
            )
            ACTIVITY.note(summary.get("message") or upload.publish_summary_note(summary))

        started = ACTIVITY.start("upload", "", task)
        if not started:
            return self.send_error_json("An upload is already running.", 409)
        return self.send_json({"started": True})

    def api_worker(self, body: dict[str, Any]) -> None:
        """Start or stop one Clipper stage from the control center."""

        component = str(body.get("component") or "all").strip().lower()
        action = str(body.get("action") or "start").strip().lower()
        aliases = {
            "worker": "clip",
            "clip_worker": "clip",
            "upload": "upload_scheduler",
            "scheduler": "upload_scheduler",
            "scout": "scout_scheduler",
        }
        component = aliases.get(component, component)
        if action not in {"start", "stop"}:
            return self.send_error_json("action must be start or stop")
        if component not in {
            "all",
            "downloader",
            "clip",
            "upload_scheduler",
            "scout_scheduler",
        }:
            return self.send_error_json(f"Unknown component {component!r}")

        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)

        import scout

        changed = False
        scout_started_now = False
        scout_note = ""
        upload_ran_now = False
        upload_note = ""
        if action == "start":
            if component == "all":
                changed = pipeline.start_worker(settings=settings, log=ACTIVITY.note)
            elif component == "downloader":
                changed = pipeline.start_downloader(settings=settings, log=ACTIVITY.note)
            elif component == "clip":
                changed = pipeline.start_clip_worker(settings=settings, log=ACTIVITY.note)
            elif component == "upload_scheduler":
                changed = pipeline.start_scheduler(
                    settings=settings, log=ACTIVITY.note, run_now=True
                )
                # The Start button becomes "Run now" while the daily loop is
                # active.  Wake that loop for one extra pass instead of
                # silently doing nothing when start_scheduler() returns False.
                if not changed:
                    if cfg.as_bool(settings.get("auto_schedule_uploads"), True):
                        upload_ran_now = pipeline.request_upload_pass()
                        if not upload_ran_now:
                            upload_note = "Upload scheduler is not running"
                    else:
                        upload_note = "Upload scheduling is disabled in settings"
            else:
                changed = scout.start_scheduler(settings, log=ACTIVITY.note)

            # Starting the scout stage must do visible work now.  Otherwise it
            # only arms the 09:00 loop and the UI looks frozen when today's run
            # already happened.
            if component in {"all", "scout_scheduler"}:
                if cfg.as_bool(settings.get("scout_enabled"), True):
                    result, status = self.start_scout_task(
                        {"account_id": account_id}, dry_run=False, force=True
                    )
                    scout_started_now = bool(result and result.get("started"))
                    if status:
                        scout_note = (result or {}).get("error") or "Scout could not start"
                else:
                    scout_note = "Scout is disabled in settings"
        else:
            stoppers = {
                "downloader": lambda: pipeline.stop_downloader(log=ACTIVITY.note),
                "clip": lambda: pipeline.stop_clip_worker(log=ACTIVITY.note),
                "upload_scheduler": lambda: pipeline.stop_scheduler(log=ACTIVITY.note),
                "scout_scheduler": lambda: scout.stop_scheduler(log=ACTIVITY.note),
            }
            targets = stoppers if component == "all" else {component: stoppers[component]}
            changed = any(stop() for stop in targets.values())

        controls = pipeline.status_summary(settings)["controls"]
        payload: dict[str, Any] = {
            "ok": True,
            "component": component,
            "action": action,
            "changed": changed,
            "controls": controls,
        }
        if action == "start" and component in {"all", "scout_scheduler"}:
            payload["scout_started"] = scout_started_now
            if scout_note:
                payload["scout_note"] = scout_note
        if action == "start" and component == "upload_scheduler":
            payload["upload_ran_now"] = upload_ran_now
            if upload_note:
                payload["upload_note"] = upload_note
        return self.send_json(payload)

    def start_scout_task(
        self, body: dict[str, Any], *, dry_run: bool, force: bool
    ) -> tuple[dict[str, Any] | None, int | None]:
        """Queue one scout run in the activity panel.

        Returns ``(payload, None)`` when started or ``(error_payload, status)``
        when it could not be started.  Both the explicit scout buttons and the
        Control center Start button use this so they behave identically.
        """

        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return {"error": str(exc)}, 400
        label = str(account_id or "Default (legacy)")

        def task() -> None:
            try:
                import scout

                summary = scout.run_scout(
                    settings,
                    limit=_optional_int(body.get("limit")),
                    dry_run=dry_run,
                    force=force,
                    log=ACTIVITY.note,
                )
                if summary.get("skipped"):
                    ACTIVITY.note(f"Scout {label}: {summary.get('reason') or 'skipped'}.")
                    return
                verb = "previewed" if dry_run else "queued"
                ACTIVITY.note(
                    f"Scout {label}: {verb} {len(summary.get('picked') or [])} of "
                    f"{summary.get('eligible') or 0} eligible video(s) "
                    f"({summary.get('candidates') or 0} found)."
                )
            except Exception as exc:  # noqa: BLE001 - keep the UI responsive
                ACTIVITY.note(f"Scout {label} failed: {exc}")

        started = ACTIVITY.start("scout", label, task)
        if not started:
            return {"error": "Another upload/search task is running."}, 409
        return {"started": True, "dry_run": dry_run}, None

    def api_scout(self, body: dict[str, Any]) -> None:
        """Run the popular-video finder for the selected account/brand."""

        # The UI button is an explicit "find now"; do not silently skip because
        # the daily scheduler already ran.
        payload, status = self.start_scout_task(
            body, dry_run=bool(body.get("dry_run")), force=bool(body.get("force", True))
        )
        if status:
            return self.send_error_json((payload or {}).get("error") or "Scout failed", status)
        return self.send_json(payload or {"started": True})

    def _upload_job(self, story: str, body: dict[str, Any], settings: dict[str, Any]) -> None:
        def task() -> None:
            pipeline.upload_story(
                story,
                settings=settings,
                platforms=body.get("platforms"),
                dry_run=bool(body.get("dry_run", settings.get("dry_run_upload"))),
                shorts_per_day=body.get("shorts_per_day"),
                log=ACTIVITY.note,
            )
            ACTIVITY.note(f"Upload finished for {story}.")

        started = ACTIVITY.start("upload", story, task)
        if not started:
            return self.send_error_json("An upload is already running.", 409)
        return self.send_json({"started": True})

    def api_save_settings(self, body: dict[str, Any]) -> None:
        allowed = {
            "account_id",
            "target_clips",
            "clip_min_seconds",
            "clip_max_seconds",
            "platforms",
            "publish_time",
            "shorts_per_day",
            "tiktok_publish_time",
            "dry_run_upload",
            "auto_schedule_uploads",
            "schedule_upload_at",
            "schedule_upload_retry_minutes",
            "openshorts_input",
            "openshorts_chunk_minutes",
            "auto_start_docker",
            "captions",
            "auto_hook",
            "auto_hook_style",
            "layouts",
            "max_uploads",
            "start_date",
            "openshorts_api_url",
            "data_dir",
            "flow_dir",
            "openshorts_dir",
            "openshorts_gemini_key",
            "openshorts_sync_gemini_key",
            "youtube_cdp_url",
            "youtube_chrome_profile",
            "tiktok_cdp_url",
            "tiktok_chrome_profile",
            "generate_hashtags",
            "veed_hashtags_url",
            "veed_hashtags_api_url",
            "veed_timeout_seconds",
            "veed_hashtag_limit",
            "credit_source_channel",
        }
        values = {key: value for key, value in body.items() if key in allowed}
        account_id = str(body.get("account_id") or "").strip() or self.pinned_account_id()
        pinned = self.pinned_account_id()
        if pinned and account_id != pinned:
            return self.send_error_json(
                f"This Clipper window is pinned to {pinned}; "
                f"open the other brand's window to change its settings.",
                400,
            )
        if "dry_run_upload" in values:
            values["dry_run_upload"] = cfg.as_bool(values["dry_run_upload"])
        if "generate_hashtags" in values:
            values["generate_hashtags"] = cfg.as_bool(values["generate_hashtags"])
        if "credit_source_channel" in values:
            values["credit_source_channel"] = cfg.as_bool(values["credit_source_channel"])
        if "openshorts_sync_gemini_key" in values:
            values["openshorts_sync_gemini_key"] = cfg.as_bool(
                values["openshorts_sync_gemini_key"]
            )
        path = cfg.save_settings(values, account_id=account_id)
        return self.send_json(
            {
                "saved": str(path),
                "settings": cfg.masked_settings(cfg.load_settings(account_id=account_id)),
            }
        )

    def api_login(self, body: dict[str, Any]) -> None:
        """Open the sign-in tab for one platform (or all) in its own profile."""

        platform = str(body.get("platform") or "").strip().lower()
        platforms = [platform] if platform else ["all"]
        account_id = str(body.get("account_id") or "").strip()
        try:
            opened = upload.open_login(
                self.settings(account_id),
                platforms,
                account_id=account_id or None,
                log=ACTIVITY.note,
            )
        except Exception as exc:  # noqa: BLE001 - browser/profile failures
            return self.send_error_json(str(exc), 400)
        return self.send_json({"opened": opened})

    def api_published_reschedule(self, body: dict[str, Any]) -> None:
        account_id = str(body.get("account_id") or "").strip()
        try:
            settings = self.settings(account_id)
        except ValueError as exc:
            return self.send_error_json(str(exc), 400)
        apply = bool(body.get("apply"))

        def task() -> None:
            try:
                summary = published.reschedule(
                    settings,
                    story=str(body.get("story") or ""),
                    part=_optional_int(body.get("part")),
                    video_id=str(body.get("video_id") or ""),
                    title=str(body.get("title") or ""),
                    when=str(body.get("when") or ""),
                    start_date=str(body.get("start_date") or ""),
                    publish_time=str(body.get("time") or ""),
                    interval_days=int(body.get("interval_days") or 1),
                    apply=apply,
                    cdp_url=str(body.get("cdp_url") or ""),
                    log=ACTIVITY.note,
                )
                if summary.get("dry_run"):
                    if not summary.get("count"):
                        ACTIVITY.note("Nothing to re-date.")
                    for item in summary.get("plan", []):
                        ACTIVITY.note(
                            f"{item['story']} part {item['part']}: "
                            f"{item['current'] or '?'} -> {item['scheduled_at']}  "
                            f"{item['title']}"
                        )
                else:
                    for item in summary.get("results", []):
                        if item.get("error"):
                            ACTIVITY.note(
                                f"FAILED {item['story']} part {item['part']}: {item['error']}"
                            )
                        else:
                            ACTIVITY.note(
                                f"Moved {item['story']} part {item['part']} -> "
                                f"{item['scheduled_at']}"
                            )
            except Exception as exc:  # noqa: BLE001 - report to the UI
                ACTIVITY.note(f"RESCHEDULE ERROR: {exc}")

        started = ACTIVITY.start(
            "reschedule", str(body.get("story") or ""), task
        )
        if not started:
            return self.send_error_json("Another upload/reschedule is running.", 409)
        return self.send_json({"started": True, "apply": apply})

    # -- static/media ------------------------------------------------------
    def serve_index(self) -> None:
        if not INDEX_PATH.is_file():
            return self.send_error_json("web/index.html is missing", 500)
        body = INDEX_PATH.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_media(self, relative: str, account_id: str | None = None) -> None:
        # A preview opened while a brand is selected must read that brand's
        # library, even when a different brand is saved as the default.
        settings = self.settings(account_id)
        paths = cfg.paths_for(settings)
        target = store.resolve_media(paths, relative)
        if target is None:
            return self.send_error_json("Media not found", 404)
        self.serve_file(target)

    def serve_file(self, target: Path) -> None:
        try:
            size = target.stat().st_size
        except OSError:
            return self.send_error_json("Media not found", 404)
        content_type = (
            MIME_FALLBACK.get(target.suffix.lower())
            or mimetypes.guess_type(target.name)[0]
            or "application/octet-stream"
        )
        start, end = 0, size - 1
        status = 200
        range_header = (self.headers.get("Range") or "").strip()
        if range_header.startswith("bytes="):
            spec = range_header[6:].split(",")[0].strip()
            first, _, last = spec.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    start = max(0, size - int(last))
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                status = 206
            except ValueError:
                start, end, status = 0, size - 1, 200
        length = max(0, end - start + 1)

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with target.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return


def _media_url(paths: cfg.Paths, value: Any) -> str:
    if not value:
        return ""
    try:
        target = Path(str(value)).resolve()
        relative = target.relative_to(paths.data.resolve())
    except (OSError, ValueError):
        return ""
    return "/media/" + relative.as_posix()


def _decorate_job(job: dict[str, Any], paths: cfg.Paths) -> dict[str, Any]:
    decorated = dict(job)
    clips: list[dict[str, Any]] = []
    for clip in job.get("clips") or []:
        if not isinstance(clip, dict):
            continue
        item = dict(clip)
        item["media"] = _media_url(paths, item.get("path"))
        clips.append(item)
    decorated["clips"] = clips
    decorated["source_media"] = _media_url(paths, decorated.get("source_path"))
    final = paths.library / str(decorated.get("story") or "") / "video" / "final_video.mp4"
    decorated["final_media"] = _media_url(paths, final) if final.is_file() else ""
    return decorated


def _optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _probe_host(host: str) -> str:
    return "127.0.0.1" if host in {"0.0.0.0", "::", "localhost"} else host


def _port_in_use(host: str, port: int) -> bool:
    """Whether something is already accepting connections on ``host:port``.

    Do not rely on ``bind()`` failing: on Windows ``ThreadingHTTPServer`` sets
    ``SO_REUSEADDR``, so a second UI can silently share flow's port instead of
    moving to a free one.  A connect probe avoids that trap and is not confused
    by a previous server's TIME_WAIT sockets.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        return probe.connect_ex((_probe_host(host), port)) == 0


def _flow_server_on(host: str, port: int) -> bool:
    """True when ``host:port`` is flow's dashboard, not another Clipper UI."""

    try:
        with urllib.request.urlopen(
            f"http://{_probe_host(host)}:{port}/", timeout=1.0
        ) as response:
            return response.headers.get("Server", "").strip().lower().startswith("flow/")
    except (OSError, URLError, ValueError):
        return False


def _bind_ui(
    host: str, port: int, *, allow_flow_fallback: bool
) -> tuple[ThreadingHTTPServer, int]:
    """Bind the UI, stepping past flow's dashboard when both use 8765.

    The default port is 8766 so Flow can keep 8765 in either start order.  An
    explicit 8765 still works: if Flow answers there, Clipper steps to the next
    free port.

    A second *Clipper* must still fail: two workers against one data folder
    would download the same job into one ``.part`` file.  Flow is a different
    app with its own state, so it is safe to share the machine by moving
    Clipper to the next free port when flow got there first.
    """

    def occupied(candidate: int) -> bool:
        return _port_in_use(host, candidate)

    if occupied(port):
        if not allow_flow_fallback or not _flow_server_on(host, port):
            raise SystemExit(
                f"Clipper cannot use {host}:{port}: another server is listening.\n"
                "Stop the other instance, or use --port to pick a different one."
            )
        print(f"Port {port} is used by the FLOW dashboard; looking for a free port.")
        for candidate in range(port + 1, port + 21):
            if not occupied(candidate):
                port = candidate
                break
        else:
            raise SystemExit(
                f"FLOW is on {host}:{port}, but every port through {port + 20} is taken.\n"
                "Stop another service or pass --port to pick a specific one."
            )

    try:
        return ThreadingHTTPServer((host, port), Handler), port
    except OSError as exc:
        raise SystemExit(
            f"Clipper cannot bind {host}:{port} ({exc}).\n"
            "Stop the other instance, or use --port to pick a different one."
        ) from exc


def serve(
    host: str | None = None,
    port: int | None = None,
    *,
    open_browser: bool = False,
    start_worker: bool = False,
) -> None:
    settings = cfg.load_settings()
    host = host or str(settings.get("http_host") or "127.0.0.1")
    explicit_port = port is not None
    port = int(port or cfg.as_int(settings.get("http_port"), 8765))
    server, port = _bind_ui(host, port, allow_flow_fallback=not explicit_port)
    if start_worker:
        pipeline.start_worker(settings=settings, log=ACTIVITY.note)

    url = f"http://{host}:{port}/"
    print(f"Clipper UI: {url}")
    print(f"Data folder: {cfg.paths_for(settings).data}")
    if open_browser:
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    serve(open_browser=True)
