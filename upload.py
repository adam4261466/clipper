"""Publish clipper clips with flow's existing Chrome uploaders.

Flow's uploaders expect ``output/<story>/video/final_video.mp4`` plus a
``shorts/metadata.json``.  We build a hardlinked "upload view" containing only
fully finished stories, then hand that folder to flow.  This keeps uploads away
from jobs that are still downloading or clipping, and reuses the exact browser
automation (login profile, scheduling, manifests, daily limits) already proven
in flow.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import accounts
import config as cfg
import hashtags as hashtag_gen
import store

ALL_PLATFORMS = ("youtube", "tiktok")
PLATFORM_LABELS = {"youtube": "YouTube", "tiktok": "TikTok"}
SHORTS_MANIFESTS = {
    "youtube": "youtube_shorts_uploads.json",
    "tiktok": "tiktok_shorts_uploads.json",
}
DONE_SHORT_STATUSES = {"scheduled", "uploaded", "published"}
LOGIN_URLS = {
    "youtube": "https://studio.youtube.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload?from=upload",
}
LOGIN_MATCH = {"youtube": "studio.youtube.com", "tiktok": "tiktokstudio"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_start_date(
    value: Any,
    say: Callable[[str], None] | None = None,
) -> str:
    """Return a date the uploader can actually schedule from.

    Flow's uploaders walk forward from ``start_date``.  A saved date left in the
    past (for example after a few days away) makes them skip every old slot two
    days at a time, which can consume TikTok's 10-day window before a single
    new clip is queued.  Mirror flow's dashboard rule: empty/invalid means the
    uploader's own default (tomorrow), and stale dates are advanced to tomorrow.
    """

    text = str(value or "").strip()
    if not DATE_RE.match(text):
        return ""
    try:
        day = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return ""
    tomorrow = date.today() + timedelta(days=1)
    if day < tomorrow:
        if say:
            say(
                f"Start date {day.isoformat()} is in the past; "
                f"scheduling from {tomorrow.isoformat()} instead."
            )
        return tomorrow.isoformat()
    return day.isoformat()


def publish_summary_note(summary: dict[str, Any]) -> str:
    """Explain what a scheduling run actually queued (never a vague success)."""

    if summary.get("error"):
        return f"Upload scheduling failed: {summary['error']}"
    planned: dict[str, Any] = summary.get("planned") or {}
    total = sum(int(item or 0) for item in planned.values())
    if not total:
        return (
            "No new clips queued — all finished Shorts are already scheduled "
            "in the manifests (or their platform is blocked). Nothing was "
            "uploaded to YouTube/TikTok again."
        )
    detail = ", ".join(
        f"{PLATFORM_LABELS.get(platform, platform)}: {count}"
        for platform, count in planned.items()
        if int(count or 0)
    )
    return f"Scheduled {total} new Short(s) — {detail}."


def account_settings(
    settings: dict[str, Any], account_id: str | None = None
) -> tuple[dict[str, Any], str]:
    """Return a settings copy with a shared account's registry values applied."""

    settings = dict(settings)
    resolved = str(account_id or settings.get("account_id") or "").strip()
    if resolved:
        accounts.apply_to_settings(settings, resolved)
    return settings, resolved


def platform_cdp_url(settings: dict[str, Any], platform: str) -> str:
    """Debug endpoint for one platform's own Chrome instance."""

    if platform not in ALL_PLATFORMS:
        raise ValueError(f"Unknown platform {platform!r}")
    value = str(settings.get(f"{platform}_cdp_url") or "").strip()
    if not value:
        value = str(settings.get("cdp_url") or "").strip()
    return value or cfg.CDP_DEFAULT_URL


