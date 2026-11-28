"""Thin client for the self-hosted OpenShorts REST API.

OpenShorts does the actual work: whole-VOD transcription, AI moment picking,
9:16 reframing with face tracking, burned captions/hooks and platform metadata.
This module only submits a job, streams its progress logs and downloads the
finished clips.

Two ingest modes are supported:

* ``file`` - the local archive is streamed into ``/api/uploads``.  This is the
  default: the VOD is never downloaded twice.  The server's
  ``MAX_FILE_SIZE_MB`` caps it (a self-hosted instance can raise it).
* ``url``  - OpenShorts downloads the source itself, for sources too large to
  upload to it.
* ``auto`` - ``file`` first, then ``url`` if the upload cap rejects the file.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import config as cfg
import store

HOOK_STYLES = {
    "pill",
    "classic",
    "dark",
    "yellow",
    "red",
    "outline",
    "outline_yellow",
}
LAYOUTS = {"auto", "none", "split", "screencast", "speaker_cut", "punch_in"}
DONE = {"completed", "done", "success", "succeeded"}
FAILED = {"failed", "error", "cancelled", "canceled"}


class OpenShortsError(RuntimeError):
    """OpenShorts rejected the job or could not finish it."""


class OpenShortsUnavailable(OpenShortsError):
    """The API is not reachable (usually Docker is not running)."""


class OpenShortsCancelled(OpenShortsError):
    """The user cancelled while polling."""


class OpenShortsTooLarge(OpenShortsError):
    """The local archive exceeds the instance's upload cap; use URL mode."""


def _detail(payload: Any) -> str:
    if isinstance(payload, dict):
        value = payload.get("detail") or payload.get("error") or payload
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False)
    return str(payload)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _dotenv_value(text: str) -> str:
    """One-line double-quoted dotenv value (python-dotenv expands ``\\n``)."""

    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


def openshorts_env_path(settings: dict[str, Any]) -> Path:
    configured = str(settings.get("openshorts_env_file") or "").strip()
    return (
        Path(configured).expanduser()
        if configured
        else cfg.openshorts_dir(settings) / ".env"
    )


def upsert_openshorts_env(
    settings: dict[str, Any], values: dict[str, str]
) -> tuple[Path, bool]:
    """Set one or more ``.env`` values, preserving every other line.

    Returns ``(path, changed)``.  Values are written as quoted dotenv strings
    so cookies can contain newlines without becoming extra config lines.
    """

    env_path = openshorts_env_path(settings)
    try:
        previous = env_path.read_text(encoding="utf-8")
    except OSError:
        previous = ""
    lines = previous.splitlines()
    for name, value in values.items():
        entry = f"{name}={_dotenv_value(value)}"
        replaced = False
        for index, line in enumerate(lines):
            if line.startswith(f"{name}=") and not replaced:
                lines[index] = entry
                replaced = True
        if not replaced:
            lines.append(entry)
    new_text = "\n".join(lines) + "\n"
    if previous == new_text:
        return env_path, False
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(new_text, encoding="utf-8")
    return env_path, True


def write_openshorts_cookies(
    settings: dict[str, Any], cookie_text: str
) -> tuple[Path, bool]:
    """Store ``YOUTUBE_COOKIES`` in the OpenShorts ``.env`` file."""

    return upsert_openshorts_env(
        settings, {"YOUTUBE_COOKIES": cookie_text.rstrip("\n") + "\n"}
    )


def write_openshorts_gemini_key(
    settings: dict[str, Any], key: str
) -> tuple[Path, bool]:
    """Store ``GEMINI_API_KEY`` in the OpenShorts ``.env`` file."""

    return upsert_openshorts_env(settings, {"GEMINI_API_KEY": key.strip()})


