"""Job registry, library layout and small media helpers.

The on-disk layout intentionally mirrors flow's ``output/<story>/`` structure so
flow's uploaders can consume it without changes::

    <data>/jobs/<story>/source.mp4          full VOD archive
    <data>/jobs/<story>/source.json         source metadata

    <data>/library/<story>/video/final_video.mp4   hardlink/copy of source
    <data>/library/<story>/title.txt
    <data>/library/<story>/description.txt
    <data>/library/<story>/shorts/<story>_short_01.mp4
    <data>/library/<story>/shorts/metadata.json

``metadata.json`` has the same shape flow's ``openshorts_backend`` writes, so
``shorts_service`` and both uploaders reuse the AI titles, captions, hooks and
scores exactly as they do in flow.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import config as cfg

SHORTS_DIR_NAME = "shorts"
METADATA_NAME = "metadata.json"
SOURCE_NAME = "source.mp4"
DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def epoch_story(epoch: float | None = None) -> str:
    return f"story_{int(epoch if epoch is not None else time.time())}"


def detect_platform(url: str) -> str:
    host = ""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "unknown"
    if host.endswith("youtu.be") or "youtube.com" in host:
        return "youtube"
    if "kick.com" in host:
        return "kick"
    return "unknown"


def is_probably_supported(url: str) -> bool:
    return detect_platform(url) != "unknown"


def safe_name(value: str, fallback: str = "clip", limit: int = 80) -> str:
    text = re.sub(r"[^\w\-. ]+", "", value or "", flags=re.UNICODE).strip()
    text = re.sub(r"\s+", " ", text)
    return (text[:limit].strip() or fallback)


@contextlib.contextmanager
def file_lock(
    path: str | Path,
    *,
    timeout: float | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> Any:
    """Exclusive lock shared by every Clipper process.

    Yields ``True`` once the lock is held (or ``False`` when ``timeout``
    expires or ``should_cancel`` becomes true).  Used to keep the web worker and
    a CLI run from working on the same download at the same time.
    """

    lock_path = Path(path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
    except OSError:
        yield False
        return

    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    acquired = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - Windows is the target platform
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if should_cancel and should_cancel():
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
        yield acquired
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


# --------------------------------------------------------------------------- #
# JSON helpers
# --------------------------------------------------------------------------- #

def json_safe(value: Any) -> Any:
    """Return a JSON-safe copy, replacing non-finite floats with ``None``.

    flow's uploaders return ``float('inf')`` for "no schedule limit".  Python's
    json module writes that as a bare ``Infinity`` token, which browsers reject,
    so state written by Clipper must never contain it.
    """

    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def json_loads(text: str | bytes) -> Any:
    """Parse JSON, accepting legacy ``Infinity``/``NaN`` written by Python."""

    return json.loads(text, parse_constant=lambda _name: None)


def read_json(path: str | Path, default: Any = None) -> Any:
    try:
        return json_loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def replace_file(source: Path, target: Path, *, attempts: int = 30) -> None:
    """Rename ``source`` over ``target``, tolerating Windows sharing violations.

    Readers (``clipper.py list``, the web UI, an editor) open JSON state without
    ``FILE_SHARE_DELETE``, so a rename that lands during a read fails with
    ``WinError 5`` ("Access is denied").  Those reads last milliseconds, so a
    short retry turns a spurious failure into a no-op.
    """

    delay = 0.02
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.25)


def write_json(path: str | Path, payload: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name: a fixed ".tmp" lets two processes overwrite each
    # other's half-written file when they write outside the registry lock.
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(
        json.dumps(json_safe(payload), indent=2, ensure_ascii=False, allow_nan=False)
        + "\n",
        encoding="utf-8",
    )
    try:
        replace_file(tmp, target)
    except OSError:
        # Do not leave a temp file behind for every failed rename.
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def read_text(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


# --------------------------------------------------------------------------- #
# Job registry
# --------------------------------------------------------------------------- #

TERMINAL_STATUSES = {"ready", "failed", "cancelled", "interrupted"}
ACTIVE_STATUSES = {
    "queued",
    "downloading",
    "downloaded",
    "submitting",
    "clipping",
    "fetching_clips",
    "publishing",
    "uploading",
}


class JobStore:
    """Thread-safe JSON-backed job registry."""

    _registry: dict[str, "JobStore"] = {}
    _registry_lock = threading.Lock()

    def __new__(cls, path: str | Path) -> "JobStore":
        key = str(Path(path).resolve()).casefold()
        with cls._registry_lock:
            existing = cls._registry.get(key)
            if existing is not None:
                return existing
            instance = super().__new__(cls)
            cls._registry[key] = instance
            instance._initialized = False
            return instance

    def __init__(self, path: str | Path) -> None:
        if getattr(self, "_initialized", False):
            return
        self.path = Path(path)
        self._lock = threading.RLock()
        data = read_json(self.path, {})
        self._jobs: dict[str, dict[str, Any]] = data if isinstance(data, dict) else {}
        self._initialized = True

    # -- cross-process safety ---------------------------------------------
    def _refresh(self) -> None:
        """Reload when another process (web UI vs CLI) wrote the registry.

        A timestamp stamp is not enough: Windows keeps the same
        ``st_mtime_ns`` for two writes inside one clock tick (~15 ms), so an
        external write right after one of ours would be missed.  The registry
        is a few KB, so re-read and compare the parsed payload instead.
        """

        try:
            data = json_loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data != self._jobs:
            self._jobs = data

    @contextlib.contextmanager
    def _file_lock(self) -> Any:
        """Serialise read-modify-write cycles across processes."""

        lock_path = self.path.with_name(self.path.name + ".lock")
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+b")
        except OSError:
            yield
            return
        try:
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            else:  # pragma: no cover - Windows is the target platform
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()

    # -- reading -----------------------------------------------------------
    def all(self) -> list[dict[str, Any]]:
        with self._lock, self._file_lock():
            self._refresh()
            jobs = [dict(job) for job in self._jobs.values()]
        jobs.sort(
            key=lambda item: (
                str(item.get("created_at") or ""),
                # created_at only has second resolution; the story id (also
                # epoch based) keeps insertion order stable for ties.
                str(item.get("story") or item.get("id") or ""),
            ),
            reverse=True,
        )
        return jobs

    def get(self, story: str) -> dict[str, Any] | None:
        with self._lock, self._file_lock():
            self._refresh()
            job = self._jobs.get(story)
            return dict(job) if job else None

    def has_active(self) -> bool:
        with self._lock, self._file_lock():
            self._refresh()
            return any(
                str(job.get("status")) in ACTIVE_STATUSES
                for job in self._jobs.values()
            )

    # -- writing -----------------------------------------------------------
    def create(
        self,
        url: str,
        *,
        target_clips: int | None = None,
        clip_min_seconds: float | None = None,
        clip_max_seconds: float | None = None,
        auto_upload: bool = False,
        story: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock, self._file_lock():
            self._refresh()
            candidate = story or epoch_story()
            while candidate in self._jobs:
                candidate = epoch_story(time.time() + 1)
            job = {
                "id": candidate,
                "story": candidate,
                "url": url.strip(),
                "account_id": str(account_id or ""),
                "platform": detect_platform(url),
                "title": "",
                "channel": "",
                "duration": 0.0,
                "status": "queued",
                "progress": 0.0,
                "message": "Queued",
                "error": "",
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "source_path": "",
                "openshorts_job_id": "",
                "openshorts_logs": [],
                "clips": [],
                "target_clips": target_clips,
                "clip_min_seconds": clip_min_seconds,
                "clip_max_seconds": clip_max_seconds,
                "auto_upload": bool(auto_upload),
                "cancel_requested": False,
                "pause_requested": False,
                "upload": {},
            }
            self._jobs[candidate] = job
            self._flush()
            return dict(job)

    def claim_next(
        self,
        statuses: Iterable[str],
        *,
        to_status: str | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Atomically pick the oldest job in ``statuses`` and update it.

        Two worker threads and the CLI can read the registry at the same
        time; only one caller may take a job (otherwise both would write the
        same ``.part`` file or submit the same source twice).
        """

        wanted = {str(item) for item in statuses}
        with self._lock, self._file_lock():
            self._refresh()
            candidates = [
                job for job in self._jobs.values() if str(job.get("status")) in wanted
            ]
            if not candidates:
                return None
            candidates.sort(
                key=lambda item: (
                    str(item.get("created_at") or ""),
                    str(item.get("story") or item.get("id") or ""),
                )
            )
            job = candidates[0]
            if to_status is not None:
                job["status"] = to_status
            job.update(fields)
            job["updated_at"] = now_iso()
            self._flush()
            return dict(job)

    def update(self, story: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock, self._file_lock():
            self._refresh()
            job = self._jobs.get(story)
            if job is None:
                return None
            job.update(fields)
            job["updated_at"] = now_iso()
            self._flush()
            return dict(job)

    def append_log(self, story: str, line: str, *, limit: int = 300) -> None:
        line = str(line).rstrip()
        if not line:
            return
        with self._lock, self._file_lock():
            self._refresh()
            job = self._jobs.get(story)
            if job is None:
                return
            logs = list(job.get("openshorts_logs") or [])
            logs.append(line)
            job["openshorts_logs"] = logs[-limit:]
            job["updated_at"] = now_iso()
            self._flush()

    def cancel_requested(self, story: str) -> bool:
        with self._lock, self._file_lock():
            self._refresh()
            job = self._jobs.get(story)
            return bool(job and job.get("cancel_requested"))

    def pause_requested(self, story: str) -> bool:
        with self._lock, self._file_lock():
            self._refresh()
            job = self._jobs.get(story)
            return bool(job and job.get("pause_requested"))

    def delete(self, story: str) -> bool:
        with self._lock, self._file_lock():
            self._refresh()
            if story not in self._jobs:
                return False
            del self._jobs[story]
            self._flush()
            return True

    def _flush(self) -> None:
        write_json(self.path, self._jobs)


# --------------------------------------------------------------------------- #
# Media helpers
# --------------------------------------------------------------------------- #

def ffmpeg_exe() -> str:
    """ffmpeg bundled with imageio-ffmpeg, or the one on PATH."""

    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def probe_duration(path: str | Path) -> float:
    """Container duration in seconds via ffmpeg's banner (no ffprobe needed)."""

    target = Path(path)
    if not target.is_file():
        return 0.0
    command = [
        ffmpeg_exe(),
        "-hide_banner",
        "-i",
        str(target),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return 0.0
    match = DURATION_RE.search(result.stderr or "")
    if not match:
        return 0.0
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def remux_to_mp4(source: str | Path, target: str | Path) -> Path:
    """Copy streams into an mp4 container without re-encoding."""

    source = Path(source)
    target = Path(target)
    if source.suffix.lower() == ".mp4":
        return source
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.stem + ".remux.mp4")
    command = [
        ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(tmp),
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0 or not tmp.is_file():
        return source
    os.replace(tmp, target)
    return target


def link_or_copy(source: str | Path, target: str | Path) -> Path:
    """Hardlink on the same drive, otherwise copy.  Never overwrite."""

    source = Path(source)
    target = Path(target)
    if target.is_file() and target.stat().st_size == source.stat().st_size:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    try:
        os.link(source, target)
        return target
    except OSError:
        pass
    partial = target.with_name(target.name + ".partial")
    shutil.copy2(source, partial)
    os.replace(partial, target)
    return target


def short_output_path(paths: cfg.Paths, story: str, part: int) -> Path:
    """Where flow expects one numbered Short of a story.

    The name is zero-padded (``_short_01.mp4``) because flow's uploader builds
    the same path with ``f"{part:02d}"``; anything else is silently skipped.
    """

    return (
        paths.library
        / story
        / SHORTS_DIR_NAME
        / f"{story}_short_{int(part):02d}.mp4"
    )


def metadata_path(paths: cfg.Paths, story: str) -> Path:
    return paths.library / story / SHORTS_DIR_NAME / METADATA_NAME


def existing_clip_paths(paths: cfg.Paths, story: str) -> dict[int, Path]:
    folder = paths.library / story / SHORTS_DIR_NAME
    pattern = re.compile(
        rf"^{re.escape(story)}_short_(\d+)\.mp4$", re.IGNORECASE
    )
    found: dict[int, Path] = {}
    try:
        entries = list(folder.glob(f"{story}_short_*.mp4"))
    except OSError:
        return found
    for path in entries:
        match = pattern.match(path.name)
        if not match or not path.is_file() or path.stat().st_size <= 0:
            continue
        found[int(match.group(1))] = path
    return dict(sorted(found.items()))


def clear_clips(paths: cfg.Paths, story: str) -> None:
    for path in existing_clip_paths(paths, story).values():
        try:
            path.unlink()
        except OSError:
            pass
    try:
        metadata_path(paths, story).unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Library publication
# --------------------------------------------------------------------------- #

def publish_source(
    paths: cfg.Paths,
    story: str,
    source: str | Path,
    *,
    title: str,
    description: str,
    source_info: dict[str, Any] | None = None,
) -> Path:
    """Expose the archive to flow's uploaders as ``video/final_video.mp4``."""

    final = paths.library / story / "video" / "final_video.mp4"
    link_or_copy(source, final)
    folder = paths.library / story
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "title.txt").write_text(title or story, encoding="utf-8")
    (folder / "description.txt").write_text(description or "", encoding="utf-8")
    if source_info is not None:
        write_json(folder / "source.json", source_info)
    return final


def write_clip_metadata(
    paths: cfg.Paths,
    story: str,
    *,
    video: str | Path,
    title: str,
    clips: Iterable[dict[str, Any]],
) -> Path:
    """Write flow-compatible metadata after every clip is on disk."""

    video = Path(video)
    payload = {
        "backend": "openshorts",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(video),
        "source_mtime": video.stat().st_mtime if video.is_file() else 0,
        "video_title": title,
        "clips": list(clips),
    }
    return write_json(metadata_path(paths, story), payload)


def load_clip_metadata(paths: cfg.Paths, story: str) -> dict[str, Any] | None:
    data = read_json(metadata_path(paths, story))
    return data if isinstance(data, dict) else None


def update_full_manifest(
    paths: cfg.Paths,
    story: str,
    *,
    url: str,
    title: str,
    platform: str,
) -> None:
    """Give flow's shorthand description a real source link to point at."""

    for name in ("youtube_uploads.json", "tiktok_uploads.json"):
        path = paths.state / name
        manifest = read_json(path, {})
        if not isinstance(manifest, dict):
            manifest = {}
        record = manifest.get(story) if isinstance(manifest.get(story), dict) else {}
        record.update(
            {
                "story": story,
                "video_url": url,
                "title": title,
                "platform": platform,
                "status": record.get("status") or "published",
                "source": "clipper",
            }
        )
        record.setdefault("uploaded_at", now_iso())
        manifest[story] = record
        write_json(path, manifest)


# --------------------------------------------------------------------------- #
# Web/media safety
# --------------------------------------------------------------------------- #

def resolve_media(paths: cfg.Paths, relative: str) -> Path | None:
    """Resolve a URL path under the data folder; reject traversal."""

    root = paths.data.resolve()
    try:
        target = (root / relative.replace("/", os.sep)).resolve()
    except (OSError, ValueError):
        return None
    if target == root or target.is_relative_to(root):
        if target.is_file():
            return target
    return None


def clip_dicts_for_job(paths: cfg.Paths, story: str) -> list[dict[str, Any]]:
    metadata = load_clip_metadata(paths, story) or {}
    clips = metadata.get("clips")
    return [clip for clip in clips if isinstance(clip, dict)] if isinstance(clips, list) else []
