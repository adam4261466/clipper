"""List and re-date the Shorts Clipper scheduled or published.

Clipper writes one manifest per platform under ``<data_dir>/state`` (on the D
drive by default); flow keeps its own older copies under ``<flow_dir>/output``.
A selected brand account reads only its own data folder, so its Published /
scheduled Shorts and library never mix with flow or another brand.  The legacy
view still flattens both manifest sources, preferring Clipper's rows.  This
module reuses flow's ``schedule_existing_video`` automation to move a still-
editable YouTube Short to a new slot without re-uploading it.

YouTube only allows re-dating videos that are scheduled or still private; a
public video cannot be moved.  TikTok has no equivalent automation in flow, so
TikTok rows are listed but never modified here.
"""

from __future__ import annotations

import re
import shutil
import sys
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Callable

import config as cfg
import store
import upload

SHORTS_MANIFESTS = {
    "youtube": "youtube_shorts_uploads.json",
    "tiktok": "tiktok_shorts_uploads.json",
}
PLATFORM_LABELS = {"youtube": "YouTube", "tiktok": "TikTok"}
LogFn = Callable[[str], None]

# One-shot migration for old stories whose TikTok-only rows were scheduled by
# mistake.  While armed, the next cleanup treats TikTok rows as if they had a
# matching YouTube row; it is consumed by that cleanup so future stories go
# back to the strict both-platform rule.
FREE_SPACE_EXCEPTION_FILE = "free_space_exception.json"
FREE_SPACE_EXCEPTION_KEY = "assume_tiktok_scheduled_on_youtube"

# Mirrors flow's reschedule_youtube_inplace row parser.  Re-dating uses flow's
# Studio automation, but drives the account that actually owns the Shorts
# (Clipper's own upload profile by default).
DATE_RE = re.compile(
    r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    r"\d{1,2}, \d{4}$"
)
VIDEO_HREF_RE = re.compile(r"/video/([^/]+)/edit")
CONTENT_URL = "https://studio.youtube.com/channel/{channel}/videos/upload"
SHORTS_URL = "https://studio.youtube.com/channel/{channel}/shorts"