def _backend_running() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    try:
        state = subprocess.run(
            [
                docker,
                "inspect",
                "-f",
                "{{.State.Running}}",
                "openshorts-backend",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return state.returncode == 0 and state.stdout.strip() == "true"


def _restart_for_env(
    settings: dict[str, Any],
    env_path: Path,
    marker: Path,
    digest: str,
    label: str,
    log: Callable[[str], None] | None,
    changed: bool,
) -> bool:
    """Restart the backend once when a synced ``.env`` value differs."""

    try:
        applied = marker.read_text(encoding="utf-8").strip() == digest
    except OSError:
        applied = False
    if applied:
        return False

    if _backend_running():
        if log:
            log(f"Restarting OpenShorts so it picks up {label}...")
        try:
            subprocess.run(
                ["docker", "restart", "openshorts-backend"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if log:
                log(f"Could not restart OpenShorts: {exc}")
            return False
        deadline = time.monotonic() + 180
        client = OpenShortsClient(settings)
        while time.monotonic() < deadline:
            if client.health(timeout=3):
                _write_marker(marker, digest)
                if log:
                    log(f"OpenShorts {label} synced via {env_path.name}.")
                return True
            time.sleep(4)
        if log:
            log(f"OpenShorts did not come back after the {label} update.")
        return False

    _write_marker(marker, digest)
    if log and changed:
        log(f"Saved {label} for OpenShorts in {env_path}.")
    return changed


def sync_youtube_cookies(
    settings: dict[str, Any],
    cookie_file: Path | None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Make OpenShorts' own yt-dlp use the same signed-in session.

    OpenShorts reads ``YOUTUBE_COOKIES`` from ``.env`` at process start, so a
    changed value requires a backend restart.  Jobs resume after the restart.
    """

    if not cfg.as_bool(settings.get("openshorts_sync_cookies"), True):
        return False
    if cookie_file is None or not cookie_file.is_file():
        return False
    try:
        cookie_text = cookie_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if ".youtube.com" not in cookie_text:
        if log:
            log("Cookie jar has no youtube.com entries; skipping OpenShorts sync.")
        return False

    env_path, changed = write_openshorts_cookies(settings, cookie_text)
    digest = hashlib.sha256(cookie_text.encode("utf-8")).hexdigest()
    marker = cfg.paths_for(settings).state / "openshorts_cookies.sha256"
    return _restart_for_env(
        settings, env_path, marker, digest, "the YouTube cookies", log, changed
    )


def sync_gemini_key(
    settings: dict[str, Any], log: Callable[[str], None] | None = None
) -> bool:
    """Mirror the AI key into OpenShorts' ``.env`` so jobs never lose it.

    Clipper already sends ``X-Gemini-Key`` on every API request.  A backend
    that was started without that header (or a job resumed after a restart)
    still needs the key in its own environment.  Writing it here makes the
    header and the env fallback agree.
    """

    if not cfg.as_bool(settings.get("openshorts_sync_gemini_key"), True):
        return False
    key = cfg.flow_gemini_key(settings).strip()
    if not key:
        return False
    env_path, changed = write_openshorts_gemini_key(settings, key)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    marker = cfg.paths_for(settings).state / "openshorts_gemini.sha256"
    return _restart_for_env(
        settings, env_path, marker, digest, "the Gemini key", log, changed
    )


def env_has_gemini_key(settings: dict[str, Any]) -> bool:
    """Whether the OpenShorts ``.env`` already carries an AI key."""

    try:
        text = openshorts_env_path(settings).read_text(encoding="utf-8")
    except OSError:
        return False
    return any(
        line.startswith("GEMINI_API_KEY=") and len(line.split("=", 1)[1].strip()) > 2
        for line in text.splitlines()
    )


def _write_marker(path: Path, digest: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(digest + "\n", encoding="utf-8")
    except OSError:
        pass


class OpenShortsClient:
    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self.base_url = (
            str(settings.get("openshorts_api_url") or cfg.OPENSHORTS_DEFAULT_URL)
            .strip()
            .rstrip("/")
        )
        self.headers = cfg.api_headers(settings)
        self.poll_seconds = max(
            2.0, cfg.as_float(settings.get("openshorts_poll_seconds"), 10)
        )
        self.job_timeout = max(
            0.0, cfg.as_float(settings.get("openshorts_job_timeout"), 43200)
        )

    # -- infrastructure ----------------------------------------------------
    def health(self, timeout: float = 4.0) -> bool:
        try:
            status, _ = self._request("GET", "/health", timeout=timeout)
        except OpenShortsUnavailable:
            return False
        return status == 200

    def ensure_server(self, log: Callable[[str], None] | None = None) -> bool:
        """Start Docker Desktop / compose when needed, then wait for health."""

        # Make the AI key part of the backend's own environment before any job
        # is submitted.  A change restarts the backend once; unchanged keys are
        # just a marker read.  This fixes jobs that used to fail with
        # "GEMINI_API_KEY not found" even though Clipper sent X-Gemini-Key.
        sync_gemini_key(self.settings, log)
        if self.health():
            return True
        if not cfg.as_bool(self.settings.get("auto_start_docker"), True):
            if log:
                log("OpenShorts is down and auto_start_docker is disabled.")
            return False

        cfg.apply_flow_environment(self.settings)
        started = False
        flow = cfg.flow_dir(self.settings)
        if flow.is_dir() and str(flow) not in sys.path:
            sys.path.insert(0, str(flow))
        try:
            import openshorts_backend  # flow's Docker/start helper

            if log:
                log(f"Starting OpenShorts from {cfg.openshorts_dir(self.settings)} ...")
            started = bool(openshorts_backend.ensure_server())
        except Exception as exc:  # noqa: BLE001 - fall back to our own compose call
            if log:
                log(f"flow's OpenShorts starter is unavailable ({exc}); trying docker compose directly.")
            started = self._compose_up(log)

        if not started:
            return False

        deadline = time.monotonic() + max(
            30, cfg.as_int(self.settings.get("docker_wait_seconds"), 240)
        )
        while time.monotonic() < deadline:
            if self.health():
                if log:
                    log(f"OpenShorts API ready at {self.base_url}.")
                return True
            time.sleep(4)
        if log:
            log("OpenShorts did not become healthy in time.")
        return False

    def _compose_up(self, log: Callable[[str], None] | None = None) -> bool:
        folder = cfg.openshorts_dir(self.settings)
        compose = folder / "docker-compose.yml"
        if not compose.is_file():
            if log:
                log(f"OpenShorts checkout not found: {folder}")
            return False
        docker = shutil.which("docker")
        if not docker:
            self._launch_docker_desktop(log)
            docker = shutil.which("docker")
        if not docker:
            if log:
                log("docker CLI not found. Start Docker Desktop manually.")
            return False
        try:
            result = subprocess.run(
                [docker, "compose", "up", "-d"],
                cwd=str(folder),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if log:
                log(f"docker compose failed: {exc}")
            return False
        if result.returncode != 0:
            tail = (result.stderr or result.stdout or "").strip().splitlines()
            if log:
                log("docker compose failed: " + (" | ".join(tail[-3:]) or "unknown error"))
            return False
        return True

    def _launch_docker_desktop(self, log: Callable[[str], None] | None = None) -> None:
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            Path(local) / "Programs" / "DockerDesktop" / "Docker Desktop.exe"
            if local
            else Path("__missing__"),
            Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"),
        ]
        for candidate in candidates:
            if candidate.is_file():
                if log:
                    log(f"Launching Docker Desktop: {candidate}")
                try:
                    subprocess.Popen(
                        [str(candidate)],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except OSError:
                    continue
                deadline = time.monotonic() + 180
                while time.monotonic() < deadline:
                    if shutil.which("docker"):
                        probe = subprocess.run(
                            ["docker", "info"],
                            capture_output=True,
                            timeout=20,
                            creationflags=getattr(
                                subprocess, "CREATE_NO_WINDOW", 0
                            ),
                        )
                        if probe.returncode == 0:
                            return
                    time.sleep(3)
                return

    # -- job submission ----------------------------------------------------
    def process_options(
        self,
        *,
        target_clips: int | None = None,
        clip_min_seconds: float | None = None,
        clip_max_seconds: float | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        minimum = cfg.as_float(
            clip_min_seconds
            if clip_min_seconds is not None
            else settings.get("clip_min_seconds"),
            15,
        )
        maximum = cfg.as_float(
            clip_max_seconds
            if clip_max_seconds is not None
            else settings.get("clip_max_seconds"),
            60,
        )
        minimum = max(5, min(175, int(minimum)))
        maximum = max(10, min(180, int(maximum)))
        if maximum < minimum + 5:
            maximum = min(180, minimum + 5)

        target = cfg.as_int(
            target_clips
            if target_clips is not None
            else settings.get("target_clips"),
            10,
        )

        raw_layouts = settings.get("layouts") or "auto"
        if isinstance(raw_layouts, (list, tuple)):
            raw_layouts = ",".join(str(item) for item in raw_layouts)
        layouts = [
            item.strip().lower()
            for item in str(raw_layouts).replace(";", ",").split(",")
            if item.strip().lower() in LAYOUTS
        ]
        style = str(settings.get("auto_hook_style") or "pill").strip().lower()

        options: dict[str, Any] = {
            "acknowledged": True,
            "output_format": "vertical",
            "layouts": ",".join(layouts or ["auto"]),
            "captions": cfg.as_bool(settings.get("captions"), True),
            "auto_hook": cfg.as_bool(settings.get("auto_hook"), True),
            "auto_hook_style": style if style in HOOK_STYLES else "pill",
            "clip_min_seconds": minimum,
            "clip_max_seconds": maximum,
        }
        if 1 <= target <= 15:
            options["target_clips"] = target
        return options

    def submit_url(
        self,
        url: str,
        options: dict[str, Any],
        log: Callable[[str], None] | None = None,
    ) -> str:
        body = {"url": url, **options}
        status, payload = self._request(
            "POST", "/api/process", body=body, timeout=180
        )
        if status < 400 and isinstance(payload, dict) and payload.get(
            "needs_confirmation"
        ):
            if log:
                log("OpenShorts asked to confirm a low-resolution source; retrying.")
            body["force_low_quality"] = True
            status, payload = self._request(
                "POST", "/api/process", body=body, timeout=180
            )
        if status >= 400:
            raise self._submission_error(payload)
        job_id = payload.get("job_id") if isinstance(payload, dict) else None
        if not job_id:
            raise OpenShortsError(
                f"OpenShorts did not return a job id: {_detail(payload)}"
            )
        if log:
            log(f"OpenShorts job {job_id} accepted.")
        return str(job_id)

    def submit_file(
        self,
        path: str | Path,
        options: dict[str, Any],
        log: Callable[[str], None] | None = None,
    ) -> str:
        video = Path(path)
        if not video.is_file() or video.stat().st_size <= 0:
            raise OpenShortsError(f"Source file is missing or empty: {video}")
        size = video.stat().st_size
        status, slot = self._request(
            "POST",
            "/api/uploads",
            body={"filename": video.name},
            timeout=60,
        )
        if status >= 400 or not isinstance(slot, dict) or not slot.get("upload_id"):
            raise OpenShortsError(
                f"OpenShorts could not reserve an upload: {_detail(slot)}"
            )
        max_mb = _as_int(slot.get("max_mb"), 0)
        if max_mb and size > max_mb * 1024 * 1024:
            # Reserve nothing; Clipper falls back to URL mode for this job.
            self._delete_upload(str(slot["upload_id"]))
            raise OpenShortsTooLarge(
                f"The source is {size / (1024**3):.2f} GB but this OpenShorts "
                f"instance accepts {max_mb} MB per upload. Raise "
                "MAX_FILE_SIZE_MB for the backend container, or set "
                "openshorts_input='url'."
            )

        upload_url = str(slot.get("upload_url") or f"/api/uploads/{slot['upload_id']}")
        if log:
            log(
                f"Uploading local source to OpenShorts "
                f"({size / (1024**3):.2f} GB)..."
            )
        self._stream_put(upload_url, video)
        status, submitted = self._request(
            "POST",
            "/api/process",
            body={**options, "upload_id": slot["upload_id"]},
            timeout=180,
        )
        if status >= 400:
            raise self._submission_error(submitted)
        job_id = submitted.get("job_id") if isinstance(submitted, dict) else None
        if not job_id:
            raise OpenShortsError(
                f"OpenShorts did not return a job id: {_detail(submitted)}"
            )
        if log:
            log(f"OpenShorts job {job_id} accepted (local upload).")
        return str(job_id)

    def _delete_upload(self, upload_id: str) -> None:
        """Best-effort cleanup of a reserved (unused or oversized) slot."""

        try:
            self._request("DELETE", f"/api/uploads/{upload_id}", timeout=30)
        except OpenShortsError:
            pass

    def _submission_error(self, payload: Any) -> OpenShortsError:
        text = _detail(payload)
        lowered = text.lower()
        if "gemini" in lowered or "api key" in lowered or "model" in lowered:
            return OpenShortsError(
                "OpenShorts needs an AI key. Set openshorts_gemini_key in "
                "settings.json (or OPENSHORTS_GEMINI_KEY / GEMINI_API_KEY), "
                "or configure LLM_BASE_URL in the OpenShorts .env."
            )
        if "url ingest is disabled" in lowered:
            return OpenShortsError(
                "URL ingest is disabled in this OpenShorts deployment. "
                "Use openshorts_input='file' and point it at the archive."
            )
        return OpenShortsError(f"OpenShorts rejected the job: {text}")

    # -- job monitoring ----------------------------------------------------
    def status(self, job_id: str) -> tuple[int, Any]:
        return self._request("GET", f"/api/status/{job_id}", timeout=120)

    def wait(
        self,
        job_id: str,
        *,
        on_log: Callable[[str], None] | None = None,
        on_tick: Callable[[dict[str, Any], float], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Poll until the job finishes and return its ``result`` dict."""

        started = time.monotonic()
        seen = 0
        last_notice = 0.0
        timeout = self.job_timeout
        unreachable_since: float | None = None
        # The backend can briefly refuse connections while it restarts or while
        # a heavy stage (transcription) starves it.  A blip must never throw
        # away hours of work, so poll through it for a few minutes.
        grace = float(self.settings.get("openshorts_unreachable_grace") or 300.0)
        while True:
            if should_cancel and should_cancel():
                raise OpenShortsCancelled("Cancelled while OpenShorts was working.")
            elapsed = time.monotonic() - started
            if timeout and elapsed > timeout:
                raise OpenShortsError(
                    f"OpenShorts job {job_id} passed the "
                    f"{timeout / 3600:.1f}h timeout."
                )
            try:
                status, state = self.status(job_id)
            except OpenShortsUnavailable as exc:
                unreachable_since = unreachable_since or elapsed
                if elapsed - unreachable_since > grace:
                    raise
                if on_log:
                    on_log(f"OpenShorts unreachable, retrying: {exc}")
                time.sleep(max(5.0, self.poll_seconds))
                continue
            unreachable_since = None
            if status == 404:
                raise OpenShortsError(
                    f"OpenShorts lost job {job_id} (server restarted or the "
                    "job was cleaned up)."
                )
            if status >= 400 or not isinstance(state, dict):
                raise OpenShortsError(
                    f"OpenShorts status failed: {_detail(state)}"
                )
            logs = state.get("logs") or []
            if isinstance(logs, list):
                for line in logs[seen:]:
                    if on_log:
                        on_log(str(line))
                seen = len(logs)
            phase = str(state.get("status") or "").lower()
            if on_tick:
                on_tick(state, elapsed)
            if phase in DONE:
                result = state.get("result")
                return result if isinstance(result, dict) else {}
            if phase in FAILED:
                tail = " | ".join(str(line) for line in logs[-3:])
                raise OpenShortsError(
                    f"OpenShorts job {job_id} {phase}."
                    + (f" {tail}" if tail else "")
                )
            if elapsed - last_notice >= 60:
                last_notice = elapsed
                if on_log:
                    on_log(
                        f"Still working: {phase or 'queued'} "
                        f"({elapsed / 60:.0f} min elapsed)"
                    )
            time.sleep(self.poll_seconds)

    # -- results -----------------------------------------------------------
    @staticmethod
    def clips(result: dict[str, Any]) -> list[dict[str, Any]]:
        clips = result.get("clips") if isinstance(result, dict) else None
        if not isinstance(clips, list):
            return []
        return [clip for clip in clips if isinstance(clip, dict)]

    def download_clip(
        self,
        clip: dict[str, Any],
        destination: str | Path,
    ) -> Path:
        relative = (
            clip.get("download_url")
            or clip.get("video_url")
            or clip.get("url")
            or clip.get("clip_url")
        )
        if not relative:
            raise OpenShortsError("OpenShorts returned a clip without a video URL.")
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".part")
        url = self._absolute(str(relative))
        request = urllib.request.Request(
            url,
            headers={
                **self.headers,
                "Accept": "*/*",
                "User-Agent": "clipper/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                with temp.open("wb") as out:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise OpenShortsError(
                f"Could not download a clip ({exc.code}): {body[:300]}"
            ) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise OpenShortsError(f"Could not download a clip: {exc}") from exc
        if not temp.is_file() or temp.stat().st_size <= 0:
            raise OpenShortsError("OpenShorts returned an empty clip.")
        target.parent.mkdir(parents=True, exist_ok=True)
        store.replace_file(temp, target)
        return target

    # -- HTTP --------------------------------------------------------------
    def _absolute(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        data: bytes | None = None,
        timeout: float = 120,
    ) -> tuple[int, Any]:
        headers = dict(self.headers)
        payload = data
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._absolute(path),
            data=payload,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = int(exc.code)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OpenShortsUnavailable(
                f"Cannot reach OpenShorts at {self.base_url} ({exc})."
            ) from exc

        if not raw:
            return status, {}
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return status, raw

    def _stream_put(self, url: str, source: Path) -> None:
        parsed = urllib.parse.urlsplit(self._absolute(url))
        connection_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_cls(parsed.hostname, parsed.port, timeout=600)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        size = source.stat().st_size
        headers = {
            **self.headers,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
        }
        try:
            connection.putrequest("PUT", path)
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            with source.open("rb") as handle:
                while True:
                    chunk = handle.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    connection.send(chunk)
            response = connection.getresponse()
            body = response.read().decode("utf-8", "replace")
            if response.status >= 400:
                raise OpenShortsError(
                    f"OpenShorts rejected the upload ({response.status}): {body[:500]}"
                )
        except (http.client.HTTPException, OSError) as exc:
            raise OpenShortsError(f"Upload to OpenShorts failed: {exc}") from exc
        finally:
            connection.close()


# --------------------------------------------------------------------------- #
# Clip ordering / metadata
# --------------------------------------------------------------------------- #

def sort_clips(clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Best clips first, keeping the AI's order when it gave no scores."""

    scored = [
        clip
        for clip in clips
        if isinstance(clip.get("predicted_score"), (int, float))
        or str(clip.get("predicted_score") or "").replace(".", "", 1).isdigit()
    ]
    if not scored:
        return list(clips)

    def key(clip: dict[str, Any]) -> float:
        try:
            return float(clip.get("predicted_score") or 0)
        except (TypeError, ValueError):
            return 0.0

    return sorted(clips, key=key, reverse=True)


def build_clip_records(
    clips: list[dict[str, Any]],
    *,
    paths: cfg.Paths,
    story: str,
    default_title: str,
    job_id: str,
    already_downloaded: dict[int, Path] | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Turn OpenShorts clip payloads into flow's metadata records.

    ``already_downloaded`` maps the original 1-based OpenShorts index to the
    final numbered file, used when re-reading a job after a crash.
    ``offset`` is the number of clips already published by earlier chunks, so
    parts keep counting across a chunked VOD.
    """

    records: list[dict[str, Any]] = []
    for index, clip in enumerate(clips, 1):
        part = offset + index
        path = (
            (already_downloaded or {}).get(index)
            or store.short_output_path(paths, story, part)
        )
        title = str(
            clip.get("video_title_for_youtube_short")
            or clip.get("title")
            or default_title
            or ""
        ).strip()
        description = str(
            clip.get("video_description_for_instagram")
            or clip.get("video_description_for_tiktok")
            or clip.get("description")
            or ""
        ).strip()
        tiktok_caption = str(
            clip.get("video_description_for_tiktok")
            or clip.get("description")
            or ""
        ).strip()
        records.append(
            {
                "part": part,
                "path": str(path),
                "title": title,
                "description": description,
                "tiktok_caption": tiktok_caption,
                "hook": str(clip.get("viral_hook_text") or "").strip(),
                "why": str(clip.get("why") or "").strip(),
                "score": clip.get("predicted_score"),
                "start": clip.get("start"),
                "end": clip.get("end"),
                "layout_ranges": clip.get("layout_ranges"),
                "job_id": job_id,
            }
        )
    return records
