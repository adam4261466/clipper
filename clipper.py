"""Clipper command line interface.

Examples::

    py -3.13 clipper.py add https://www.youtube.com/watch?v=VIDEO_ID --run
    py -3.13 clipper.py queue --run
    py -3.13 clipper.py run
    py -3.13 clipper.py upload --dry-run
    py -3.13 clipper.py serve

Run ``py -3.13 clipper.py -h`` for the full list.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import accounts
import config as cfg
import ingest
import openshorts
import pipeline
import published
import store
import upload

QUEUE_FILE = cfg.PROJECT_ROOT / "queue.txt"


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #

def say(message: str = "") -> None:
    print(message, flush=True)


def fail(message: str, code: int = 1) -> int:
    print(f"ERROR: {message}", file=sys.stderr, flush=True)
    return code


def add_account_argument(parser: argparse.ArgumentParser) -> None:
    """Share one --account flag across account-aware subcommands."""

    parser.add_argument(
        "--account",
        metavar="ID",
        help="Shared account id (empty = legacy single-account settings)",
    )


def human_gb(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.1f} GB"


def print_job(job: dict[str, Any], *, verbose: bool = False) -> None:
    story = job.get("story") or job.get("id")
    status = job.get("status") or "?"
    progress = job.get("progress")
    progress_text = f"{float(progress):5.1f}%" if isinstance(progress, (int, float)) else "  -  "
    say(
        f"{story:<18} {status:<14} {progress_text}  "
        f"{str(job.get('title') or job.get('url') or '')[:64]}"
    )
    if job.get("message") and job.get("message") != "Queued":
        say(f"  {job['message']}")
    if job.get("error"):
        say(f"  error: {job['error']}")
    if verbose:
        say(f"  url: {job.get('url')}")
        say(f"  clips: {job.get('clip_count') or len(job.get('clips') or [])}")
        if job.get("openshorts_job_id"):
            say(f"  openshorts job: {job['openshorts_job_id']}")
        for clip in job.get("clips") or []:
            say(
                f"    {clip.get('part')}. {str(clip.get('title') or '')[:60]}"
                f"  [score {clip.get('score')}]"
            )
        for line in (job.get("openshorts_logs") or [])[-15:]:
            say(f"    | {line}")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_add(args: argparse.Namespace) -> int:
    urls: list[str] = list(args.urls or [])
    if args.file:
        path = Path(args.file).expanduser()
        if not path.is_file():
            return fail(f"URL file not found: {path}")
        urls.extend(
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )
    if not urls:
        return fail("Give at least one YouTube/Kick URL (or --file).")

    jobs = pipeline.enqueue_many(
        urls,
        target_clips=args.clips,
        clip_min_seconds=args.min_seconds,
        clip_max_seconds=args.max_seconds,
        auto_upload=args.auto_upload,
        account_id=getattr(args, "account", None),
    )
    if not jobs:
        return fail("No valid URLs were queued.")
    for job in jobs:
        say(f"Queued {job['story']}  {job['platform']:<8} {job['url']}")
    if args.run:
        say("\nRunning the queue (Ctrl+C stops after the current job)...")
        pipeline.run_queue(log=say)
    else:
        say("\nStart it with: py -3.13 clipper.py run")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    path = Path(args.file or QUEUE_FILE).expanduser()
    if not path.is_file():
        return fail(f"Queue file not found: {path}")
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        return fail(f"{path} has no URLs.")
    jobs = pipeline.enqueue_many(
        lines,
        target_clips=args.clips,
        auto_upload=args.auto_upload,
        account_id=getattr(args, "account", None),
    )
    say(f"Queued {len(jobs)} of {len(lines)} URLs from {path}.")
    if args.run and jobs:
        pipeline.run_queue(log=say)
    return 0


def cmd_scout(args: argparse.Namespace) -> int:
    import accounts
    import scout

    requested = getattr(args, "account", None)
    if requested is None:
        # Keep the saved/env account used by run_account.py and the scheduler.
        settings = cfg.load_settings()
    else:
        settings = cfg.load_settings(apply_account=False)
        account_id = str(requested).strip()
        settings["account_id"] = account_id
        try:
            if account_id:
                accounts.apply_to_settings(settings, account_id)
        except ValueError as exc:
            return fail(str(exc))
    if args.status:
        info = scout.status(settings)
        at = info["run_at"]
        say(f"Scout enabled: {info['enabled']}  daily at {at[0]:02d}:{at[1]:02d}")
        source = info.get("query") if info.get("mode") == "search" else "Top live games"
        language = info.get("language_label") or "Auto"
        if info.get("mode") == "search" and language != "Auto":
            source += f" ({language}, {str(info.get('language') or '').upper()})"
        say(f"Discovery: {source}")
        say(f"Last run: {info['last_run'] or 'never'} ({info['ran_at'] or '-'})")
        if info["error"]:
            say(f"Last error: {info['error']}")
        say(f"Seen {info['seen']} videos, picked {info['picked']} so far.")
        for row in info["last_report"][:10]:
            watching = row.get("live_viewers")
            watching = f"{float(watching):,.0f}" if watching else "-"
            say(
                f"  {str(row.get('score') or ''):>6}  "
                f"{watching:>10} watching  "
                f"{str(row.get('game') or '')[:16]:<16}  "
                f"{str(row.get('title') or '')[:60]}"
            )
        return 0
    if args.watch:
        scout.watch(settings, log=say)
        return 0

    result = scout.run_scout(
        settings,
        limit=args.limit,
        dry_run=args.dry_run,
        force=args.force,
        log=say,
    )
    if result.get("skipped"):
        say(f"Scout skipped: {result['reason']} (use --force to run again).")
        return 0
    say(
        f"Scanned {result.get('candidates', 0)} candidate(s); "
        f"{result.get('eligible', 0)} eligible."
    )
    for row in result.get("shortlist", [])[:10]:
        minutes = round(float(row.get("duration") or 0) / 60)
        watching = row.get("live_viewers")
        watching = f"{float(watching):,.0f}" if watching else "-"
        say(
            f"  score {str(row.get('score') or ''):>6}  "
            f"{watching:>10} watching  "
            f"{str(row.get('game') or '')[:18]:<18}  "
            f"{minutes:>4}m  {str(row.get('title') or '')[:60]}"
        )
    if result.get("dry_run"):
        say("Dry run: nothing queued. Remove --dry-run to queue these picks.")
    else:
        for item in result.get("picked", []):
            say(f"Queued {item['story']}  score={item['score']}  {item['url']}")
        if not result.get("picked"):
            say("Nothing new to queue today.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    settings = cfg.load_settings()
    summary = pipeline.status_summary(settings)
    if not summary.get("pending") and not args.loop:
        say("Nothing queued. Use 'add <url>' first.")
        return 0
    if args.loop:
        import scout

        scout.start_scheduler(settings, log=say)
        say("Looping: waiting for new queued jobs (Ctrl+C to stop).")
        try:
            while True:
                pipeline.run_queue(log=say, limit=args.limit)
                time.sleep(max(5, args.poll))
        except KeyboardInterrupt:
            say("\nStopped.")
        return 0
    done = pipeline.run_queue(log=say, limit=args.limit)
    say(f"\nFinished {len(done)} job(s).")
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    ctx = pipeline.PipelineContext()
    job = ctx.store.get(args.story)
    if job is None:
        return fail(f"Unknown job {args.story!r}")
    ctx.store.update(args.story, status="downloading", message="Downloading full VOD")

    def progress(percent: float, message: str) -> None:
        ctx.store.update(args.story, progress=percent, message=message)
        say(f"[{percent:5.1f}%] {message}")

    try:
        info = ingest.download(
            str(job.get("url") or ""),
            args.story,
            settings=ctx.settings,
            paths=ctx.paths,
            progress=progress,
            log=say,
            should_cancel=lambda: ctx.store.cancel_requested(args.story),
        )
    except Exception as exc:  # noqa: BLE001
        ctx.store.update(args.story, status="failed", error=str(exc))
        return fail(str(exc))
    ctx.store.update(
        args.story,
        status="downloaded",
        progress=100.0,
        message="Full VOD downloaded",
        title=info.get("title") or "",
        channel=info.get("channel") or "",
        duration=info.get("duration") or 0.0,
        source_path=info.get("source_path") or "",
    )
    say(f"Saved: {info.get('source_path')}")
    return 0


def cmd_clip(args: argparse.Namespace) -> int:
    job = pipeline.PipelineContext().store.get(args.story)
    if job is None:
        return fail(f"Unknown job {args.story!r}")
    result = pipeline.run_job(args.story, log=say)
    print_job(result, verbose=True)
    return 0 if result.get("status") in {"ready", "done"} else 1


def cmd_upload(args: argparse.Namespace) -> int:
    if args.story:
        summary = pipeline.upload_story(
            args.story,
            platforms=args.platforms,
            dry_run=args.dry_run,
        )
    else:
        summary = upload.run_uploads(
            cfg.load_settings(),
            platforms=args.platforms,
            dry_run=args.dry_run,
            start_date=args.start_date,
            publish_time=args.time,
            shorts_per_day=args.per_day,
            tiktok_publish_time=args.tiktok_time,
            max_uploads=args.max_uploads,
            account_id=getattr(args, "account", None),
        )
    if summary.get("error"):
        return fail(summary["error"])
    for platform, result in (summary.get("results") or {}).items():
        if not isinstance(result, dict):
            continue
        uploaded = result.get("uploaded") or []
        failed = result.get("failed") or []
        say(
            f"{upload.PLATFORM_LABELS.get(platform, platform)}: "
            f"{len(uploaded)} uploaded, {len(failed)} failed"
        )
        for item in uploaded[:20]:
            if isinstance(item, dict):
                say(
                    f"  + {item.get('story')} part {item.get('part')} "
                    f"-> {item.get('scheduled_for') or item.get('url') or 'scheduled'}"
                )
        for item in failed[:10]:
            if isinstance(item, dict):
                say(f"  ! {item.get('story')}: {item.get('error')}")
    if not summary.get("results"):
        say(summary.get("message") or "Nothing to upload.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    summary = pipeline.status_summary()
    jobs = summary["jobs"]
    if args.status:
        wanted = {item.strip().lower() for item in args.status.split(",")}
        jobs = [job for job in jobs if str(job.get("status")).lower() in wanted]
    if not jobs:
        say("No jobs yet. Add one with: py -3.13 clipper.py add <url>")
        return 0
    say(f"{'STORY':<18} {'STATUS':<14} {'PROGRESS':<8}  TITLE")
    for job in jobs:
        print_job(job)
    say("")
    say(
        f"{len(jobs)} job(s) | queue: {summary['queue']} | "
        f"finished stories: {len(summary['finished_stories'])} | "
        f"free on data drive: {human_gb(summary['free_gb'])}"
    )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    ctx = pipeline.PipelineContext()
    job = ctx.store.get(args.story)
    if job is None:
        return fail(f"Unknown job {args.story!r}")
    print_job(job, verbose=True)
    metadata = store.load_clip_metadata(ctx.paths, args.story)
    if metadata:
        say("\nClip metadata:")
        say(json.dumps(metadata, indent=2, ensure_ascii=False)[:6000])
    clips = store.existing_clip_paths(ctx.paths, args.story)
    if clips:
        say("\nClip files:")
        for part, path in clips.items():
            say(f"  {part}: {path}  ({path.stat().st_size / (1024 * 1024):.1f} MB)")
    if args.logs:
        say("\nLogs:")
        for line in job.get("openshorts_logs") or []:
            say(f"  {line}")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    if not pipeline.cancel(args.story):
        return fail(f"Unknown job {args.story!r}")
    say(f"Cancellation requested for {args.story}.")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    try:
        job = pipeline.pause(args.story)
    except KeyError as exc:
        return fail(str(exc))
    if job is None:
        return fail(f"{args.story} is not downloading or clipping; nothing to pause.")
    if str(job.get("status")) == "paused":
        say(f"Paused {args.story}. Resume later with: clipper.py resume {args.story}")
    else:
        say(
            f"Pause requested for {args.story}; it stops after the current step "
            "and keeps every finished chunk and clip."
        )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    try:
        job = pipeline.resume(args.story)
    except KeyError as exc:
        return fail(str(exc))
    except ValueError as exc:
        return fail(str(exc))
    say(f"Resumed {args.story} (status: {job.get('status')}).")
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    try:
        if args.redownload:
            pipeline.redownload(args.story)
            say(f"Re-queued {args.story} for a fresh download.")
        elif args.reclip:
            job = pipeline.reclip(args.story)
            if str(job.get("status")) == "downloaded":
                say(f"Re-queued {args.story} to re-clip from scratch (archive kept).")
            else:
                say(f"Re-queued {args.story} for a fresh download (no archive).")
        else:
            job = pipeline.retry(args.story)
            if str(job.get("status")) == "downloaded":
                say(f"Re-queued {args.story} to resume clipping (finished work kept).")
            else:
                say(f"Re-queued {args.story} to resume its download.")
    except KeyError as exc:
        return fail(str(exc))
    if args.run:
        pipeline.run_job(args.story, log=say)
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    ctx = pipeline.PipelineContext()
    if ctx.store.get(args.story) is None:
        return fail(f"Unknown job {args.story!r}")
    ctx.store.delete(args.story)
    say(f"Removed job {args.story} from the registry.")
    if args.purge:
        removed = 0
        for folder in (
            ctx.paths.job_dir(args.story),
            ctx.paths.library_dir(args.story),
        ):
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
                say(f"Deleted {folder}")
        if not removed:
            say("No media folders found.")
    return 0


def cmd_cookies(args: argparse.Namespace) -> int:
    """Refresh the shared cookie jar used by yt-dlp and OpenShorts."""

    settings = cfg.load_settings()
    paths = cfg.paths_for(settings)
    cfg.ensure_dirs(paths)
    dest = Path(str(args.output)).expanduser() if args.output else paths.state / "youtube_cookies.txt"
    exported = ingest.export_cookies(settings, dest)
    if not exported:
        return fail(
            "Could not read cookies from the browser profile. Close every "
            "Chrome window that uses that profile (flow starts one for "
            "uploads) and retry."
        )
    say(f"Exported cookies: {exported} ({exported.stat().st_size / 1024:.1f} KB)")
    if cfg.as_bool(settings.get("openshorts_sync_cookies"), True):
        synced = openshorts.sync_youtube_cookies(settings, exported, say)
        say("OpenShorts cookie sync: " + ("updated" if synced else "already current"))
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    """Open each platform's Studio tab in its own Chrome profile once."""

    settings = cfg.load_settings()
    platforms = list(args.platforms or [])
    try:
        opened = upload.open_login(
            settings,
            platforms or ["all"],
            account_id=getattr(args, "account", None),
            log=say,
        )
    except Exception as exc:  # noqa: BLE001 - report cleanly
        return fail(str(exc))
    if not opened:
        return fail("No login tabs were opened.")
    say("")
    say("Sign in once per tab. Uploads will reuse exactly these profiles.")
    return 0