def normalize_platform(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("youtube"):
        return "youtube"
    if text.startswith("tiktok"):
        return "tiktok"
    return ""


def _state_dirs(settings: dict[str, Any]) -> list[Path]:
    """State dirs for this view.

    An explicit account/brand is isolated to its own data folder: no legacy
    folder and no other brand's manifests can leak into its tables.  Only the
    legacy view keeps the original base folder.
    """

    account_id = str(settings.get("account_id") or "").strip()
    if account_id:
        try:
            import accounts

            account_settings = dict(settings)
            accounts.apply_to_settings(account_settings, account_id)
            return [cfg.paths_for(account_settings).state]
        except Exception:  # pragma: no cover - registry is optional
            pass
    return [cfg.paths_for(settings).state]


def manifest_path(settings: dict[str, Any], platform: str, source: str = "") -> Path:
    """Path of a Shorts manifest for the selected account/legacy view.

    A brand account always reads and writes its own ``<data_dir>/state`` path.
    Flow's ``output/`` copy is only a fallback for the legacy view or for a row
    explicitly recorded as coming from flow.
    """

    key = normalize_platform(platform)
    if key not in SHORTS_MANIFESTS:
        raise ValueError(f"Unknown Shorts platform {platform!r}.")
    name = SHORTS_MANIFESTS[key]
    flow = cfg.flow_dir(settings) / "output" / name
    if source == "flow":
        return flow
    dirs = _state_dirs(settings)
    for state_dir in dirs:
        candidate = state_dir / name
        if source == "clipper" or candidate.is_file():
            return candidate
    if str(settings.get("account_id") or "").strip():
        return dirs[0] / name
    return flow


def manifest_paths(settings: dict[str, Any], platform: str) -> list[tuple[str, Path]]:
    """Manifests for one platform in the selected account's own data folder.

    A Clipper manifest is authoritative even when empty.  Flow's ``output/`` copy
    is only a fallback for Default (legacy); a brand account never inherits rows
    from flow or from another account.
    """

    key = normalize_platform(platform)
    if key not in SHORTS_MANIFESTS:
        raise ValueError(f"Unknown Shorts platform {platform!r}.")
    name = SHORTS_MANIFESTS[key]
    found: list[tuple[str, Path]] = []
    for state_dir in _state_dirs(settings):
        candidate = state_dir / name
        if candidate.is_file() and candidate not in [path for _, path in found]:
            found.append(("clipper", candidate))
    if found:
        return found
    if str(settings.get("account_id") or "").strip():
        return []
    flow = cfg.flow_dir(settings) / "output" / name
    return [("flow", flow)] if flow.is_file() else []


def load_rows(
    settings: dict[str, Any], platforms: Any = None
) -> list[dict[str, Any]]:
    """Flatten the Shorts manifests into one row per published part."""

    if platforms is None:
        selected = set(SHORTS_MANIFESTS)
    else:
        raw = platforms.split(",") if isinstance(platforms, str) else platforms
        values = [str(part).strip() for part in raw]
        if any(value.casefold() == "all" for value in values):
            selected = set(SHORTS_MANIFESTS)
        else:
            selected = {
                item
                for item in (normalize_platform(part) for part in values)
                if item
            }
    if not selected:
        return []

    paths = cfg.paths_for(settings)
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for platform in SHORTS_MANIFESTS:
        if platform not in selected:
            continue
        for source, path in manifest_paths(settings, platform):
            manifest = store.read_json(path, {})
            if not isinstance(manifest, dict):
                continue
            for story, record in manifest.items():
                if not isinstance(record, dict):
                    continue
                parts = record.get("parts")
                if not isinstance(parts, list):
                    continue
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    try:
                        number = int(part.get("part") or 0)
                    except (TypeError, ValueError):
                        number = 0
                    key = (platform, str(story), number)
                    if key in seen:
                        continue
                    seen.add(key)
                    clip = store.short_output_path(paths, str(story), number)
                    has_clip = clip.is_file()
                    try:
                        media = "/media/" + clip.resolve().relative_to(
                            paths.data.resolve()
                        ).as_posix()
                    except (OSError, ValueError):
                        media = ""
                    rows.append(
                        {
                            "platform": platform,
                            "platform_label": PLATFORM_LABELS[platform],
                            "story": str(story),
                            "part": number,
                            "source": source,
                            "title": str(
                                part.get("title") or record.get("title") or ""
                            ).strip(),
                            "status": str(
                                part.get("status") or record.get("status") or ""
                            ).strip(),
                            "scheduled_at": str(
                                part.get("scheduled_at")
                                or part.get("scheduled_date")
                                or ""
                            ).strip(),
                            "video_id": str(
                                part.get("video_id") or record.get("video_id") or ""
                            ).strip(),
                            "video_url": str(
                                part.get("video_url") or record.get("video_url") or ""
                            ).strip(),
                            "clip_path": str(clip) if has_clip else "",
                            "media": media if has_clip else "",
                        }
                    )
    rows.sort(
        key=lambda row: (
            str(row.get("scheduled_at") or ""),
            str(row.get("story") or ""),
            int(row.get("part") or 0),
        )
    )
    return rows


def filter_rows(
    rows: list[dict[str, Any]],
    *,
    platform: Any = None,
    status: Any = None,
    query: Any = None,
) -> list[dict[str, Any]]:
    selected = normalize_platform(platform) if platform else ""
    statuses = {
        item.strip().casefold()
        for item in str(status or "").split(",")
        if item.strip()
    }
    needle = str(query or "").strip().casefold()
    result: list[dict[str, Any]] = []
    for row in rows:
        if selected and normalize_platform(row["platform"]) != selected:
            continue
        if statuses and str(row.get("status") or "").casefold() not in statuses:
            continue
        if needle and not any(
            needle in str(row.get(key) or "").casefold()
            for key in ("title", "story", "video_id", "video_url")
        ):
            continue
        result.append(row)
    return result


def library_rows(settings: dict[str, Any]) -> list[dict[str, Any]]:
    """List every finished Short saved under ``<data_dir>/library``.

    Scheduling status is joined from the manifests when the clip was uploaded,
    but clips that were never scheduled are still listed (status ``local``).
    """

    paths = cfg.paths_for(settings)
    scheduled: dict[tuple[str, int], dict[str, Any]] = {}
    for row in load_rows(settings, "all"):
        scheduled[(str(row["story"]), int(row["part"]))] = row

    rows: list[dict[str, Any]] = []
    if not paths.library.is_dir():
        return rows
    for folder in sorted(paths.library.iterdir()):
        if not folder.is_dir():
            continue
        story = folder.name
        metadata = store.load_clip_metadata(paths, story) or {}
        clips = metadata.get("clips")
        by_part: dict[int, dict[str, Any]] = {}
        if isinstance(clips, list):
            for clip in clips:
                if not isinstance(clip, dict):
                    continue
                try:
                    number = int(clip.get("part") or 0)
                except (TypeError, ValueError):
                    continue
                by_part[number] = clip
        for number, path in store.existing_clip_paths(paths, story).items():
            clip = by_part.get(number, {})
            record = scheduled.get((story, number), {})
            try:
                media = "/media/" + path.resolve().relative_to(paths.data.resolve()).as_posix()
            except (OSError, ValueError):
                media = ""
            rows.append(
                {
                    "story": story,
                    "part": number,
                    "title": str(
                        clip.get("title")
                        or record.get("title")
                        or metadata.get("video_title")
                        or ""
                    ).strip(),
                    "hook": str(clip.get("hook") or "").strip(),
                    "score": clip.get("score"),
                    "path": str(path),
                    "media": media,
                    "review": str(clip.get("review") or "").strip().lower(),
                    "reviewed_at": str(clip.get("reviewed_at") or "").strip(),
                    "status": str(record.get("status") or "local").strip(),
                    "scheduled_at": str(record.get("scheduled_at") or "").strip(),
                    "platform": str(record.get("platform") or "").strip(),
                    "video_url": str(record.get("video_url") or "").strip(),
                }
            )
    rows.sort(key=lambda row: (str(row["story"]), int(row["part"])))
    return rows


def review_clip(
    settings: dict[str, Any], story: str, part: Any, action: str
) -> dict[str, Any]:
    """Keep, unreview, or delete one generated Short from the library.

    ``keep``/``unreview`` only update the clip's metadata so the dashboard can
    show review progress.  ``delete`` also removes the numbered media file,
    which makes the story unfinished and keeps it out of future upload plans.
    """

    key = str(story or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Invalid story id.")
    try:
        number = int(part)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid part number.") from exc
    if number < 1:
        raise ValueError("Invalid part number.")
    decision = str(action or "").strip().lower()
    if decision not in {"keep", "unreview", "delete"}:
        raise ValueError("Use keep, unreview, or delete.")

    paths = cfg.paths_for(settings)
    clip = store.short_output_path(paths, key, number)
    try:
        inside = clip.resolve().is_relative_to(paths.library.resolve())
    except OSError:
        inside = False
    if not inside:
        raise ValueError("Clip is outside the library.")

    meta_path = store.metadata_path(paths, key)
    metadata = store.load_clip_metadata(paths, key) or {}
    clips = metadata.get("clips")
    if not isinstance(clips, list):
        # A clip file can be on disk while OpenShorts is still rewriting the
        # manifest, and an old library may have lost metadata entirely.  Keep
        # reviewing the real file instead of failing with "not found".
        clips = []
        metadata["clips"] = clips
    record = next(
        (
            item
            for item in clips
            if isinstance(item, dict) and int(item.get("part") or 0) == number
        ),
        None,
    )
    if record is None:
        record = {"part": number, "title": ""}
        clips.append(record)
        clips.sort(key=lambda item: int(item.get("part") or 0) if isinstance(item, dict) else 0)

    deleted = False
    if decision == "delete":
        if clip.is_file():
            clip.unlink()
            deleted = True
        view_clip = paths.state / "upload_view" / key / "shorts" / clip.name
        if view_clip.is_file():
            view_clip.unlink()
        record["review"] = "deleted"
        record["reviewed_at"] = store.now_iso()
    elif decision == "keep":
        record["review"] = "kept"
        record["reviewed_at"] = store.now_iso()
    else:
        record.pop("review", None)
        record.pop("reviewed_at", None)

    store.write_json(meta_path, metadata)
    return {
        "story": key,
        "part": number,
        "review": str(record.get("review") or ""),
        "deleted": deleted,
    }


MANUAL_STATUSES = {"published", "uploaded", "scheduled", "failed"}
DONE_STATUSES = {"scheduled", "uploaded", "published"}


def aggregate_status(parts: list[dict[str, Any]]) -> str:
    """Story-level status derived from its parts (same rule as flow)."""

    states = [str(part.get("status") or "").strip().lower() for part in parts]
    if not states:
        return "failed"
    if all(state == "published" for state in states):
        return "published"
    if all(state in DONE_STATUSES for state in states):
        return "scheduled"
    if "failed" in states:
        return "failed"
    return "partial"


# A job in one of these states is still being processed by OpenShorts; removing
# its output/uploads would break the worker that is writing them.
ACTIVE_OPENSHORTS_STATUSES = {
    "queued", "pending", "downloading", "submitting", "clipping",
    "fetching_clips", "publishing", "paused", "retrying",
}
SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _path_size(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(
                item.stat().st_size
                for item in path.rglob("*")
                if item.is_file() and not item.is_symlink()
            )
    except OSError:
        return 0
    return 0


def _unlink_within(path: Path, root: Path) -> int:
    """Delete one Clipper/OpenShorts artifact; return the bytes freed."""

    try:
        resolved = path.resolve()
        inside = resolved == root or resolved.is_relative_to(root)
    except OSError:
        inside = False
    if not inside:
        return 0
    size = _path_size(path)
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists() or path.is_symlink():
            path.unlink()
        else:
            return 0
    except OSError:
        return 0
    return size


def _locate_manifest_part(
    settings: dict[str, Any],
    platform: str,
    story: str,
    number: int,
    source: str = "",
) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    """Find the manifest that actually owns one published part."""

    candidates = manifest_paths(settings, platform)
    if source:
        candidates = [(from_source, path) for from_source, path in candidates if from_source == source]
    for _, path in candidates:
        manifest = store.read_json(path, {})
        if not isinstance(manifest, dict):
            continue
        record = manifest.get(story)
        if not isinstance(record, dict):
            continue
        parts = record.get("parts")
        if not isinstance(parts, list):
            continue
        part = next(
            (
                item
                for item in parts
                if isinstance(item, dict) and int(item.get("part") or 0) == number
            ),
            None,
        )
        if part is not None:
            return path, manifest, record, part
    return None


def _openshorts_jobs(settings: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Map story -> OpenShorts job id/status from Clipper's job ledger."""

    path = cfg.paths_for(settings).state / "jobs.json"
    document = store.read_json(path, {})
    entries: list[dict[str, Any]] = []
    if isinstance(document, list):
        entries = [item for item in document if isinstance(item, dict)]
    elif isinstance(document, dict):
        for key, value in document.items():
            if isinstance(value, dict):
                entries.append(value)
            elif str(key).startswith("story_") and isinstance(value, str):
                entries.append({"story": key, "openshorts_job_id": value})
    jobs: dict[str, dict[str, str]] = {}
    for entry in entries:
        story = str(
            entry.get("story") or entry.get("id") or entry.get("story_id") or ""
        ).strip()
        job_id = str(
            entry.get("openshorts_job_id") or entry.get("job_id") or ""
        ).strip()
        if story and job_id:
            jobs[story] = {
                "job_id": job_id,
                "status": str(entry.get("status") or "").strip().lower(),
            }
    return jobs


def _cleanup_openshorts(
    settings: dict[str, Any],
    stories: set[str],
    log: LogFn | None = None,
    *,
    remaining: set[str] | None = None,
) -> tuple[list[str], int]:
    """Remove finished OpenShorts job folders/uploads once no rows remain.

    ``remaining`` lets a space-only cleanup say which stories still need their
    local Shorts; normal deletion derives that from the manifests itself.
    """

    notes: list[str] = []
    if not stories:
        return notes, 0
    root = cfg.openshorts_dir(settings).resolve()
    if remaining is None:
        remaining = {
            str(row.get("story") or "") for row in load_rows(settings, "all")
        }
    jobs = _openshorts_jobs(settings)
    freed = 0
    cleaned_ids: set[str] = set()

    for story in sorted(stories):
        if story in remaining:
            notes.append(
                f"OpenShorts data for {story} kept: other Shorts from this story "
                "are still scheduled."
            )
            continue
        job = jobs.get(story)
        if not job:
            notes.append(f"No OpenShorts job id recorded for {story}.")
            continue
        job_id = job["job_id"]
        if job["status"] in ACTIVE_OPENSHORTS_STATUSES:
            notes.append(
                f"OpenShorts data for {story} kept: job {job_id} is "
                f"{job['status'] or 'active'}."
            )
            continue
        if not SAFE_JOB_ID_RE.fullmatch(job_id) or job_id in cleaned_ids:
            continue
        targets: list[Path] = [root / "output" / job_id]
        for folder in ("output", "uploads"):
            try:
                targets.extend(sorted((root / folder).glob(f"{job_id}_*")))
            except OSError:
                pass
        story_freed = 0
        for target in targets:
            story_freed += _unlink_within(target, root)
        if story_freed:
            cleaned_ids.add(job_id)
            freed += story_freed
            notes.append(
                f"Removed OpenShorts data for {story} (job {job_id}): "
                f"{_format_bytes(story_freed)}."
            )
        else:
            notes.append(
                f"No OpenShorts files left for {story} (job {job_id})."
            )
    for note in notes:
        _note(log, note)
    return notes, freed


def delete_published(
    settings: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    remove_local: bool = True,
    remove_openshorts: bool = True,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Forget published Shorts and free their local/OpenShorts disk space.

    This only touches Clipper's manifests, the numbered Short files in its
    library and the matching OpenShorts job artifacts.  Videos that are already
    live on YouTube/TikTok are **not** changed or deleted there; use the
    platform's own Studio deletion tools for that.
    """

    if not isinstance(items, list) or not items:
        raise ValueError("No Shorts selected.")

    targets: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid Short selection.")
        platform = normalize_platform(item.get("platform"))
        if platform not in SHORTS_MANIFESTS:
            raise ValueError("Pick a YouTube or TikTok Short.")
        story = str(item.get("story") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", story):
            raise ValueError("Invalid story id.")
        try:
            number = int(item.get("part") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid part number.") from exc
        if number < 1:
            raise ValueError("Invalid part number.")
        key = (platform, story, number)
        if key in seen:
            continue
        seen.add(key)
        targets.append(
            {
                "platform": platform,
                "story": story,
                "part": number,
                "source": str(item.get("source") or "").strip(),
            }
        )

    by_path: dict[Path, dict[str, Any]] = {}
    missing: list[dict[str, Any]] = []
    for target in targets:
        located = _locate_manifest_part(
            settings,
            target["platform"],
            target["story"],
            target["part"],
            target["source"],
        )
        if located is None:
            missing.append(target)
            continue
        path, manifest, record, part = located
        group = by_path.setdefault(path, {"manifest": manifest, "entries": []})
        group["entries"].append({"record": record, "target": target})
        record["parts"] = [
            item for item in record["parts"] if item is not part
        ]

    paths = cfg.paths_for(settings)
    changed: list[dict[str, Any]] = []
    removed_bytes = 0
    clips_removed = 0
    notes: list[str] = []
    stories: set[str] = set()
    for path, group in by_path.items():
        manifest = group["manifest"]
        for entry in group["entries"]:
            target = entry["target"]
            story, number = target["story"], target["part"]
            stories.add(story)
            if remove_local:
                candidates = [
                    store.short_output_path(paths, story, number),
                    paths.state / "upload_view" / story / "shorts"
                    / f"{story}_short_{number:02d}.mp4",
                ]
                counted_inodes: set[tuple[int, int]] = set()
                for candidate in candidates:
                    try:
                        stat = candidate.stat()
                        identity = (stat.st_dev, stat.st_ino)
                    except OSError:
                        identity = ()
                    if identity and identity in counted_inodes:
                        continue
                    if identity:
                        counted_inodes.add(identity)
                    removed_bytes += _path_size(candidate)
                try:
                    result = review_clip(settings, story, number, "delete")
                    if result.get("deleted"):
                        clips_removed += 1
                except Exception as exc:  # noqa: BLE001 - keep other rows deletable
                    notes.append(f"Library metadata for {story} part {number}: {exc}")
                for candidate in candidates:
                    # Hardlinked upload_view copies can survive review_clip.
                    _unlink_within(candidate, paths.data)
            changed.append(
                {
                    "story": story,
                    "part": number,
                    "platform": target["platform"],
                    "manifest": str(path),
                }
            )
        # Empty stories leave the manifest entirely so the scheduler cannot
        # keep planning parts that no longer exist on this PC.
        for entry in group["entries"]:
            story = entry["target"]["story"]
            record = manifest.get(story)
            if not isinstance(record, dict):
                continue
            parts = record.get("parts")
            if not parts:
                manifest.pop(story, None)
            else:
                record["status"] = aggregate_status(parts)
                record["updated_at"] = store.now_iso()
        _backup_manifest(path)
        store.write_json(path, manifest)

    if remove_openshorts:
        open_notes, open_bytes = _cleanup_openshorts(settings, stories, log=log)
        notes.extend(open_notes)
        removed_bytes += open_bytes

    for item in missing:
        notes.append(
            f"Not in any Shorts manifest: {item['story']} part {item['part']} "
            f"({item['platform']})."
        )
    for note in notes:
        _note(log, note)
    return {
        "deleted": len(changed),
        "not_found": len(missing),
        "clips_removed": clips_removed,
        "bytes_freed": removed_bytes,
        "bytes_freed_label": _format_bytes(removed_bytes),
        "manifests": sorted(str(path) for path in by_path),
        "stories": sorted(stories),
        "notes": notes,
        "changed": changed,
    }


def _free_space_exception_path(settings: dict[str, Any]) -> Path:
    return cfg.paths_for(settings).state / FREE_SPACE_EXCEPTION_FILE


def pending_free_space_exception(settings: dict[str, Any]) -> bool:
    """True while the one-shot TikTok-as-YouTube exception is armed."""

    document = store.read_json(_free_space_exception_path(settings), {})
    return isinstance(document, dict) and bool(document.get(FREE_SPACE_EXCEPTION_KEY))


def arm_free_space_exception(settings: dict[str, Any]) -> None:
    """Arm the one-shot exception without touching any media."""

    path = _free_space_exception_path(settings)
    document = store.read_json(path, {})
    if not isinstance(document, dict):
        document = {}
    document[FREE_SPACE_EXCEPTION_KEY] = True
    document.pop("consumed_at", None)
    store.write_json(path, document)


def consume_free_space_exception(settings: dict[str, Any]) -> bool:
    """Disarm the one-shot exception; return True if it was armed."""

    if not pending_free_space_exception(settings):
        return False
    path = _free_space_exception_path(settings)
    document = store.read_json(path, {})
    if not isinstance(document, dict):
        document = {}
    document[FREE_SPACE_EXCEPTION_KEY] = False
    document["consumed_at"] = store.now_iso()
    store.write_json(path, document)
    return True


def _online_parts(
    settings: dict[str, Any], platform: str
) -> dict[tuple[str, int], dict[str, Any]]:
    """Shorts with a real online video id on one platform."""

    result: dict[tuple[str, int], dict[str, Any]] = {}
    for row in load_rows(settings, platform):
        if not row.get("video_id"):
            continue
        if str(row.get("status") or "").casefold() not in DONE_STATUSES:
            continue
        story = str(row.get("story") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", story):
            continue
        try:
            number = int(row.get("part") or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            result[(story, number)] = row
    return result


def _finished_both_stories(
    settings: dict[str, Any],
    youtube: dict[tuple[str, int], dict[str, Any]],
    tiktok: dict[tuple[str, int], dict[str, Any]],
) -> dict[str, set[int]]:
    """Stories whose scheduled Shorts are all queued on both platforms.

    A story qualifies only when every part scheduled on either platform is also
    scheduled on the other, it has no local Short files left over, and its
    OpenShorts job is not still active.  This keeps unfinished or
    single-platform stories out of the heavy media cleanup.
    """

    paths = cfg.paths_for(settings)
    jobs = _openshorts_jobs(settings)
    result: dict[str, set[int]] = {}
    for story in sorted({item[0] for item in youtube} & {item[0] for item in tiktok}):
        yt_parts = {number for owner, number in youtube if owner == story}
        tt_parts = {number for owner, number in tiktok if owner == story}
        if not yt_parts or yt_parts != tt_parts:
            continue
        job = jobs.get(story)
        if job and job["status"] in ACTIVE_OPENSHORTS_STATUSES:
            continue
        if set(store.existing_clip_paths(paths, story)) - yt_parts:
            continue
        result[story] = yt_parts
    return result


def _finished_story_media_targets(
    settings: dict[str, Any], stories: set[str]
) -> dict[str, list[tuple[Path, Path]]]:
    """Heavy local media that can be dropped for finished stories."""

    paths = cfg.paths_for(settings)
    jobs_root = paths.jobs.resolve()
    library_root = paths.library.resolve()
    targets: dict[str, list[tuple[Path, Path]]] = {}
    for story in sorted(stories):
        items = [
            (paths.jobs / story / "source.mp4", jobs_root),
            (paths.jobs / story / "chunks", jobs_root),
            (paths.library / story / "video" / "final_video.mp4", library_root),
        ]
        shorts = paths.library / story / "shorts"
        try:
            items.extend((path, library_root) for path in sorted(shorts.glob("*.mp4")))
        except OSError:
            pass
        targets[story] = items
    return targets


def _unlink_media(targets: list[tuple[Path, Path]]) -> tuple[int, int]:
    """Delete media artifacts, counting hardlinked bytes only once."""

    seen: set[tuple[int, int]] = set()
    freed = 0
    removed = 0
    for path, root in targets:
        try:
            stat = path.stat()
            identity: tuple[int, int] | None = (stat.st_dev, stat.st_ino)
        except OSError:
            continue
        existed = path.is_symlink() or path.exists()
        size = _path_size(path)
        fresh = identity is not None and identity not in seen
        if identity is not None:
            seen.add(identity)
        _unlink_within(path, root)
        if existed:
            removed += 1
            if fresh:
                freed += size
    return freed, removed


def _cleanup_finished_story_media(
    settings: dict[str, Any],
    stories: set[str],
    log: LogFn | None = None,
) -> tuple[list[str], int, list[str]]:
    """Drop source/final/chunk media for stories already scheduled both ways."""

    notes: list[str] = []
    cleaned: list[str] = []
    freed = 0
    for story, targets in _finished_story_media_targets(settings, stories).items():
        story_freed, removed = _unlink_media(targets)
        if removed:
            cleaned.append(story)
            freed += story_freed
            notes.append(
                f"Freed {_format_bytes(story_freed)} of source, final and chunk "
                f"media for finished story {story}."
            )
        else:
            notes.append(f"No source/final/chunk media left for finished story {story}.")
    for note in notes:
        _note(log, note)
    return notes, freed, cleaned


def free_scheduled_space(
    settings: dict[str, Any],
    log: LogFn | None = None,
    *,
    require_both: bool = True,
    assume_tiktok_on_youtube: bool = False,
) -> dict[str, Any]:
    """Free local media for Shorts that are already scheduled online.

    By default only clips scheduled on both YouTube and TikTok are cleared.
    ``require_both=False`` also clears TikTok-only/YouTube-only clips, which
    are equally redundant once their online post exists.  The one-shot
    ``assume_tiktok_on_youtube`` exception treats every TikTok row as if a
    matching YouTube row existed; the caller consumes the armed flag only after
    a successful run.

    The manifest rows are deliberately kept: they still prove what was queued
    online and stop the scheduler from planning the same Short again.  Numbered
    MP4 files, finished OpenShorts data and, for stories whose scheduled Shorts
    are all on both platforms, the heavy source/final/chunk media are removed.
    Nothing is sent to either platform.
    """

    youtube = _online_parts(settings, "youtube")
    tiktok = _online_parts(settings, "tiktok")
    if assume_tiktok_on_youtube:
        for key, row in tiktok.items():
            youtube.setdefault(key, row)
    selected = sorted(
        (set(youtube) & set(tiktok))
        if require_both
        else (set(youtube) | set(tiktok))
    )
    paths = cfg.paths_for(settings)
    removed_bytes = 0
    clips_removed = 0
    notes: list[str] = []
    changed: list[dict[str, Any]] = []

    for story, number in selected:
        candidates = [
            store.short_output_path(paths, story, number),
            paths.state / "upload_view" / story / "shorts"
            / f"{story}_short_{number:02d}.mp4",
        ]
        counted_inodes: set[tuple[int, int]] = set()
        had_file = False
        for candidate in candidates:
            try:
                stat = candidate.stat()
                identity = (stat.st_dev, stat.st_ino)
            except OSError:
                identity = ()
            if identity and identity in counted_inodes:
                continue
            if identity:
                counted_inodes.add(identity)
            if _path_size(candidate):
                had_file = True
            removed_bytes += _unlink_within(candidate, paths.data)
        if had_file:
            clips_removed += 1
        try:
            review_clip(settings, story, number, "delete")
        except Exception as exc:  # noqa: BLE001 - keep other clips cleanup-able
            notes.append(f"Library metadata for {story} part {number}: {exc}")
        changed.append({"story": story, "part": number})

    # Heavy media is only safe once every part scheduled on either platform is
    # scheduled on both and no unscheduled Short file is left in the library.
    finished_stories = _finished_both_stories(settings, youtube, tiktok)
    heavy_notes, heavy_bytes, heavy_stories = _cleanup_finished_story_media(
        settings, set(finished_stories), log=log
    )
    removed_bytes += heavy_bytes

    # A story's OpenShorts job is safe to remove only when every part in the
    # manifests is part of this cleanup (the other parts are still local).
    parts_by_story: dict[str, set[int]] = {}
    for row in load_rows(settings, "all"):
        story = str(row.get("story") or "")
        try:
            number = int(row.get("part") or 0)
        except (TypeError, ValueError):
            continue
        if story and number > 0:
            parts_by_story.setdefault(story, set()).add(number)
    selected_by_story: dict[str, set[int]] = {}
    for story, number in selected:
        selected_by_story.setdefault(story, set()).add(number)
    stories = set(selected_by_story)
    remaining = {
        story
        for story in stories
        if parts_by_story.get(story, set()) - selected_by_story[story]
    }
    open_notes, open_bytes = _cleanup_openshorts(
        settings, stories, log=log, remaining=remaining
    )
    removed_bytes += open_bytes

    for note in notes:  # OpenShorts/heavy notes are already logged by helpers.
        _note(log, note)
    notes.extend(heavy_notes)
    notes.extend(open_notes)
    return {
        "deleted": len(changed),
        "clips_removed": clips_removed,
        "bytes_freed": removed_bytes,
        "bytes_freed_label": _format_bytes(removed_bytes),
        "stories": sorted(stories),
        "finished_stories": heavy_stories,
        "eligible_stories": sorted(finished_stories),
        "assumed_tiktok_on_youtube": bool(assume_tiktok_on_youtube),
        "notes": notes,
        "changed": changed,
        "manifests_kept": True,
    }


def set_manual_status(
    settings: dict[str, Any],
    items: list[dict[str, Any]],
    status: Any,
    *,
    video_id: str = "",
    video_url: str = "",
) -> list[dict[str, Any]]:
    """Correct stale Shorts statuses in Clipper's own manifests.

    The uploader writes ``scheduled`` when it queues a Short and never revisits
    the row, so a live video can stay marked ``scheduled`` (or ``failed``) in
    the dashboard forever.  This is an explicit, manual correction: it edits
    the manifest only, never contacts YouTube, and keeps a timestamped backup.
    """

    decision = str(status or "").strip().lower()
    if decision not in MANUAL_STATUSES:
        raise ValueError("Use published, uploaded, scheduled, or failed.")

    if not isinstance(items, list) or not items:
        raise ValueError("No Shorts selected.")

    grouped: dict[Path, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid Short selection.")
        story = str(item.get("story") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", story):
            raise ValueError("Invalid story id.")
        try:
            number = int(item.get("part") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid part number.") from exc
        if number < 1:
            raise ValueError("Invalid part number.")
        path = manifest_path(
            settings,
            str(item.get("platform") or "youtube"),
            str(item.get("source") or ""),
        )
        group = grouped.setdefault(path, {"targets": [], "stories": set()})
        group["targets"].append({"story": story, "part": number})
        group["stories"].add(story)

    changed: list[dict[str, Any]] = []
    for path, group in grouped.items():
        manifest = store.read_json(path, {})
        if not isinstance(manifest, dict):
            raise ValueError(f"No Shorts manifest at {path}.")
        for story in sorted(group["stories"]):
            record = manifest.get(story)
            if not isinstance(record, dict):
                raise ValueError(f"{story} is not in {path.name}.")
            parts = record.get("parts")
            if not isinstance(parts, list):
                raise ValueError(f"{story} has no parts in {path.name}.")
        for target in group["targets"]:
            record = manifest[target["story"]]
            parts = record["parts"]
            part = next(
                (
                    item
                    for item in parts
                    if isinstance(item, dict)
                    and int(item.get("part") or 0) == target["part"]
                ),
                None,
            )
            if part is None:
                raise ValueError(
                    f"Part {target['part']} is not in {target['story']}'s manifest."
                )
            part["status"] = decision
            part.pop("error", None)
            if decision == "failed":
                part["attempted_at"] = store.now_iso()
            else:
                if video_id:
                    part["video_id"] = video_id
                if video_url:
                    part["video_url"] = video_url
                if decision == "published":
                    part["published_at"] = store.now_iso()
                else:
                    part.setdefault("uploaded_at", store.now_iso())
            changed.append(
                {
                    "story": target["story"],
                    "part": target["part"],
                    "status": decision,
                }
            )
        for story in sorted(group["stories"]):
            record = manifest[story]
            parts = record["parts"]
            record["status"] = aggregate_status(parts)
            first = parts[0] if parts and isinstance(parts[0], dict) else {}
            record["video_id"] = first.get("video_id")
            record["video_url"] = first.get("video_url")
            record["updated_at"] = store.now_iso()
        _backup_manifest(path)
        store.write_json(path, manifest)
    return changed


def parse_when(value: Any) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise ValueError("A date/time is required (YYYY-MM-DD HH:MM).")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Bad date/time {text!r}; expected YYYY-MM-DD HH:MM.") from exc
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def start_datetime(start_date: Any, publish_time: Any) -> datetime:
    try:
        day = date.fromisoformat(str(start_date or "").strip())
    except ValueError as exc:
        raise ValueError("--start-date must be YYYY-MM-DD.") from exc
    try:
        hour, minute = (int(part) for part in str(publish_time or "10:00").split(":", 1))
        clock = dt_time(hour, minute)
    except (TypeError, ValueError) as exc:
        raise ValueError("--time must be HH:MM.") from exc
    return datetime.combine(day, clock)


def plan_slots(
    rows: list[dict[str, Any]], start: datetime, interval_days: int
) -> list[dict[str, Any]]:
    """Assign one future slot per row, in manifest order."""

    step = timedelta(days=max(1, int(interval_days or 1)))
    plan: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        plan.append({"row": row, "slot": start + step * index})
    return plan


def public_plan(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A JSON/print friendly version of a reschedule plan."""

    return [
        {
            "story": item["row"].get("story") or "",
            "part": item["row"].get("part") or 0,
            "platform": item["row"].get("platform") or "youtube",
            "title": item["row"].get("title") or "",
            "video_id": item.get("video_id") or item["row"].get("video_id") or "",
            "current": item["row"].get("scheduled_at") or "",
            "scheduled_at": item["slot"].strftime("%Y-%m-%d %H:%M"),
        }
        for item in plan
    ]


def _norm_title(value: Any) -> str:
    text = re.sub(r"#shorts\b", " ", str(value or "").casefold())
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def flow_cdp_url(settings: dict[str, Any], override: str = "") -> str:
    """CDP endpoint for the account that owns the listed Shorts.

    Clipper's Shorts are uploaded from its own YouTube Chrome profile, so that
    profile is the default.  ``cdp_url`` stays as the fallback for old
    flow-only setups, and the UI/CLI override still wins.
    """

    explicit = str(override or "").strip()
    if explicit:
        return explicit
    return (
        str(settings.get("youtube_cdp_url") or "").strip()
        or str(settings.get("cdp_url") or "").strip()
        or cfg.CDP_DEFAULT_URL
    )


def _open_studio(settings: dict[str, Any], cdp_url: str = "") -> tuple[Any, Any, Any]:
    flow = upload.prepare_flow(settings)
    if str(flow) not in sys.path:
        sys.path.insert(0, str(flow))
    import reschedule_youtube_inplace as inplace
    import youtube_uploader as yt

    # Re-date the Shorts in the account that uploaded them: Clipper's own
    # YouTube profile by default.  An explicit CDP override still wins.
    uploader = yt.YouTubeStudioUploader(cdp_url=flow_cdp_url(settings, cdp_url))
    uploader.connect()
    uploader.open_studio()
    return yt, inplace, uploader


def _row_state(lines: list[str], date_re: re.Pattern[str]) -> tuple[str, str, str]:
    for index, line in enumerate(lines):
        if date_re.match(line):
            visibility = lines[index - 1] if index > 0 else ""
            state = lines[index + 1] if index + 1 < len(lines) else ""
            return visibility, line, state
    return "", "", ""


def _studio_channel(page: Any) -> str:
    url = str(getattr(page, "url", "") or "")
    if "/channel/" in url:
        channel = url.split("/channel/", 1)[1].split("/")[0]
        if channel:
            return channel
    try:
        href = page.locator('a[href*="/channel/"]').first.get_attribute(
            "href", timeout=3000
        ) or ""
    except Exception:  # noqa: BLE001 - page helpers are best-effort here
        href = ""
    match = re.search(r"/channel/([^/?#]+)", str(href or ""))
    return match.group(1) if match else ""


def _click_shorts_tab(page: Any) -> bool:
    """Click Studio's Shorts content tab; return whether it was found."""

    try:
        tabs = page.locator("tp-yt-paper-tab")
        for index in range(tabs.count()):
            tab = tabs.nth(index)
            try:
                text = " ".join(str(tab.inner_text(timeout=3000)).split())
            except Exception:  # noqa: BLE001 - skip hidden/broken tabs
                continue
            if text.casefold() == "shorts":
                tab.click(timeout=5000)
                page.wait_for_timeout(5000)
                return True
    except Exception:  # noqa: BLE001 - fall back to the direct URL below
        pass
    return False


def _read_shorts_videos(inplace: Any, uploader: Any) -> list[dict[str, Any]]:
    """Read rows from Studio's Shorts tab with flow's row-parser shape."""

    page = uploader.page
    assert page is not None
    channel = _studio_channel(page)
    if channel:
        page.goto(
            CONTENT_URL.format(channel=channel),
            wait_until="domcontentloaded",
            timeout=90000,
        )
    else:
        page.goto(
            "https://studio.youtube.com/videos/upload",
            wait_until="domcontentloaded",
            timeout=90000,
        )
    page.wait_for_timeout(3000)
    channel = channel or _studio_channel(page)

    if not _click_shorts_tab(page) and channel:
        page.goto(
            SHORTS_URL.format(channel=channel),
            wait_until="domcontentloaded",
            timeout=90000,
        )
        page.wait_for_timeout(5000)
    page.wait_for_timeout(3000)

    date_re = getattr(inplace, "DATE_RE", DATE_RE)
    href_re = getattr(inplace, "VIDEO_HREF_RE", VIDEO_HREF_RE)
    row_state = getattr(inplace, "row_state", None)
    videos: list[dict[str, Any]] = []
    seen: set[str] = set()
    rows = page.locator("ytcp-video-row")
    for index in range(rows.count()):
        row = rows.nth(index)
        try:
            href = row.locator("a#video-title").get_attribute("href", timeout=3000) or ""
            text = row.inner_text(timeout=3000)
        except Exception:  # noqa: BLE001 - one bad row must not stop the scan
            continue
        match = href_re.search(str(href or ""))
        if not match:
            continue
        video_id = match.group(1)
        if video_id in seen:
            continue
        lines = [line.strip() for line in str(text).split("\n") if line.strip()]
        title = lines[1] if len(lines) > 1 else (lines[0] if lines else "")
        if row_state:
            visibility, date_text, state = row_state(lines)
        else:
            visibility, date_text, state = _row_state(lines, date_re)
        videos.append(
            {
                "video_id": video_id,
                "title": title,
                "visibility": visibility,
                "date_text": date_text,
                "state": state,
            }
        )
        seen.add(video_id)
    return videos


def _read_videos(inplace: Any, uploader: Any) -> list[dict[str, Any]]:
    """Use flow's Shorts tab when a live page is attached."""

    if getattr(uploader, "page", None) is None:
        return inplace.read_videos(uploader)
    return _read_shorts_videos(inplace, uploader)


def _match_video(
    videos: list[dict[str, Any]], row: dict[str, Any]
) -> dict[str, Any] | None:
    video_id = str(row.get("video_id") or "").strip()
    if video_id:
        for video in videos:
            if str(video.get("video_id") or "") == video_id:
                return video
    title = _norm_title(row.get("title"))
    if not title:
        return None
    for video in videos:
        if _norm_title(video.get("title")) == title:
            return video
    return None


def live_rows(
    settings: dict[str, Any], cdp_url: str = "", rows: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Enrich manifest rows with the current state shown in YouTube Studio."""

    rows = rows if rows is not None else load_rows(settings, ["youtube"])
    _, inplace, uploader = _open_studio(settings, cdp_url)
    try:
        videos = _read_videos(inplace, uploader)
    finally:
        uploader.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        video = _match_video(videos, row)
        if video:
            record.update(
                {
                    "live_video_id": str(video.get("video_id") or ""),
                    "live_title": str(video.get("title") or ""),
                    "live_visibility": str(video.get("visibility") or ""),
                    "live_date": str(video.get("date_text") or ""),
                    "live_state": str(video.get("state") or ""),
                    "editable": bool(inplace.is_editable(video)),
                }
            )
        else:
            record.update(
                {
                    "live_video_id": "",
                    "live_title": "",
                    "live_visibility": "",
                    "live_date": "",
                    "live_state": "not found in Studio",
                    "editable": False,
                }
            )
        result.append(record)
    return result


def _backup_manifest(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    try:
        shutil.copy2(path, backup)
    except OSError:
        return None
    return backup


def update_manifest(
    settings: dict[str, Any],
    row: dict[str, Any],
    slot: datetime,
    result: dict[str, Any],
) -> Path | None:
    """Write a successful re-date back into the YouTube Shorts manifest."""

    path = manifest_path(settings, "youtube", str(row.get("source") or ""))
    manifest = store.read_json(path, {})
    if not isinstance(manifest, dict):
        return None
    record = manifest.get(str(row.get("story") or ""))
    if not isinstance(record, dict):
        return None

    values = {
        "status": str(result.get("status") or "scheduled"),
        "scheduled_at": str(result.get("scheduled_at") or slot.strftime("%Y-%m-%d %H:%M:%S")),
        "scheduled_date": slot.date().isoformat(),
        "video_id": str(result.get("video_id") or row.get("video_id") or ""),
        "video_url": str(result.get("video_url") or row.get("video_url") or ""),
    }
    parts = record.get("parts")
    if isinstance(parts, list):
        for part in parts:
            if not isinstance(part, dict):
                continue
            try:
                number = int(part.get("part") or 0)
            except (TypeError, ValueError):
                continue
            if number == int(row.get("part") or 0):
                part.update(values)
                break
    if int(row.get("part") or 0) in (0, 1) or str(
        record.get("scheduled_at") or ""
    ) == str(row.get("scheduled_at") or ""):
        record.update(values)
    record["updated_at"] = store.now_iso()

    backup = _backup_manifest(path)
    store.write_json(path, manifest)
    return backup


def _note(log: LogFn | None, message: str) -> None:
    if log is None:
        return
    try:
        log(message)
    except Exception:
        pass


def reschedule(
    settings: dict[str, Any],
    *,
    story: str = "",
    part: int | None = None,
    video_id: str = "",
    title: str = "",
    when: str = "",
    start_date: str = "",
    publish_time: str = "",
    interval_days: int = 1,
    apply: bool = False,
    cdp_url: str = "",
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Plan or apply a re-date of still-editable YouTube Shorts."""

    rows = load_rows(settings, ["youtube"])
    explicit = bool(str(when or "").strip())
    if explicit:
        slot = parse_when(when)
        if slot <= datetime.now():
            raise ValueError("That slot is not in the future.")
        if video_id:
            target: dict[str, Any] = {
                "story": story,
                "part": int(part or 0),
                "title": title,
                "video_id": video_id,
                "platform": "youtube",
                "scheduled_at": "",
            }
        else:
            matches = [
                row
                for row in rows
                if (not story or row["story"] == story)
                and (not part or row["part"] == int(part))
            ]
            if not matches:
                raise KeyError("No matching Short in the YouTube Shorts manifest.")
            if len(matches) > 1 and not part:
                raise ValueError("Several parts matched; pass --part to choose one.")
            target = matches[0]
        plan = [{"row": target, "slot": slot}]
    else:
        start = start_datetime(
            start_date or (date.today() + timedelta(days=1)).isoformat(),
            publish_time or settings.get("publish_time") or "10:00",
        )
        _, inplace, uploader = _open_studio(settings, cdp_url)
        try:
            videos = _read_videos(inplace, uploader)
        finally:
            uploader.close()
        candidates: list[dict[str, Any]] = []
        for row in rows:
            video = _match_video(videos, row)
            if not video or not inplace.is_editable(video):
                continue
            item = {"row": row, "slot": start, "video_id": str(video["video_id"])}
            candidates.append(item)
        candidates.sort(
            key=lambda item: (
                str(item["row"].get("scheduled_at") or ""),
                str(item["row"].get("story") or ""),
                int(item["row"].get("part") or 0),
            )
        )
        plan = plan_slots([item["row"] for item in candidates], start, interval_days)
        for item, planned in zip(candidates, plan):
            item["slot"] = planned["slot"]

    if not plan:
        return {"dry_run": not apply, "count": 0, "plan": [], "results": []}

    if not apply:
        return {"dry_run": True, "count": len(plan), "plan": public_plan(plan), "results": []}

    yt, inplace, uploader = _open_studio(settings, cdp_url)
    results: list[dict[str, Any]] = []
    with yt.UploadLock():
        try:
            videos = _read_videos(inplace, uploader)
        except Exception:
            uploader.close()
            raise
        for item in plan:
            row = item["row"]
            slot: datetime = item["slot"]
            video = _match_video(videos, row)
            if not video:
                results.append(
                    {
                        "story": row.get("story") or "",
                        "part": row.get("part") or 0,
                        "title": row.get("title") or "",
                        "error": "not found in YouTube Studio",
                    }
                )
                _note(log, f"Not found in Studio: {row.get('title') or row.get('story')}")
                continue
            if not inplace.is_editable(video):
                results.append(
                    {
                        "story": row.get("story") or "",
                        "part": row.get("part") or 0,
                        "title": row.get("title") or "",
                        "error": "already public; YouTube cannot re-date it",
                    }
                )
                _note(log, f"Already public, skipping: {video.get('title')}")
                continue
            if slot <= datetime.now():
                results.append(
                    {
                        "story": row.get("story") or "",
                        "part": row.get("part") or 0,
                        "title": row.get("title") or "",
                        "error": "slot is no longer in the future",
                    }
                )
                continue
            _note(log, f"Re-dating {video.get('title')} to {slot:%Y-%m-%d %H:%M}")
            try:
                result = uploader.schedule_existing_video(
                    str(video["video_id"]),
                    slot,
                    expected_title=str(video.get("title") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
                results.append(
                    {
                        "story": row.get("story") or "",
                        "part": row.get("part") or 0,
                        "title": row.get("title") or "",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                _note(log, f"FAILED: {type(exc).__name__}: {exc}")
                continue
            backup = None
            if row.get("story"):
                backup = update_manifest(settings, row, slot, result)
            results.append(
                {
                    "story": row.get("story") or "",
                    "part": row.get("part") or 0,
                    "title": row.get("title") or "",
                    "scheduled_at": result.get("scheduled_at") or slot.strftime("%Y-%m-%d %H:%M:%S"),
                    "video_url": result.get("video_url") or "",
                    "backup": str(backup) if backup else "",
                }
            )
        uploader.close()
    failures = sum(1 for item in results if item.get("error"))
    return {
        "dry_run": False,
        "count": len(results) - failures,
        "failed": failures,
        "plan": public_plan(plan),
        "results": results,
    }