def platform_chrome_profile(settings: dict[str, Any], platform: str) -> Path:
    """Dedicated Chrome profile so each platform keeps its own account."""

    if platform not in ALL_PLATFORMS:
        raise ValueError(f"Unknown platform {platform!r}")
    raw = str(settings.get(f"{platform}_chrome_profile") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return cfg.paths_for(settings).data / "chrome" / platform


def open_login(
    settings: dict[str, Any],
    platforms: Any = None,
    *,
    account_id: str | None = None,
    log: Callable[[str], None] | None = None,
) -> list[dict[str, str]]:
    """Open each platform's Studio sign-in tab in its dedicated profile."""

    settings, account_id = account_settings(settings, account_id)

    def say(message: str) -> None:
        print(message)
        if log:
            try:
                log(message)
            except Exception:
                pass

    chosen = parse_platforms(
        platforms if platforms is not None else settings.get("platforms")
    )
    if not chosen:
        raise ValueError("Pick at least one platform (youtube, tiktok).")

    prepare_flow(settings)
    from ai.chrome_cdp import ChromeSession, ensure_chrome, get_or_create_page

    opened: list[dict[str, str]] = []
    for platform in chosen:
        label = PLATFORM_LABELS.get(platform, platform)
        cdp_url = platform_cdp_url(settings, platform)
        profile = platform_chrome_profile(settings, platform)
        url = LOGIN_URLS[platform]
        say(f"{label}: {cdp_url}  profile {profile}")
        # Launch Chrome for this profile when it is not running yet; the tab is
        # then reused so the sign-in survives until the next upload run.
        ensure_chrome([url], cdp_url=cdp_url, profile=profile)
        session = ChromeSession(cdp_url)
        try:
            session.connect()
            assert session.context is not None
            page = get_or_create_page(
                session.context, url, match_substring=LOGIN_MATCH[platform]
            )
            opened.append(
                {
                    "platform": platform,
                    "cdp_url": cdp_url,
                    "profile": str(profile),
                    "url": page.url,
                }
            )
            say(f"  Sign in once in the {label} tab. Chrome stays open for uploads.")
        finally:
            session.close()
    return opened


def parse_platforms(value: Any) -> list[str]:
    if value is None:
        value = "youtube,tiktok"
    raw = (
        [str(item) for item in value]
        if isinstance(value, (list, tuple))
        else str(value).replace(";", ",").split(",")
    )
    chosen: list[str] = []
    for item in raw:
        name = item.strip().lower()
        if not name:
            continue
        if name in ("all", "both", "*"):
            for platform in ALL_PLATFORMS:
                if platform not in chosen:
                    chosen.append(platform)
            continue
        if name in ("none", "off", "disabled"):
            return []
        if name not in ALL_PLATFORMS:
            raise ValueError(
                f"Unknown platform {name!r}; use youtube, tiktok, all or none."
            )
        if name not in chosen:
            chosen.append(name)
    return chosen


def require_tiktok_confirmation(
    result: dict[str, Any],
    say: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Move unverified TikTok results out of the "uploaded" bucket.

    Older flow versions reported ``uploaded`` with ``video_id: null`` after
    only checking that the browser left the upload editor.  That produced
    fake "scheduled" rows which never went live.  A result counts as verified
    when the uploader set ``confirmed`` (new flow) or supplied a post id
    (older flow).  Everything else is reported as a failure.
    """

    def note(message: str) -> None:
        if say:
            try:
                say(message)
            except Exception:
                pass

    if not isinstance(result, dict):
        return result
    uploaded = list(result.get("uploaded") or [])
    failed = list(result.get("failed") or [])
    kept: list[Any] = []
    for entry in uploaded:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        verified = bool(entry["confirmed"]) if "confirmed" in entry else bool(
            entry.get("video_id")
        )
        if verified:
            kept.append(entry)
            continue
        message = (
            "TikTok did not confirm a scheduled post for this video; "
            "not recorded as scheduled."
        )
        failed.append({**entry, "error": message})
        note(
            f"TikTok upload unverified for {entry.get('story', '?')} "
            f"part {entry.get('part', '?')}: {message}"
        )
    if len(kept) == len(uploaded):
        return result
    return {**result, "uploaded": kept, "failed": failed}


def prepare_flow(settings: dict[str, Any]) -> Path:
    """Make flow importable and apply the shared environment.

    Clipper imports flow's uploaders in-process, but it must not inherit flow's
    global lock/ledger/debug paths: someone may be running flow's own dashboard
    and uploaders at the same time.  Point every import-time path at Clipper's
    state folder (already account-scoped by ``account_settings``) before the
    uploader modules are loaded.
    """

    flow = cfg.flow_dir(settings)
    if not (flow / "youtube_uploader.py").is_file():
        raise RuntimeError(
            f"flow checkout not found at {flow}. Set flow_dir in settings.json."
        )
    if str(flow) not in sys.path:
        sys.path.insert(0, str(flow))

    paths = cfg.paths_for(settings)
    paths.state.mkdir(parents=True, exist_ok=True)
    os.environ["FLOW_OUTPUT_ROOT"] = str(paths.state)
    os.environ["FLOW_OUTBOX_ROOT"] = str(paths.outbox)
    os.environ["FLOW_MANIFESTS_DIR"] = str(paths.state)
    os.environ["FLOW_LEDGER_PATH"] = str(paths.state / "flow_ledger.json")
    for platform, filename in SHORTS_MANIFESTS.items():
        os.environ[f"FLOW_{platform.upper()}_SHORTS_MANIFEST"] = str(
            paths.state / filename
        )
    os.environ["FLOW_YOUTUBE_MANIFEST"] = str(
        paths.state / "youtube_uploads.json"
    )
    os.environ["FLOW_TIKTOK_MANIFEST"] = str(paths.state / "tiktok_uploads.json")

    cfg.apply_flow_environment(settings)
    return flow


def active_clips(
    paths: cfg.Paths, story: str
) -> tuple[dict[str, Any], list[tuple[int, dict[str, Any]]]]:
    """Clips that still exist and have not been reviewed out.

    OpenShorts metadata can list parts that were never rendered or that the
    user deleted in the library review table.  Those rows must not hold the
    whole story hostage when deciding what can be scheduled.
    """

    metadata = store.load_clip_metadata(paths, story) or {}
    clips = metadata.get("clips") if isinstance(metadata, dict) else None
    active: list[tuple[int, dict[str, Any]]] = []
    if isinstance(clips, list):
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            if str(clip.get("review") or "").strip().lower() == "deleted":
                continue
            try:
                part = int(clip.get("part") or 0)
            except (TypeError, ValueError):
                continue
            if part < 1:
                continue
            candidate = store.short_output_path(paths, story, part)
            try:
                if not candidate.is_file() or candidate.stat().st_size <= 0:
                    continue
            except OSError:
                continue
            active.append((part, clip))
    return metadata, active


def finished_stories(paths: cfg.Paths) -> list[str]:
    """Stories whose remaining, non-deleted clip files are all present."""

    finished: list[str] = []
    if not paths.library.is_dir():
        return finished
    for folder in sorted(paths.library.iterdir()):
        if not folder.is_dir():
            continue
        _metadata, active = active_clips(paths, folder.name)
        if not active:
            continue
        if all(
            (candidate := store.short_output_path(paths, folder.name, part)).is_file()
            and candidate.stat().st_size > 0
            for part, _clip in active
        ):
            finished.append(folder.name)
    return finished


def build_upload_view(
    paths: cfg.Paths,
    stories: list[str] | None = None,
    *,
    settings: dict[str, Any] | None = None,
    log: Callable[[str], None] | None = None,
) -> Path:
    """Create ``state/upload_view`` with hardlinks to finished stories only.

    Before copying metadata, enrich it with VEED hashtags/tags when generation
    is enabled.  Providers are best-effort so an offline VEED never blocks a
    scheduled upload.
    """

    stories = stories if stories is not None else finished_stories(paths)
    view = paths.state / "upload_view"
    if view.exists():
        shutil.rmtree(view, ignore_errors=True)
    view.mkdir(parents=True, exist_ok=True)

    for story in stories:
        if settings is not None and hashtag_gen.enabled(settings):
            try:
                hashtag_gen.enrich_metadata(paths, settings, story, log=log)
            except Exception as exc:  # noqa: BLE001 - metadata is not fatal
                if log:
                    try:
                        log(f"Hashtag enrichment skipped for {story}: {exc}")
                    except Exception:
                        pass
        source_dir = paths.library / story
        target_dir = view / story
        (target_dir / "video").mkdir(parents=True, exist_ok=True)
        (target_dir / "shorts").mkdir(parents=True, exist_ok=True)

        final = source_dir / "video" / "final_video.mp4"
        if final.is_file():
            store.link_or_copy(final, target_dir / "video" / "final_video.mp4")
        for name in ("title.txt", "description.txt"):
            origin = source_dir / name
            if origin.is_file():
                shutil.copy2(origin, target_dir / name)

        # Re-read after hashtag enrichment and drop reviewed-out/missing parts
        # so flow never plans a clip the user deleted from the library.
        metadata, active = active_clips(paths, story)
        view_metadata = dict(metadata)
        view_metadata["clips"] = [clip for _part, clip in active]
        store.write_json(target_dir / "shorts" / store.METADATA_NAME, view_metadata)
        for part, _clip in active:
            clip = store.short_output_path(paths, story, part)
            if clip.is_file():
                store.link_or_copy(clip, target_dir / "shorts" / clip.name)
    return view


def _short_record_status(parts: list[dict[str, Any]]) -> str:
    statuses = [str(part.get("status") or "").strip().lower() for part in parts]
    if not statuses:
        return "failed"
    if any(status not in DONE_SHORT_STATUSES for status in statuses):
        return "failed" if "failed" in statuses else "partial"
    return "scheduled"


def prune_short_manifests(
    paths: cfg.Paths, stories: list[str], *, log: Callable[[str], None] | None = None
) -> None:
    """Forget manifest parts whose clip was reviewed out or lost on disk.

    Otherwise flow keeps retrying part 1 forever even though the library now
    only holds (for example) parts 7-20, and the story looks failed forever.
    """

    for platform, filename in SHORTS_MANIFESTS.items():
        path = paths.state / filename
        if not path.is_file():
            continue
        manifest = store.read_json(path, {})
        if not isinstance(manifest, dict):
            continue
        changed = False
        for story in stories:
            record = manifest.get(story)
            if not isinstance(record, dict):
                continue
            parts = record.get("parts")
            if not isinstance(parts, list):
                continue
            if not parts:
                manifest.pop(story, None)
                changed = True
                continue
            _metadata, active = active_clips(paths, story)
            allowed = {part for part, _clip in active}
            kept: list[dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                try:
                    number = int(part.get("part") or 0)
                except (TypeError, ValueError):
                    continue
                if number in allowed:
                    kept.append(part)
            if len(kept) != len(parts):
                changed = True
                if log:
                    log(
                        f"Removed {len(parts) - len(kept)} stale "
                        f"{PLATFORM_LABELS.get(platform, platform)} Short part(s) "
                        f"for {story}."
                    )
                if kept:
                    record["parts"] = kept
                    record["status"] = _short_record_status(kept)
                    record["updated_at"] = store.now_iso()
                else:
                    # Nothing left to show or retry for this story.
                    manifest.pop(story, None)
        if changed:
            store.write_json(path, manifest)


def run_uploads(
    settings: dict[str, Any],
    *,
    platforms: Any = None,
    dry_run: bool | None = None,
    start_date: str | None = None,
    publish_time: str | None = None,
    shorts_per_day: int | None = None,
    tiktok_publish_time: str | None = None,
    max_uploads: int | None = None,
    stories: list[str] | None = None,
    account_id: str | None = None,
    log: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Schedule finished Shorts on every requested platform."""

    settings, account_id = account_settings(settings, account_id)
    notes: list[str] = []

    def cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    def say(message: str) -> None:
        print(message)
        notes.append(message)
        if log:
            try:
                log(message)
            except Exception:
                pass

    chosen = parse_platforms(platforms if platforms is not None else settings.get("platforms"))
    if account_id:
        # A brand may only have one of the two platforms registered.  Never
        # fall back to a profile owned by a different brand.
        try:
            account = accounts.get(account_id) or {}
            registered = {
                str(item.get("platform") or "").strip().lower()
                for item in accounts.list_accounts()
                if item.get("workflow") == account.get("workflow")
                and item.get("brand") == account.get("brand")
                and item.get("enabled", True)
            }
            if registered:
                narrowed = [platform for platform in chosen if platform in registered]
                if narrowed:
                    if len(narrowed) != len(chosen):
                        say(f"Account {account_id} publishes only: {', '.join(narrowed)}")
                    chosen = narrowed
        except Exception:  # noqa: BLE001 - registry is optional
            pass
    if not chosen:
        return {"platforms": [], "message": "No upload platforms enabled."}

    paths = cfg.paths_for(settings)
    cfg.ensure_dirs(paths)
    finished = finished_stories(paths)
    if stories is None:
        selected = finished
    else:
        # An explicit selection must still be finished; never schedule a story
        # whose clips are still being downloaded.
        selected = [story for story in stories if story in finished]
    per_day = max(
        1,
        cfg.as_int(
            shorts_per_day if shorts_per_day is not None else settings.get("shorts_per_day"),
            3,
        ),
    )
    summary: dict[str, Any] = {
        "platforms": chosen,
        "stories": selected,
        "story_count": len(selected),
        "shorts_per_day": per_day,
        "started_at": store.now_iso(),
        "dry_run": bool(
            settings.get("dry_run_upload") if dry_run is None else dry_run
        ),
        "results": {},
        "notes": notes,
        "planned": {},
        "start_date": "",
        "error": "",
    }
    if cancelled():
        summary["cancelled"] = True
        summary["message"] = "Upload cancelled."
        return summary
    if not selected:
        if stories:
            summary["message"] = (
                "None of the requested stories have remaining clips yet."
            )
        else:
            summary["message"] = "No finished clips to upload yet."
        return summary

    def _run_selected() -> dict[str, Any]:
        """Rebuild the upload view and hand it to flow's uploaders."""

        if cancelled():
            summary["cancelled"] = True
            summary["message"] = "Upload cancelled."
            return summary
        try:
            prepare_flow(settings)
            view = build_upload_view(paths, selected, settings=settings, log=say)
        except Exception as exc:  # noqa: BLE001 - report cleanly to CLI/UI
            summary["error"] = str(exc)
            summary["message"] = publish_summary_note(summary)
            return summary

        dry = bool(summary["dry_run"])
        if not dry:
            prune_short_manifests(paths, selected, log=say)
        start = normalize_start_date(
            start_date if start_date is not None else settings.get("start_date"),
            say,
        )
        summary["start_date"] = start
        yt_time = publish_time or str(settings.get("publish_time") or "10:00")
        tt_time = (
            tiktok_publish_time
            or str(settings.get("tiktok_publish_time") or yt_time)
        )
        limit = max_uploads if max_uploads is not None else cfg.as_int(
            settings.get("max_uploads"), 0
        )
        max_uploads_value = limit if limit and limit > 0 else None

        if cancelled():
            summary["cancelled"] = True
            summary["message"] = "Upload cancelled."
            summary["finished_at"] = store.now_iso()
            shutil.rmtree(view, ignore_errors=True)
            return summary

        chrome_failures: dict[str, str] = {}
        if not dry:
            # Each platform has its own Chrome profile, so an upload can never
            # touch the other platform's (or flow's) account.
            try:
                from ai.chrome_cdp import ensure_chrome
            except Exception as exc:  # noqa: BLE001 - report cleanly to CLI/UI
                summary["error"] = f"flow's Chrome helper is unavailable: {exc}"
                return summary

            for platform in chosen:
                if cancelled():
                    summary["cancelled"] = True
                    summary["message"] = "Upload cancelled."
                    summary["finished_at"] = store.now_iso()
                    shutil.rmtree(view, ignore_errors=True)
                    return summary
                label = PLATFORM_LABELS.get(platform, platform)
                cdp_url = platform_cdp_url(settings, platform)
                profile = platform_chrome_profile(settings, platform)
                try:
                    if ensure_chrome(
                        [LOGIN_URLS[platform]], cdp_url=cdp_url, profile=profile
                    ):
                        say(f"Started {label} Chrome with {profile}.")
                except Exception as exc:  # noqa: BLE001 - keep the other platform running
                    chrome_failures[platform] = str(exc)
                    say(f"Could not start {label} Chrome: {exc}")

        say(
            f"Upload view: {len(selected)} finished stories -> {view}"
        )
        say(
            f"Schedule: {per_day} Short(s) per day at {yt_time}"
            + (f", starting {start}" if start else ", starting tomorrow (default)")
            + "."
        )

        for platform in chosen:
            if cancelled():
                summary["cancelled"] = True
                summary["message"] = "Upload cancelled."
                summary["finished_at"] = store.now_iso()
                shutil.rmtree(view, ignore_errors=True)
                return summary
            label = PLATFORM_LABELS.get(platform, platform)
            say(f"--- {label} Shorts ---")
            cdp_url = platform_cdp_url(settings, platform)
            if platform in chrome_failures:
                message = (
                    f"Chrome remote debugging is not available on {cdp_url}: "
                    f"{chrome_failures[platform]}. Run "
                    f"'clipper.py login {platform}' to sign in once, then retry."
                )
                say(f"{label} skipped: {message}")
                summary["results"][platform] = {
                    "error": message,
                    "uploaded": [],
                    "failed": [{"story": "-", "error": message}],
                }
                continue
            try:
                from youtube_uploader import UploadCancelled

                if platform == "youtube":
                    from youtube_uploader import upload_all_finished_shorts

                    result = upload_all_finished_shorts(
                        output_root=view,
                        outbox_root=paths.outbox,
                        include_outbox=False,
                        manifest_path=paths.state / "youtube_shorts_uploads.json",
                        youtube_manifest_path=paths.state / "youtube_uploads.json",
                        start_date=start,
                        publish_time=yt_time,
                        shorts_per_day=per_day,
                        max_uploads=max_uploads_value,
                        create_videos=False,
                        dry_run=dry,
                        cdp_url=cdp_url,
                    )
                else:
                    from tiktok_uploader import upload_all_finished_tiktok_shorts

                    result = upload_all_finished_tiktok_shorts(
                        output_root=view,
                        outbox_root=paths.outbox,
                        include_outbox=False,
                        manifest_path=paths.state / "tiktok_shorts_uploads.json",
                        tiktok_manifest_path=paths.state / "tiktok_uploads.json",
                        start_date=start,
                        publish_time=tt_time,
                        shorts_per_day=per_day,
                        max_uploads=max_uploads_value,
                        max_schedule_days=cfg.as_float(
                            settings.get("tiktok_schedule_days"), 10
                        ),
                        create_videos=False,
                        dry_run=dry,
                        cdp_url=cdp_url,
                    )
                    result = require_tiktok_confirmation(result, say)
                if isinstance(result, dict) and result.get("cancelled"):
                    summary["cancelled"] = True
                    summary["message"] = "Upload cancelled."
                    summary["finished_at"] = store.now_iso()
                    shutil.rmtree(view, ignore_errors=True)
                    return summary
                summary["results"][platform] = result
            except UploadCancelled:
                summary["cancelled"] = True
                summary["message"] = "Upload cancelled."
                summary["finished_at"] = store.now_iso()
                shutil.rmtree(view, ignore_errors=True)
                return summary
            except Exception as exc:  # noqa: BLE001 - keep the other platform running
                say(f"{label} upload failed: {exc}")
                summary["results"][platform] = {
                    "error": str(exc),
                    "uploaded": [],
                    "failed": [{"story": "-", "error": str(exc)}],
                }

        if chrome_failures and len(chrome_failures) == len(chosen):
            summary["error"] = (
                "No platform Chrome could be started. Run "
                "'clipper.py login all' once, then retry."
            )
        for platform, result in summary["results"].items():
            items = result.get("planned")
            if items is None:
                items = result.get("plan")
            summary["planned"][platform] = len(items) if isinstance(items, list) else 0
        summary["message"] = publish_summary_note(summary)
        summary["finished_at"] = store.now_iso()
        shutil.rmtree(view, ignore_errors=True)
        return summary

    def run_selected() -> dict[str, Any]:
        """Give Studio a live Stop callback, then clear it when the run ends."""

        # prepare_flow() puts the Flow checkout on sys.path; importing the
        # uploader before that point raises "No module named youtube_uploader".
        prepare_flow(settings)
        from youtube_uploader import set_cancel_check

        set_cancel_check(should_cancel)
        try:
            return _run_selected()
        finally:
            set_cancel_check(None)

    # The daily scheduler and a manual `clipper.py upload` live in different
    # processes and both rebuild state/upload_view, so they must not overlap.
    # Wait a while for an in-flight run, then fail cleanly rather than hang.
    lock_kwargs: dict[str, Any] = {"timeout": 300.0}
    if should_cancel is not None:
        lock_kwargs["should_cancel"] = should_cancel
    with store.file_lock(paths.state / "upload.lock", **lock_kwargs) as held:
        if not held:
            if cancelled():
                summary["cancelled"] = True
                summary["message"] = "Upload cancelled."
            else:
                summary["error"] = "Another upload run is already in progress."
            return summary
        return run_selected()


def reset_uploads(
    settings: dict[str, Any],
    story: str,
    *,
    platforms: Any = None,
) -> list[str]:
    """Forget a story in the Shorts manifests so it can be uploaded again."""

    chosen = parse_platforms(platforms if platforms is not None else settings.get("platforms"))
    paths = cfg.paths_for(settings)
    removed: list[str] = []
    files = {
        "youtube": "youtube_shorts_uploads.json",
        "tiktok": "tiktok_shorts_uploads.json",
    }
    for platform in chosen:
        name = files.get(platform)
        if not name:
            continue
        path = paths.state / name
        manifest = store.read_json(path, {})
        if isinstance(manifest, dict) and story in manifest:
            manifest.pop(story, None)
            store.write_json(path, manifest)
            removed.append(name)
    return removed