def cmd_shorts(args: argparse.Namespace) -> int:
    """List or re-date Shorts that flow already scheduled/published."""

    settings = cfg.load_settings()
    action = getattr(args, "shorts_action", "list")
    if action == "list":
        rows = published.load_rows(settings, getattr(args, "platform", "all"))
        rows = published.filter_rows(
            rows,
            status=getattr(args, "status", ""),
            query=getattr(args, "query", ""),
        )
        if getattr(args, "json", False):
            say(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            say("No published Shorts found in flow's manifests.")
            return 0
        say(f"{'platform':<9} {'story':<20} {'part':>4}  {'status':<11} {'scheduled':<19} title")
        for row in rows:
            say(
                f"{row['platform']:<9} {row['story']:<20} {row['part']:>4}  "
                f"{row['status']:<11} {row['scheduled_at']:<19} "
                f"{row['title'][:70]}"
            )
        return 0

    # reschedule
    try:
        summary = published.reschedule(
            settings,
            story=str(getattr(args, "story", "") or ""),
            part=getattr(args, "part", None),
            video_id=str(getattr(args, "video_id", "") or ""),
            title=str(getattr(args, "title", "") or ""),
            when=str(getattr(args, "when", "") or ""),
            start_date=str(getattr(args, "start_date", "") or ""),
            publish_time=str(getattr(args, "time", "") or ""),
            interval_days=int(getattr(args, "interval_days", 1) or 1),
            apply=bool(getattr(args, "apply", False)),
            cdp_url=str(getattr(args, "cdp_url", "") or ""),
            log=say,
        )
    except (KeyError, ValueError, RuntimeError) as exc:
        return fail(str(exc))

    if summary.get("dry_run"):
        if not summary.get("count"):
            say("Nothing to re-date.")
            return 0
        say("Dry run — nothing was changed. Re-run with --apply to move these:")
        for item in summary["plan"]:
            say(
                f"  {item['story']} part {item['part']}: "
                f"{item['current'] or '?'} -> {item['scheduled_at']}  {item['title']}"
            )
        return 0

    for item in summary.get("results", []):
        if item.get("error"):
            say(f"FAILED {item['story']} part {item['part']}: {item['error']}")
        else:
            say(
                f"Moved {item['story']} part {item['part']} -> "
                f"{item['scheduled_at']}  {item['title']}"
            )
    failed = int(summary.get("failed") or 0)
    say(f"Rescheduled {summary.get('count', 0)}, failed {failed}.")
    return 0 if not failed else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import webui

    webui.serve(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        start_worker=bool(getattr(args, "auto_worker", False))
        and not bool(getattr(args, "no_worker", False)),
    )
    return 0


def cmd_settings(args: argparse.Namespace) -> int:
    settings = cfg.load_settings()
    if args.set:
        values: dict[str, Any] = {}
        for item in args.set:
            key, _, raw = item.partition("=")
            key = key.strip()
            if not key:
                continue
            if key not in cfg.DEFAULTS:
                return fail(f"Unknown setting {key!r}")
            values[key] = _coerce(key, raw.strip())
        path = cfg.save_settings(values)
        say(f"Saved {path}")
    settings = cfg.load_settings()
    shown = cfg.masked_settings(settings)
    for key in sorted(shown):
        say(f"{key:<28} {shown[key]}")
    return 0


def _coerce(key: str, raw: str) -> Any:
    default = cfg.DEFAULTS.get(key)
    if isinstance(default, bool):
        return cfg.as_bool(raw)
    if isinstance(default, int):
        return cfg.as_int(raw, default)
    return raw


# --------------------------------------------------------------------------- #
# Doctor
# --------------------------------------------------------------------------- #

def cmd_doctor(args: argparse.Namespace) -> int:
    settings = cfg.load_settings()
    paths = cfg.paths_for(settings)
    problems = 0

    def line(ok: bool | None, label: str, detail: str = "") -> None:
        nonlocal problems
        mark = "OK  " if ok else ("WARN" if ok is None else "FAIL")
        if ok is False:
            problems += 1
        say(f"[{mark}] {label}" + (f": {detail}" if detail else ""))

    say(f"Clipper doctor  ({cfg.PROJECT_ROOT})\n")
    version = sys.version_info
    line(version >= (3, 10), "Python", f"{version.major}.{version.minor}.{version.micro}")
    if version < (3, 11):
        line(False, "Python version", "3.11+ is required")

    # dependencies
    try:
        import yt_dlp

        line(True, "yt-dlp", getattr(yt_dlp.version, "__version__", "installed"))
    except ImportError:
        line(False, "yt-dlp", "py -3.13 -m pip install -r requirements.txt")

    runtimes = ingest.js_runtimes(settings)
    if runtimes:
        line(
            True,
            "yt-dlp JS runtime",
            ", ".join(f"{name} ({data['path']})" for name, data in sorted(runtimes.items())),
        )
    else:
        line(
            None,
            "yt-dlp JS runtime",
            "none found; YouTube may fail. Install Node.js "
            "(winget install OpenJS.NodeJS.LTS) or Deno",
        )

    components = ingest.remote_components(settings)
    line(
        True,
        "yt-dlp remote components",
        ", ".join(sorted(components)) + " (n/sig challenge solver)" if components else "disabled",
    )

    cookie_file = str(settings.get("download_cookies") or "").strip()
    if cookie_file:
        cookie_path = Path(cookie_file).expanduser()
        line(
            cookie_path.is_file(),
            "Download cookies",
            str(cookie_path) if cookie_path.is_file() else f"{cookie_path} (missing)",
        )
    else:
        browser_cookie = ingest.browser_cookies(settings)
        if browser_cookie:
            browser, profile = browser_cookie
            line(
                True,
                "Download cookies",
                f"from {browser} profile {profile or '(default)'}",
            )
        else:
            line(
                None,
                "Download cookies",
                "not configured; age-restricted/private videos will fail "
                "(set download_cookies_from_browser=auto)",
            )

    try:
        import imageio_ffmpeg

        line(True, "ffmpeg", imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        found = shutil.which("ffmpeg")
        line(bool(found), "ffmpeg", found or "not found (pip install imageio-ffmpeg)")

    # data dir
    try:
        cfg.ensure_dirs(paths)
        free = cfg.free_gb(paths.data)
        estimate_ok = free is None or free >= 15
        line(
            estimate_ok,
            "Data folder",
            f"{paths.data} ({human_gb(free)} free)",
        )
    except OSError as exc:
        line(False, "Data folder", str(exc))

    # flow
    flow = cfg.flow_dir(settings)
    uploaders = [flow / "youtube_uploader.py", flow / "tiktok_uploader.py"]
    missing = [path.name for path in uploaders if not path.is_file()]
    line(not missing, "flow uploaders", str(flow) if not missing else f"missing {missing}")

    # Gemini key
    key = cfg.flow_gemini_key(settings)
    line(bool(key), "Gemini key", "reused from flow" if key else "set openshorts_gemini_key")
    env_key = openshorts.env_has_gemini_key(settings)
    line(
        True if env_key else (None if key else False),
        "OpenShorts AI key",
        "GEMINI_API_KEY in OpenShorts .env"
        if env_key
        else "missing; synced before the next clip job",
    )

    if cfg.as_bool(settings.get("openshorts_sync_cookies"), True):
        env_file = str(settings.get("openshorts_env_file") or "").strip()
        env_path = (
            Path(env_file).expanduser()
            if env_file
            else cfg.openshorts_dir(settings) / ".env"
        )
        try:
            has_cookies = "YOUTUBE_COOKIES=" in env_path.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            has_cookies = False
        line(
            True if has_cookies else None,
            "OpenShorts cookies",
            f"YOUTUBE_COOKIES in {env_path}"
            if has_cookies
            else "not set yet; synced automatically before URL jobs",
        )

    # OpenShorts
    client = openshorts.OpenShortsClient(settings)
    healthy = client.health()
    if not healthy and args.start:
        say("      starting OpenShorts...")
        healthy = client.ensure_server(say)
    line(
        healthy,
        "OpenShorts API",
        f"{client.base_url} {'ready' if healthy else 'not reachable (start Docker / openshorts)'}",
    )

    # Chrome CDP: one instance per platform so YouTube and TikTok keep
    # different accounts (and never touch flow's own profile).
    for platform in upload.ALL_PLATFORMS:
        label = upload.PLATFORM_LABELS.get(platform, platform)
        cdp = upload.platform_cdp_url(settings, platform)
        profile = upload.platform_chrome_profile(settings, platform)
        version_url = cdp.rstrip("/") + "/json/version"
        try:
            with urllib.request.urlopen(version_url, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8"))
            line(
                True,
                f"{label} Chrome",
                f"{cdp} ({payload.get('Browser', 'unknown')}) · {profile}",
            )
        except (urllib.error.URLError, OSError, ValueError):
            line(
                None,
                f"{label} Chrome",
                f"{cdp} not running · {profile} "
                f"(run 'clipper.py login {platform}')",
            )

    # data folders that already exist
    counts = pipeline.status_summary(settings)
    line(True, "Jobs", f"{len(counts['jobs'])} registered, {counts['queue']} queued")
    line(True, "Finished stories", str(len(counts["finished_stories"])))

    say("")
    if problems:
        say(f"{problems} problem(s) found.")
        return 1
    say("Everything important is ready.")
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clipper",
        description=(
            "Download full YouTube/Kick VODs, let OpenShorts cut the best "
            "vertical Shorts, then schedule them with flow's uploaders."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  clipper add https://www.youtube.com/watch?v=VIDEO_ID --run\n"
            "  clipper queue --run\n"
            "  clipper upload --dry-run\n"
            "  clipper serve"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="Queue one or more VOD URLs")
    add.add_argument("urls", nargs="*", help="YouTube or Kick URLs")
    add.add_argument("--file", help="Read URLs from a text file")
    add.add_argument("--clips", type=int, help="Target number of Shorts (1-15, 0=AI)")
    add.add_argument("--min-seconds", type=float, help="Minimum clip length")
    add.add_argument("--max-seconds", type=float, help="Maximum clip length")
    add.add_argument("--auto-upload", action="store_true", help="Upload as soon as clips are ready")
    add.add_argument("--run", action="store_true", help="Process the queue immediately")
    add_account_argument(add)
    add.set_defaults(func=cmd_add)

    queue = sub.add_parser("queue", help="Queue every URL in queue.txt")
    queue.add_argument("--file", help="Alternative queue file")
    queue.add_argument("--clips", type=int)
    queue.add_argument("--auto-upload", action="store_true")
    queue.add_argument("--run", action="store_true")
    add_account_argument(queue)
    queue.set_defaults(func=cmd_queue)

    run = sub.add_parser("run", help="Process queued jobs")
    run.add_argument("--limit", type=int, default=0, help="Stop after N jobs (0 = all)")
    run.add_argument("--loop", action="store_true", help="Keep polling for new jobs")
    run.add_argument("--poll", type=int, default=30, help="Seconds between polls in --loop")
    add_account_argument(run)
    run.set_defaults(func=cmd_run)

    download = sub.add_parser("download", help="Download the full VOD for a job")
    download.add_argument("story")
    download.set_defaults(func=cmd_download)

    clip = sub.add_parser("clip", help="Run/redo download + OpenShorts for a job")
    clip.add_argument("story")
    clip.set_defaults(func=cmd_clip)

    scout_cmd = sub.add_parser(
        "scout", help="Find and queue popular videos for an account/brand"
    )
    add_account_argument(scout_cmd)
    scout_cmd.add_argument(
        "--limit", type=int, help="Videos to queue (default: scout_batch_size)"
    )
    scout_cmd.add_argument(
        "--dry-run", action="store_true", help="Show the ranking without queueing"
    )
    scout_cmd.add_argument(
        "--force", action="store_true", help="Run again even if already run today"
    )
    scout_cmd.add_argument(
        "--watch", action="store_true", help="Run the daily scheduler in this terminal"
    )
    scout_cmd.add_argument(
        "--status", action="store_true", help="Show the last scout run and picks"
    )
    scout_cmd.set_defaults(func=cmd_scout)

    up = sub.add_parser("upload", help="Schedule finished Shorts")
    up.add_argument("--story", help="Upload only one story")
    up.add_argument("--platforms", help="youtube,tiktok (default from settings)")
    up.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Plan only; defaults to the dry_run_upload setting",
    )
    up.add_argument("--start-date", help="YYYY-MM-DD (default: tomorrow)")
    up.add_argument("--time", help="YouTube publish time, e.g. 10:00")
    up.add_argument(
        "--per-day",
        type=int,
        help="Shorts per day (default: shorts_per_day setting, 3)",
    )
    up.add_argument("--tiktok-time", help="TikTok publish time")
    up.add_argument("--max-uploads", type=int)
    add_account_argument(up)
    up.set_defaults(func=cmd_upload)

    listing = sub.add_parser("list", help="List jobs")
    listing.add_argument("--status", help="Filter by status (comma separated)")
    listing.set_defaults(func=cmd_list)

    show = sub.add_parser("show", help="Show one job, its clips and metadata")
    show.add_argument("story")
    show.add_argument("--logs", action="store_true", help="Print the OpenShorts log tail")
    show.set_defaults(func=cmd_show)

    cancel = sub.add_parser("cancel", help="Cancel a job")
    cancel.add_argument("story")
    cancel.set_defaults(func=cmd_cancel)

    pause = sub.add_parser("pause", help="Pause a job, keeping finished chunks")
    pause.add_argument("story")
    pause.set_defaults(func=cmd_pause)

    resume = sub.add_parser("resume", help="Continue a paused job where it stopped")
    resume.add_argument("story")
    resume.set_defaults(func=cmd_resume)

    retry = sub.add_parser("retry", help="Requeue a failed job")
    retry.add_argument("story")
    retry.add_argument("--redownload", action="store_true", help="Delete the archive and download again")
    retry.add_argument(
        "--reclip",
        action="store_true",
        help="Throw away finished clips and analyse the VOD again",
    )
    retry.add_argument("--run", action="store_true", help="Run it immediately")
    retry.set_defaults(func=cmd_retry)

    delete = sub.add_parser("delete", help="Remove a job from the registry")
    delete.add_argument("story")
    delete.add_argument("--purge", action="store_true", help="Also delete downloaded media")
    delete.set_defaults(func=cmd_delete)

    shorts = sub.add_parser(
        "shorts", help="List or re-date Shorts already scheduled/published by flow"
    )
    shorts.set_defaults(func=cmd_shorts)
    short_sub = shorts.add_subparsers(dest="shorts_action", required=True)
    short_list = short_sub.add_parser("list", help="List published/scheduled Shorts")
    short_list.add_argument(
        "--platform", choices=("youtube", "tiktok", "all"), default="all"
    )
    short_list.add_argument("--status", help="Filter by status (comma separated)")
    short_list.add_argument("--query", help="Search story, title or video id")
    short_list.add_argument("--json", action="store_true", help="Print JSON rows")
    short_reschedule = short_sub.add_parser(
        "reschedule", help="Re-date a still-scheduled/private YouTube Short"
    )
    short_reschedule.add_argument("--story", help="Manifest story id")
    short_reschedule.add_argument("--part", type=int, help="Which part of that story")
    short_reschedule.add_argument("--video-id", help="YouTube video id (no manifest needed)")
    short_reschedule.add_argument("--title", help="Expected Studio title with --video-id")
    short_reschedule.add_argument("--when", help="New slot, e.g. '2026-11-20 10:00'")
    short_reschedule.add_argument("--start-date", help="First slot for a bulk re-date")
    short_reschedule.add_argument("--time", help="Time for a bulk re-date (default: settings)")
    short_reschedule.add_argument("--interval-days", type=int, default=1)
    short_reschedule.add_argument(
        "--apply", action="store_true", help="Change Studio; otherwise dry run"
    )
    short_reschedule.add_argument(
        "--cdp-url",
        help="Override flow's Chrome CDP URL (default: cdp_url / 9222, flow's account)",
    )

    serve = sub.add_parser("serve", help="Start the local web UI")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--no-browser", action="store_true")
    serve.add_argument(
        "--auto-worker",
        action="store_true",
        help="Auto-start every stage at server start (default: idle; use the UI buttons)",
    )
    serve.add_argument(
        "--no-worker",
        action="store_true",
        help=argparse.SUPPRESS,  # kept for old scripts; idle is now the default
    )
    serve.set_defaults(func=cmd_serve)

    settings_cmd = sub.add_parser("settings", help="Show or change settings.json")
    settings_cmd.add_argument("--set", action="append", metavar="KEY=VALUE")
    add_account_argument(settings_cmd)
    settings_cmd.set_defaults(func=cmd_settings)

    doctor = sub.add_parser("doctor", help="Check dependencies and services")
    doctor.add_argument("--start", action="store_true", help="Try to start OpenShorts/Docker")
    doctor.set_defaults(func=cmd_doctor)

    cookies = sub.add_parser(
        "cookies", help="Export browser cookies for yt-dlp and OpenShorts"
    )
    cookies.add_argument("--output", help="Destination cookies.txt (default: state/)")
    cookies.set_defaults(func=cmd_cookies)

    login = sub.add_parser(
        "login",
        help="Open YouTube/TikTok Studio in each platform's own Chrome profile",
    )
    login.add_argument(
        "platforms",
        nargs="*",
        help="youtube, tiktok or all (default: all)",
    )
    add_account_argument(login)
    login.set_defaults(func=cmd_login)

    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to cp1252; job titles/logs are UTF-8 (emoji,
    # non-Latin channel names) and would crash print().
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    account_id = str(getattr(args, "account", "") or "").strip()
    if account_id:
        try:
            accounts.apply_environment(account_id)
        except ValueError as exc:
            return fail(str(exc))
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        say("\nInterrupted.")
        return 130
    except Exception as exc:  # noqa: BLE001 - last-resort CLI error
        return fail(f"{exc.__class__.__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
