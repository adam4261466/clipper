"""End-to-end orchestration: download -> OpenShorts -> publish -> upload.

A job moves through these statuses::

    queued -> downloading -> downloaded -> submitting -> clipping
           -> fetching_clips -> publishing -> ready
           -> uploading (optional) -> done

Failures land in ``failed`` and are retried from scratch (or resumed when the
source archive already exists).  ``paused`` is a deliberate stop: every finished
chunk and clip stays on disk and ``resume`` puts the job back in the queue.
Everything is plain files under ``<data_dir>`` so a crashed run never loses a
finished VOD.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import accounts
import config as cfg
import ingest
import openshorts
import store
import upload

LogFn = Callable[[str], None]
ProgressFn = Callable[[float, str], None]


class JobCancelled(RuntimeError):
    pass


class JobPaused(RuntimeError):
    """Raised when a worker stops because the user asked to pause."""
    pass


class PipelineContext:
    """Settings + paths + registry bundled for one run."""

    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings or cfg.load_settings()
        self.paths = cfg.paths_for(self.settings)
        cfg.ensure_dirs(self.paths)
        self.store = store.JobStore(self.paths.state / "jobs.json")


# Only one job may touch OpenShorts/browser uploads at a time; concurrent runs
# would fight over the same Docker container and Chrome profile.  Downloads are
# independent: a second job may download while this one is being clipped.
_run_lock = threading.Lock()
_worker_lock = threading.Lock()
_scheduler_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_downloader_thread: threading.Thread | None = None
_scheduler_thread: threading.Thread | None = None

# UI-controlled stop switches.  Stop is immediate: the switch cancels the job
# the stage is working on, wakes the loop and returns as soon as the thread has
# gone.  Each switch is cleared when that stage is started again.
_worker_stop = threading.Event()
_downloader_stop = threading.Event()
_scheduler_stop = threading.Event()
# "Run now" for an already-running upload scheduler: wakes the daily loop for
# one extra pass instead of waiting up to the next poll/daily slot.
_upload_force_pass = threading.Event()

# How often an idle worker checks its stop switch.  Long poll intervals would
# otherwise leave the UI showing "stopping" for 15+ seconds after a click.
_STOP_POLL_SECONDS = 0.2
_STOP_JOIN_SECONDS = 1.0


def _wait_or_stop(event: threading.Event, seconds: float) -> bool:
    """Wait up to ``seconds``, but return at once when stop is requested."""

    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if event.wait(min(_STOP_POLL_SECONDS, remaining)):
            return True


# Stories this process is currently working on (download or clip stage), so
# recover_interrupted() never re-queues a job another thread just picked up and
# Stop can cancel the job that would otherwise keep the thread alive.
_active_lock = threading.Lock()
_active_jobs: dict[tuple[str, str], dict[str, Any]] = {}


def _active_key(ctx: PipelineContext, story: str) -> tuple[str, str]:
    return (str(ctx.paths.data), str(story))


def _mark_active(ctx: PipelineContext, story: str, active: bool, stage: str = "all") -> None:
    key = _active_key(ctx, story)
    with _active_lock:
        if active:
            _active_jobs[key] = {"settings": ctx.settings, "stage": stage}
        else:
            _active_jobs.pop(key, None)


def _cancel_active_jobs(stage: str | None = None) -> list[str]:
    """Cancel jobs a stopping stage is working on so the thread can exit now."""

    with _active_lock:
        entries = [(key, dict(meta)) for key, meta in _active_jobs.items()]
    cancelled: list[str] = []
    for (_data_dir, story), meta in entries:
        active_stage = str(meta.get("stage") or "all")
        if stage and active_stage not in {stage, "all"}:
            continue
        try:
            ctx = PipelineContext(meta.get("settings"))
            if ctx.store.get(story) is None:
                continue
            ctx.store.update(
                story,
                cancel_requested=True,
                pause_requested=False,
                message="Cancelling...",
            )
            cancelled.append(story)
        except Exception:  # noqa: BLE001 - stopping must never raise
            pass
    return cancelled


def _join_stopped(thread: threading.Thread | None) -> None:
    """Give a stopping thread a moment to exit so the UI reports idle at once."""

    if thread is None:
        return
    try:
        thread.join(_STOP_JOIN_SECONDS)
    except Exception:  # noqa: BLE001 - mocks / unusual thread implementations
        pass


def _is_active(ctx: PipelineContext, story: str) -> bool:
    with _active_lock:
        return _active_key(ctx, story) in _active_jobs


# A job is ready for the clip worker in any of these states.  ``downloaded``
# means the archive exists and nobody has started OpenShorts yet; the others
# are resumable stages (OpenShorts keeps its job id when possible).
CLIP_STATUSES = (
    "downloaded",
    "submitting",
    "clipping",
    "fetching_clips",
    "publishing",
)
DOWNLOAD_STATUSES = ("queued",)

# Stage names accepted by run_job().
STAGES = ("all", "download", "clip")

# A pause request interrupts active work at the next checkpoint; a job that is
# still waiting for a worker can be parked immediately.
PAUSABLE_STATUSES = {
    "downloading",
    "submitting",
    "clipping",
    "fetching_clips",
    "publishing",
}
PARKED_STATUSES = {"queued", "downloaded"}


# --------------------------------------------------------------------------- #
# Submission
# --------------------------------------------------------------------------- #

def add_job(
    url: str,
    *,
    settings: dict[str, Any] | None = None,
    target_clips: int | None = None,
    clip_min_seconds: float | None = None,
    clip_max_seconds: float | None = None,
    auto_upload: bool = False,
    account_id: str | None = None,
) -> dict[str, Any]:
    url = (url or "").strip()
    if not url:
        raise ValueError("A source URL is required.")
    if not store.is_probably_supported(url):
        raise ValueError(
            "Only YouTube and Kick URLs are supported "
            "(youtube.com/youtu.be, kick.com)."
        )
    if account_id or not settings:
        settings = dict(settings or cfg.load_settings())
        try:
            accounts.apply_to_settings(settings, account_id)
        except ValueError:
            raise
        except Exception:
            pass
    ctx = PipelineContext(settings)
    job = ctx.store.create(
        url,
        target_clips=target_clips,
        clip_min_seconds=clip_min_seconds,
        clip_max_seconds=clip_max_seconds,
        auto_upload=auto_upload,
        account_id=account_id or settings.get("account_id"),
    )
    ctx.store.append_log(job["story"], f"Queued {job['platform']} source: {url}")
    return job


def enqueue_many(
    urls: list[str],
    *,
    settings: dict[str, Any] | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for raw in urls:
        url = raw.strip()
        if not url or url.startswith("#"):
            continue
        try:
            jobs.append(add_job(url, settings=settings, **kwargs))
        except ValueError as exc:
            print(f"Skipping {url}: {exc}")
    return jobs


def next_queued(ctx: PipelineContext) -> dict[str, Any] | None:
    for job in reversed(ctx.store.all()):
        if str(job.get("status")) == "queued":
            return job
    return None


def next_clippable(
    ctx: PipelineContext, *, include_resumable: bool = True
) -> dict[str, Any] | None:
    """Oldest job whose archive is downloaded and still needs clipping.

    ``include_resumable=False`` is what the live workers use: a job left in
    ``clipping``/``fetching_clips`` belongs to another process (this process
    only sets those while it is inside ``run_job``), so picking it would just
    block on ``pipeline.lock`` for hours.  ``recover_interrupted`` turns
    abandoned runs back into ``downloaded`` once their heartbeat goes stale.
    """

    for job in reversed(ctx.store.all()):
        status = str(job.get("status"))
        if status == "downloaded" or (include_resumable and status in CLIP_STATUSES):
            return job
    return None


# --------------------------------------------------------------------------- #
# Single job
# --------------------------------------------------------------------------- #

def resolve_ingest_mode(settings: dict[str, Any]) -> str:
    """``file`` (local archive), ``url``, or ``auto`` (file, then url)."""

    mode = str(settings.get("openshorts_input") or "file").strip().lower()
    return mode if mode in {"url", "file", "auto"} else "file"


def submit_to_openshorts(
    client: Any,
    *,
    source: Path,
    url: str,
    options: dict[str, Any],
    settings: dict[str, Any],
    paths: cfg.Paths,
    emit: LogFn,
    mode: str | None = None,
) -> str:
    """Hand the source to OpenShorts, preferring our own archive.

    Uploading the archive avoids a second yt-dlp pass (which is slow and, for
    many YouTube lives, dies with ``HTTP Error 403``).  ``auto`` keeps that
    preference and falls back to the URL when OpenShorts' upload cap rejects
    the file, so a mis-sized instance still works.
    """

    chosen = mode or resolve_ingest_mode(settings)
    if chosen == "auto":
        chosen = "file"
        emit("OpenShorts ingest auto-selected: file (local archive)")
    if chosen == "file":
        try:
            return str(client.submit_file(source, options, emit))
        except openshorts.OpenShortsTooLarge as exc:
            emit(f"{exc} Falling back to URL ingest for this job.")
    cookie_file = _youtube_cookie_file(settings, paths, emit)
    if cookie_file:
        openshorts.sync_youtube_cookies(settings, cookie_file, emit)
    return str(client.submit_url(url, options, emit))


def _youtube_cookie_file(
    settings: dict[str, Any], paths: cfg.Paths, emit: LogFn
) -> Path | None:
    """A Netscape cookie jar Clipper and OpenShorts can both use."""

    configured = str(settings.get("download_cookies") or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return candidate
        emit(f"Cookie file not found, ignoring: {candidate}")
    exported = ingest.export_cookies(settings, paths.state / "youtube_cookies.txt")
    if exported:
        emit(f"Exported browser cookies: {exported}")
    elif cfg.as_bool(settings.get("openshorts_sync_cookies"), True):
        emit(
            "No YouTube cookies available; OpenShorts will fail on "
            "age-restricted or private sources."
        )
    return exported


def run_job(
    story: str,
    *,
    settings: dict[str, Any] | None = None,
    ctx: PipelineContext | None = None,
    log: LogFn | None = None,
    on_update: Callable[[dict[str, Any]], None] | None = None,
    skip_download: bool = False,
    from_queue: bool = False,
    stage: str = "all",
) -> dict[str, Any]:
    """Run one job (or one stage of it).  Returns the final job record.

    ``stage="all"`` downloads then clips, which is what the CLI uses.  The web
    worker runs ``stage="download"`` and ``stage="clip"`` from two separate
    threads so a fresh VOD downloads while an older one is still clipping.
    """

    ctx = ctx or PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        raise KeyError(f"Unknown job {story!r}")

    def emit(message: str) -> None:
        message = str(message).rstrip()
        if not message:
            return
        ctx.store.append_log(story, message)
        if log:
            try:
                log(message)
            except Exception:
                pass

    def progress(percent: float, message: str) -> None:
        ctx.store.update(story, progress=round(float(percent), 1), message=message)
        if on_update:
            current = ctx.store.get(story)
            if current:
                try:
                    on_update(current)
                except Exception:
                    pass

    if stage not in STAGES:
        raise ValueError(f"Unknown stage {stage!r}; expected one of {STAGES}")

    stages = ("download", "clip") if stage == "all" else (stage,)
    result = ctx.store.get(story) or {}
    for current in stages:
        result = _run_stage(
            ctx,
            story,
            stage=current,
            emit=emit,
            progress=progress,
            skip_download=skip_download,
            from_queue=from_queue,
        )
        if str(result.get("status")) in {"failed", "cancelled", "paused"}:
            break
    return result


def _run_stage(
    ctx: PipelineContext,
    story: str,
    *,
    stage: str,
    emit: LogFn,
    progress: ProgressFn,
    skip_download: bool,
    from_queue: bool,
) -> dict[str, Any]:
    """Run one stage under the matching cross-process lock."""

    if stage == "download":
        lock_name = "download.lock"
        allowed = set(DOWNLOAD_STATUSES) | {"downloading"}
        runner = _download_stage
    elif stage == "clip":
        lock_name = "pipeline.lock"
        allowed = set(CLIP_STATUSES)
        runner = _clip_stage
    else:  # pragma: no cover - run_job validates the value already
        raise ValueError(f"Unknown stage {stage!r}")

    lock_path = ctx.paths.state / lock_name
    with store.file_lock(lock_path) as acquired:
        if not acquired:
            raise RuntimeError(
                "Could not lock the Clipper state folder; another worker may "
                f"be using {lock_path}."
            )
        if from_queue:
            current = ctx.store.get(story) or {}
            status = str(current.get("status") or "")
            if status not in allowed:
                # Another process advanced this job while we waited for the
                # lock, so there is nothing left to do here.
                emit(
                    f"Skipping {story}: already "
                    f"{status or 'processed'} by another worker"
                )
                return current
        if stage == "clip":
            # OpenShorts and the upload browser are single-instance resources.
            with _run_lock:
                return _guarded_run(
                    ctx,
                    story,
                    runner,
                    emit=emit,
                    progress=progress,
                    skip_download=skip_download,
                    stage=stage,
                )
        return _guarded_run(
            ctx,
            story,
            runner,
            emit=emit,
            progress=progress,
            skip_download=skip_download,
            stage=stage,
        )


def _guarded_run(
    ctx: PipelineContext,
    story: str,
    runner: Callable[..., dict[str, Any]],
    *,
    emit: LogFn,
    progress: ProgressFn,
    skip_download: bool,
    stage: str = "all",
) -> dict[str, Any]:
    """Heartbeat plus failure mapping shared by both stages."""

    _mark_active(ctx, story, True, stage)
    stop_beat = threading.Event()

    def heartbeat() -> None:
        # Long silent stages (remux, Docker wait, transcription) must not look
        # abandoned to recover_interrupted() in another process.
        while not stop_beat.wait(30.0):
            try:
                ctx.store.update(story)
            except Exception:  # noqa: BLE001 - heartbeat is best effort
                pass

    beat = threading.Thread(target=heartbeat, name="clipper-heartbeat", daemon=True)
    beat.start()
    try:
        return runner(
            ctx,
            story,
            emit=emit,
            progress=progress,
            skip_download=skip_download,
        )
    except JobPaused as exc:
        emit(f"Paused: {exc}")
        return ctx.store.update(
            story,
            status="paused",
            message="Paused by user - resume when ready",
            error="",
            pause_requested=False,
        ) or {}
    except (
        JobCancelled,
        ingest.DownloadCancelled,
        openshorts.OpenShortsCancelled,
    ) as exc:
        if ctx.store.pause_requested(story):
            # The downloader/OpenShorts poller only knows how to "cancel", so
            # a pause arrives through the same escape hatch.  Keep everything
            # already on disk and park the job instead of marking it failed.
            emit(f"Paused: {exc}")
            return ctx.store.update(
                story,
                status="paused",
                message="Paused by user - resume when ready",
                error="",
                pause_requested=False,
            ) or {}
        emit(f"Cancelled: {exc}")
        return ctx.store.update(
            story,
            status="cancelled",
            message="Cancelled",
            error=str(exc),
            cancel_requested=False,
        ) or {}
    except Exception as exc:  # noqa: BLE001 - surface a clean error in the UI
        emit(f"FAILED: {exc}")
        emit(traceback.format_exc(limit=6))
        return ctx.store.update(
            story,
            status="failed",
            message="Failed",
            error=str(exc) or exc.__class__.__name__,
        ) or {}
    finally:
        stop_beat.set()
        _mark_active(ctx, story, False)


def _download_stage(
    ctx: PipelineContext,
    story: str,
    *,
    emit: LogFn,
    progress: ProgressFn,
    skip_download: bool = False,
) -> dict[str, Any]:
    """Stage 1: archive the full VOD, then mark the job ``downloaded``."""

    settings = ctx.settings
    paths = ctx.paths
    job = ctx.store.get(story) or {}
    job_dir = paths.job_dir(story)

    def stop_requested() -> bool:
        # Downloads and the OpenShorts poller only know how to abort, so a
        # pause uses the same signal and is distinguished in _guarded_run().
        return ctx.store.cancel_requested(story) or ctx.store.pause_requested(story)

    def check() -> None:
        if ctx.store.cancel_requested(story):
            raise JobCancelled("Cancelled by user")
        if ctx.store.pause_requested(story):
            raise JobPaused("Paused by user")

    source = job_dir / store.SOURCE_NAME
    info = store.read_json(job_dir / "source.json", {}) or {}
    reused = False
    if source.is_file() and source.stat().st_size > 0:
        reused = True
        emit(f"Reusing archived source ({source.stat().st_size / (1024**3):.2f} GB).")
    else:
        check()
        ctx.store.update(
            story, status="downloading", progress=0.0, message="Downloading full VOD"
        )
        info = ingest.download(
            str(job.get("url") or ""),
            story,
            settings=settings,
            paths=paths,
            progress=progress,
            log=emit,
            should_cancel=stop_requested,
        )
        check()

    source = Path(str(info.get("source_path") or source))
    if not source.is_file():
        # yt-dlp may have reported a path that was later remuxed; fall back.
        candidate = job_dir / store.SOURCE_NAME
        if candidate.is_file():
            source = candidate
        else:
            raise RuntimeError(
                f"The full VOD archive is missing from {job_dir}. "
                "Re-run the download stage."
            )
    info["source_path"] = str(source)

    fields: dict[str, Any] = {
        "progress": 100.0,
        "message": "Full VOD already archived" if reused else "Full VOD downloaded",
        "title": info.get("title") or job.get("title") or "",
        "channel": info.get("channel") or job.get("channel") or "",
        "duration": info.get("duration") or job.get("duration") or 0.0,
        "source_path": str(source),
    }
    # Hand the job to the clip worker, but never downgrade one that is already
    # further along (e.g. a resumed clipping run).
    current = str((ctx.store.get(story) or {}).get("status") or "")
    if current in DOWNLOAD_STATUSES + ("downloading",):
        fields["status"] = "downloaded"
    return ctx.store.update(story, **fields) or {}


def _clip_stage(
    ctx: PipelineContext,
    story: str,
    *,
    emit: LogFn,
    progress: ProgressFn,
    skip_download: bool = False,
) -> dict[str, Any]:
    """Stage 2: OpenShorts -> Shorts on disk -> optional upload."""

    settings = ctx.settings
    paths = ctx.paths
    job = ctx.store.get(story) or {}
    job_dir = paths.job_dir(story)

    def stop_requested() -> bool:
        # Downloads and the OpenShorts poller only know how to abort, so a
        # pause uses the same signal and is distinguished in _guarded_run().
        return ctx.store.cancel_requested(story) or ctx.store.pause_requested(story)

    def check() -> None:
        if ctx.store.cancel_requested(story):
            raise JobCancelled("Cancelled by user")
        if ctx.store.pause_requested(story):
            raise JobPaused("Paused by user")

    info = store.read_json(job_dir / "source.json", {}) or {}
    source = Path(str(info.get("source_path") or ""))
    if not source.is_file():
        candidate = job_dir / store.SOURCE_NAME
        if candidate.is_file():
            source = candidate
        else:
            raise RuntimeError(
                f"The full VOD archive is missing from {job_dir}. "
                "Re-run the download stage."
            )
    info["source_path"] = str(source)

    title = str(info.get("title") or job.get("title") or story).strip()
    channel = str(info.get("channel") or job.get("channel") or "").strip()
    description = _source_description(info, channel)

    # ---- 2. expose it to flow's on-disk layout --------------------------
    ctx.store.update(
        story,
        status="publishing",
        progress=100.0,
        message="Preparing library folder",
        title=title,
        channel=channel,
        source_path=str(source),
        duration=info.get("duration") or 0.0,
    )
    store.publish_source(
        paths,
        story,
        source,
        title=title,
        description=description,
        source_info=info,
    )
    store.update_full_manifest(
        paths,
        story,
        url=str(job.get("url") or ""),
        title=title,
        platform=str(job.get("platform") or store.detect_platform(str(job.get("url") or ""))),
    )

    # ---- 3. ask OpenShorts for the best moments -------------------------
    check()
    client = openshorts.OpenShortsClient(settings)
    ctx.store.update(
        story, status="submitting", progress=100.0, message="Contacting OpenShorts"
    )
    emit(f"OpenShorts API: {client.base_url}")
    if not client.ensure_server(emit):
        raise RuntimeError(
            "OpenShorts is not reachable. Start it (D:/Projects/openshorts) or "
            "enable auto_start_docker in settings.json."
        )

    base_options = client.process_options(
        target_clips=job.get("target_clips"),
        clip_min_seconds=job.get("clip_min_seconds"),
        clip_max_seconds=job.get("clip_max_seconds"),
    )
    emit(f"OpenShorts options: {base_options}")

    ranges = plan_source_ranges(info, source, settings)
    chunked = len(ranges) > 1
    if chunked:
        hours = sum(end - start for start, end in ranges) / 3600
        emit(
            f"Processing the {hours:.1f}h VOD in {len(ranges)} OpenShorts runs "
            "so a single transcription stays inside the container's memory."
        )

    records = _existing_clip_records(paths, story)
    chunk_state = {
        int(item.get("index")): dict(item)
        for item in (job.get("openshorts_chunks") or [])
        if isinstance(item, dict) and item.get("index")
    }

    # Only clips belonging to a chunk that finished are trusted. Anything newer
    # came from a run that crashed mid-download and is redone from the start of
    # that chunk, so its half-numbered files must go first.
    trusted = 0
    for item in chunk_state.values():
        if item.get("status") == "done":
            trusted = max(trusted, int(item.get("clips") or 0))
    if len(records) > trusted:
        emit(
            f"Discarding {len(records) - trusted} unfinished clip(s) "
            "from the interrupted run."
        )
        for part in range(trusted + 1, len(records) + 1):
            try:
                store.short_output_path(paths, story, part).unlink()
            except OSError:
                pass
        records = records[:trusted]
    if records:
        emit(f"Keeping {len(records)} clip(s) from finished run(s).")

    for position, (start, end) in enumerate(ranges, 1):
        check()
        state = chunk_state.get(position) or {}
        # A finished chunk is only trusted while its clips are still on disk;
        # otherwise (deleted library, lost metadata) the run is redone.
        if state.get("status") == "done" and int(state.get("clips") or 0) <= len(records):
            emit(f"Chunk {position}/{len(ranges)} already finished; skipping.")
            continue
        options = dict(base_options)
        chunk_source = source
        previous_id = ""
        if chunked:
            target = _chunk_target_clips(base_options.get("target_clips"), start, end, ranges)
            if target:
                options["target_clips"] = target
            previous_id = str(state.get("job_id") or "")
            ctx.store.update(
                story,
                message=(
                    f"OpenShorts run {position}/{len(ranges)} "
                    f"({_clock(start)}-{_clock(end)})"
                ),
            )
            # Upload only this stretch: re-uploading the whole archive for
            # every chunk would cost tens of GB and has no benefit.
            chunk_source = _prepare_chunk(story, paths, source, start, end, emit)
        else:
            previous_id = str(job.get("openshorts_job_id") or "")
        job_id = _submit_or_resume(
            client,
            job=job,
            source=chunk_source,
            options=options,
            settings=settings,
            ctx=ctx,
            emit=emit,
            previous_id=previous_id,
        )

        if chunked:
            # Persist the in-flight job id so a crash resumes this run instead
            # of transcribing the same range again from zero.
            chunk_state[position] = {
                "index": position,
                "start": start,
                "end": end,
                "job_id": job_id,
                "clips": len(records),
                "status": "running",
            }
            ctx.store.update(
                story,
                openshorts_chunks=sorted(
                    chunk_state.values(), key=lambda item: item["index"]
                ),
            )

        ctx.store.update(
            story,
            status="clipping",
            openshorts_job_id=job_id,
            progress=100.0,
            message="OpenShorts is finding and rendering moments",
        )

        started = time.monotonic()

        def tick(
            current: dict[str, Any],
            elapsed: float,
            *,
            run: int = position,
            runs: int = len(ranges),
        ) -> None:
            phase = str(current.get("status") or "working")
            where = f"{run}/{runs} " if runs > 1 else ""
            ctx.store.update(
                story,
                message=f"OpenShorts {where}{phase} ({elapsed / 60:.0f} min)",
                openshorts_phase=phase,
            )

        result = client.wait(
            job_id,
            on_log=emit,
            on_tick=tick,
            should_cancel=stop_requested,
        )
        emit(f"OpenShorts finished in {(time.monotonic() - started) / 60:.1f} min.")

        clips = openshorts.sort_clips(openshorts.OpenShortsClient.clips(result))
        if not clips:
            if chunked:
                emit(
                    f"No clips from chunk {position}/{len(ranges)}; "
                    "continuing with the rest of the VOD."
                )
                chunk_state[position] = {
                    "index": position,
                    "start": start,
                    "end": end,
                    "job_id": job_id,
                    "clips": 0,
                    "status": "done",
                }
                ctx.store.update(
                    story, openshorts_chunks=sorted(chunk_state.values(), key=lambda i: i["index"])
                )
                _discard_chunk(chunk_source, emit)
                continue
            raise RuntimeError(
                "OpenShorts returned no clips. The VOD may be too short, silent, or "
                "the AI could not find moments. Check its logs."
            )

        # ---- 4. download clips into flow's naming scheme ----------------
        ctx.store.update(
            story,
            status="fetching_clips",
            progress=0.0,
            message=f"Downloading {len(clips)} clips",
        )
        records.extend(
            _download_clips(
                client,
                clips,
                paths=paths,
                story=story,
                title=title,
                job_id=job_id,
                offset=len(records),
                progress=progress,
                emit=emit,
                check=check,
                chunk=(position, len(ranges)) if chunked else None,
                time_offset=start if chunked else 0.0,
            )
        )
        _write_clip_manifest(paths, story, title, records)
        if chunked:
            _discard_chunk(chunk_source, emit)
        chunk_state[position] = {
            "index": position,
            "start": start,
            "end": end,
            "job_id": job_id,
            "clips": len(records),
            "status": "done",
        }
        ctx.store.update(
            story,
            clip_count=len(records),
            clips=[_clip_summary(record) for record in records],
            openshorts_chunks=sorted(chunk_state.values(), key=lambda i: i["index"]),
        )

    if not records:
        raise RuntimeError(
            "OpenShorts returned no clips for the whole VOD. Check its logs."
        )

    _write_clip_manifest(paths, story, title, records)
    # Chunks are per-run scratch; leaving them would quietly hold GBs.
    shutil.rmtree(paths.job_dir(story) / "chunks", ignore_errors=True)
    progress(100.0, f"{len(records)} clips ready")
    ctx.store.update(
        story,
        status="ready",
        progress=100.0,
        message=f"{len(records)} Shorts ready",
        clips=[_clip_summary(record) for record in records],
        clip_count=len(records),
    )
    emit(f"Published {len(records)} Shorts to {paths.library / story}")

    # ---- 5. optional immediate upload -----------------------------------
    if (ctx.store.get(story) or {}).get("auto_upload"):
        check()
        run_upload_stage(ctx, story, emit=emit, progress=progress)

    return ctx.store.get(story) or {}


def _clock(seconds: float) -> str:
    total = int(max(0.0, seconds))
    return f"{total // 3600}:{total % 3600 // 60:02d}"


def _prepare_chunk(
    story: str,
    paths: cfg.Paths,
    source: Path,
    start: float,
    end: float,
    emit: LogFn,
) -> Path:
    """Stream-copy one source range so only that stretch is uploaded."""

    folder = paths.job_dir(story) / "chunks"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{int(start):06d}-{int(end):06d}.mp4"
    if target.is_file() and target.stat().st_size > 0:
        emit(f"Reusing prepared chunk {_clock(start)}-{_clock(end)}.")
        return target
    length = max(1.0, end - start)
    # Keep the .mp4 suffix on the temporary name: ffmpeg picks the muxer from
    # the extension, and "foo.mp4.part" has no format it recognises.
    partial = target.with_name(target.stem + ".part" + target.suffix)
    try:
        partial.unlink()
    except OSError:
        pass
    emit(f"Cutting {_clock(start)}-{_clock(end)} from the archive ...")
    command = [
        store.ffmpeg_exe(),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        # Fast seek: lands on the keyframe at/before the range, which is fine
        # for clipping and avoids decoding hours of video.
        "-ss",
        f"{start:.3f}",
        "-i",
        str(source),
        "-t",
        f"{length:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",
        str(partial),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not cut the source range: {exc}") from exc
    if result.returncode != 0 or not partial.is_file() or partial.stat().st_size <= 0:
        detail = " | ".join((result.stderr or "").strip().splitlines()[-3:])
        raise RuntimeError(f"Could not cut the source range: {detail or 'ffmpeg failed'}")
    os.replace(partial, target)
    return target


def _discard_chunk(path: Path, emit: LogFn) -> None:
    """Delete a prepared chunk; it is cheap to regenerate on a retry."""

    for candidate in (path, path.with_name(path.stem + ".part" + path.suffix)):
        try:
            if candidate.is_file():
                candidate.unlink()
                emit(f"Removed prepared chunk {candidate.name}.")
        except OSError as exc:
            emit(f"Could not remove chunk {candidate.name}: {exc}")


def _source_duration(info: dict[str, Any], source: Path) -> float:
    """VOD length in seconds, from metadata or the container itself."""

    try:
        duration = float(info.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        duration = store.probe_duration(source)
    return duration if duration > 0 else 0.0


def plan_source_ranges(
    info: dict[str, Any],
    source: Path,
    settings: dict[str, Any],
) -> list[tuple[float, float]]:
    """Split a VOD into OpenShorts-sized ``(start, end)`` second ranges.

    One transcription of a multi-hour stream peaks past the Docker VM's
    memory, so long archives are processed in even chunks.  A short VOD stays
    a single range (and is submitted without any range fields at all).
    """

    duration = _source_duration(info, source)
    minutes = cfg.as_float(settings.get("openshorts_chunk_minutes"), 90.0)
    chunk_seconds = max(600.0, minutes * 60.0)
    if duration <= chunk_seconds:
        return [(0.0, duration)]
    count = max(1, int(math.ceil(duration / chunk_seconds)))
    size = duration / count
    ranges: list[tuple[float, float]] = []
    for index in range(count):
        start = round(index * size, 3)
        end = duration if index == count - 1 else round((index + 1) * size, 3)
        ranges.append((start, end))
    return ranges


def _chunk_target_clips(
    total: Any,
    start: float,
    end: float,
    ranges: list[tuple[float, float]],
) -> int | None:
    """Give each range its share of the job's target clips (never below 1)."""

    try:
        total_clips = int(total or 0)
    except (TypeError, ValueError):
        total_clips = 0
    if total_clips <= 0:
        return None
    whole = sum(max(0.0, stop - begin) for begin, stop in ranges)
    if whole <= 0:
        return None
    share = max(0.0, end - start) / whole * total_clips
    return max(1, min(15, int(round(share))))


def _submit_or_resume(
    client: Any,
    *,
    job: dict[str, Any],
    source: Path,
    options: dict[str, Any],
    settings: dict[str, Any],
    ctx: PipelineContext,
    emit: LogFn,
    previous_id: str,
) -> str:
    """Reuse a still-running OpenShorts job, else submit a fresh one."""

    previous_id = str(previous_id or "").strip()
    if previous_id:
        try:
            code, state = client.status(previous_id)
        except Exception as exc:  # noqa: BLE001 - fall back to a fresh submit
            emit(f"Could not check OpenShorts job {previous_id}: {exc}")
            code, state = 0, None
        phase = (
            str(state.get("status") or "").lower() if isinstance(state, dict) else ""
        )
        if code == 200 and isinstance(state, dict) and phase not in openshorts.FAILED:
            emit(f"Resuming OpenShorts job {previous_id} ({phase or 'working'})")
            return previous_id
        if code == 404:
            emit(f"OpenShorts forgot job {previous_id}; submitting again.")
        elif code == 200:
            emit(
                f"OpenShorts job {previous_id} ended as {phase or 'failed'}; "
                "submitting again."
            )
    return submit_to_openshorts(
        client,
        source=source,
        url=str(job.get("url") or ""),
        options=options,
        settings=settings,
        paths=ctx.paths,
        emit=emit,
    )


def _download_clips(
    client: Any,
    clips: list[dict[str, Any]],
    *,
    paths: cfg.Paths,
    story: str,
    title: str,
    job_id: str,
    offset: int,
    progress: ProgressFn,
    emit: LogFn,
    check: Callable[[], None],
    chunk: tuple[int, int] | None = None,
    time_offset: float = 0.0,
) -> list[dict[str, Any]]:
    """Download one run's clips, numbering them after ``offset``.

    A failed download is skipped and the remaining clips are renumbered so
    ``part_1..part_N`` stay contiguous across every run of a chunked VOD.
    ``time_offset`` shifts each clip's source timestamps back onto the whole
    VOD (a pre-cut chunk starts at the range, not at zero).
    """

    folder = paths.library / story / store.SHORTS_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    incoming: list[tuple[dict[str, Any], Path]] = []
    failures: list[str] = []
    for index, clip in enumerate(clips, 1):
        check()
        label = _clip_label(clip, index)
        where = f" (run {chunk[0]}/{chunk[1]})" if chunk else ""
        progress(
            (index - 1) / len(clips) * 100.0,
            f"Downloading clip {index}/{len(clips)}{where}: {label}",
        )
        temp = folder / f"{story}_short_{offset + index:02d}.incoming.mp4"
        try:
            client.download_clip(clip, temp)
            incoming.append((clip, temp))
        except openshorts.OpenShortsError as exc:
            failures.append(f"clip {index}: {exc}")
            emit(f"Skipping clip {index}: {exc}")
            try:
                temp.unlink()
            except OSError:
                pass

    if not incoming:
        raise RuntimeError(
            "No clips could be downloaded from OpenShorts. " + " | ".join(failures[:3])
        )

    final_paths: list[Path] = []
    for position, (_clip, temp) in enumerate(incoming, 1):
        final = store.short_output_path(paths, story, offset + position)
        try:
            if temp != final:
                if final.exists():
                    final.unlink()
                store.replace_file(temp, final)
            final_paths.append(final)
        except OSError as exc:
            emit(f"Could not renumber {temp.name}: {exc}")
            final_paths.append(temp)

    records = openshorts.build_clip_records(
        [clip for clip, _temp in incoming],
        paths=paths,
        story=story,
        default_title=title,
        job_id=job_id,
        already_downloaded={
            position: path for position, path in enumerate(final_paths, 1)
        },
        offset=offset,
    )
    if time_offset:
        for record in records:
            for key in ("start", "end"):
                try:
                    record[key] = float(record[key]) + time_offset
                except (TypeError, ValueError):
                    pass
    if failures:
        emit(f"{len(failures)} clip download(s) failed and were skipped.")
    progress(100.0, f"{len(records)} clips downloaded")
    return records


def _existing_clip_records(paths: cfg.Paths, story: str) -> list[dict[str, Any]]:
    """Clips an interrupted run already put on disk (1..N, contiguous)."""

    files = store.existing_clip_paths(paths, story)
    parts = sorted(files)
    if not parts or parts != list(range(1, len(parts) + 1)):
        return []
    data = store.load_clip_metadata(paths, story) or {}
    by_part = {
        int(item.get("part") or 0): item
        for item in (data.get("clips") or [])
        if isinstance(item, dict)
    }
    records: list[dict[str, Any]] = []
    for part in parts:
        record = dict(by_part.get(part) or {})
        record["part"] = part
        record["path"] = str(files[part])
        records.append(record)
    return records


def _write_clip_manifest(
    paths: cfg.Paths,
    story: str,
    title: str,
    records: list[dict[str, Any]],
) -> None:
    store.write_clip_metadata(
        paths,
        story,
        video=paths.library / story / "video" / "final_video.mp4",
        title=title,
        clips=records,
    )


def _clip_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "part": record.get("part"),
        "path": record.get("path"),
        "title": record.get("title") or "",
        "hook": record.get("hook") or "",
        "score": record.get("score"),
        "start": record.get("start"),
        "end": record.get("end"),
    }


def _source_description(info: dict[str, Any], channel: str) -> str:
    url = str(info.get("webpage_url") or info.get("url") or "").strip()
    description = str(info.get("description") or "").strip()
    parts = []
    if channel:
        parts.append(f"Source: {channel}")
    if url:
        parts.append(f"Original VOD: {url}")
    if description:
        parts.append(description[:1500])
    return "\n\n".join(parts)


def _clip_label(clip: dict[str, Any], index: int) -> str:
    for key in ("video_title_for_youtube_short", "viral_hook_text", "title"):
        value = str(clip.get(key) or "").strip()
        if value:
            return value[:70]
    return f"clip {index}"


# --------------------------------------------------------------------------- #
# Upload stage
# --------------------------------------------------------------------------- #

def _settings_for_job(
    ctx: PipelineContext, job: dict[str, Any] | None
) -> tuple[dict[str, Any], str]:
    """Return settings + account id for a job's upload (legacy jobs stay valid)."""

    job = job or {}
    account_id = str(job.get("account_id") or ctx.settings.get("account_id") or "")
    settings = dict(ctx.settings)
    if account_id:
        try:
            accounts.apply_to_settings(settings, account_id)
        except ValueError:
            # A job may outlive a registry entry: keep its own stored settings.
            account_id = ""
            settings["account_id"] = ""
        except Exception:
            pass
    return settings, account_id


def run_upload_stage(
    ctx: PipelineContext,
    story: str,
    *,
    emit: LogFn,
    progress: ProgressFn | None = None,
) -> dict[str, Any]:
    ctx.store.update(
        story, status="uploading", progress=0.0, message="Scheduling uploads"
    )
    settings, account_id = _settings_for_job(ctx, ctx.store.get(story))
    summary = upload.run_uploads(settings, log=emit, account_id=account_id)
    if progress:
        progress(100.0, "Upload scheduling finished")
    if summary.get("error"):
        ctx.store.update(
            story,
            status="ready",
            message="Clips ready; upload failed",
            upload=summary,
            upload_error=summary["error"],
        )
    else:
        ctx.store.update(
            story,
            status="done",
            progress=100.0,
            message="Clips ready and scheduled",
            upload=summary,
            upload_error="",
        )
    return summary


def upload_story(
    story: str,
    *,
    settings: dict[str, Any] | None = None,
    platforms: Any = None,
    dry_run: bool | None = None,
    shorts_per_day: int | None = None,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Upload one finished story only."""

    ctx = PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        raise KeyError(f"Unknown job {story!r}")
    settings, account_id = _settings_for_job(ctx, job)

    def emit(message: str) -> None:
        ctx.store.append_log(story, message)
        if log:
            try:
                log(message)
            except Exception:
                pass

    def progress(percent: float, message: str) -> None:
        ctx.store.update(story, progress=percent, message=message)

    with _run_lock:
        summary = upload.run_uploads(
            settings,
            platforms=platforms,
            dry_run=dry_run,
            shorts_per_day=shorts_per_day,
            stories=[story],
            log=emit,
            account_id=account_id,
        )
    if not summary.get("error"):
        ctx.store.update(story, upload=summary, upload_error="")
    else:
        ctx.store.update(story, upload=summary, upload_error=summary["error"])
    progress(100.0, "Upload scheduling finished")
    return summary


# --------------------------------------------------------------------------- #
# Queue worker
# --------------------------------------------------------------------------- #

TRANSIENT_STATUSES = {
    "downloading",
    "submitting",
    "clipping",
    "fetching_clips",
    "publishing",
}


def recover_interrupted(
    settings: dict[str, Any] | None = None,
    *,
    stale_seconds: float | None = 120.0,
    log: LogFn | None = None,
) -> list[str]:
    """Re-queue jobs a previous process left mid-run.

    A crash, Ctrl-C or PC restart leaves jobs in ``downloading``/``clipping``
    and the workers only pick ``queued``/``downloaded`` ones, so they would
    hang forever.  Jobs whose ``updated_at`` is fresh are normally left alone
    (another process or thread may be running them); pass
    ``stale_seconds=None`` at startup, where the caller has verified that no
    stage lock is held, so even a job interrupted a second ago is recovered.
    Interrupted uploads are parked in ``ready`` instead of re-cutting the clips.

    ``downloaded`` is deliberately not recovered: it simply means the archive
    is ready and the job is waiting for the clip worker, which can take hours
    while another VOD is being clipped.  ``paused`` is never recovered either;
    only ``resume`` puts it back in the queue.
    """

    ctx = PipelineContext(settings)
    recovered: list[str] = []
    now = time.time()
    for job in ctx.store.all():
        status = str(job.get("status") or "")
        if status not in TRANSIENT_STATUSES and status != "uploading":
            continue
        story = str(job.get("story") or job.get("id") or "")
        if story and _is_active(ctx, story):
            continue
        try:
            stamp = datetime.fromisoformat(str(job.get("updated_at"))).timestamp()
        except (TypeError, ValueError):
            stamp = 0.0
        if stale_seconds is not None and now - stamp < stale_seconds:
            continue
        if not story:
            continue
        if job.get("pause_requested") and status != "uploading":
            # The pause arrived just before the crash/restart, so honour it
            # instead of re-queuing work the user deliberately stopped.
            ctx.store.update(
                story,
                status="paused",
                message="Paused by user - resume when ready",
                error="",
                cancel_requested=False,
                pause_requested=False,
            )
            recovered.append(story)
            if log:
                log(f"Parked {story} (pause was requested before the restart)")
            continue
        if status == "uploading":
            ctx.store.update(
                story,
                status="ready",
                message="Clips ready; upload was interrupted, schedule again",
            )
        else:
            # The clip stage only starts once the archive is complete, so an
            # interrupted clip run can go straight back to the clip worker
            # (its chunk state resumes OpenShorts) without another download.
            source = ctx.paths.job_dir(story) / store.SOURCE_NAME
            archived = status != "downloading" and source.is_file() and source.stat().st_size > 0
            ctx.store.update(
                story,
                status="downloaded" if archived else "queued",
                progress=100.0 if archived else 0.0,
                message=(
                    "Clip run interrupted; resuming"
                    if archived
                    else f"Recovered after restart (was {status})"
                ),
                cancel_requested=False,
            )
        recovered.append(story)
        if log:
            log(f"Recovered {story} (was {status})")
    return recovered


def _stages_idle(ctx: PipelineContext) -> bool:
    """True when no worker holds a stage lock, so nothing is mid-run.

    Called only at startup: if both locks can be taken there is no crashed
    job left running anywhere, and freshness checks can be skipped entirely.
    """

    for name in ("download.lock", "pipeline.lock"):
        with store.file_lock(ctx.paths.state / name, timeout=0) as acquired:
            if not acquired:
                return False
    return True


def next_work(ctx: PipelineContext) -> dict[str, Any] | None:
    """Oldest job that needs either a download or a clip (CLI batches)."""

    for job in reversed(ctx.store.all()):
        status = str(job.get("status"))
        if status in DOWNLOAD_STATUSES or status in CLIP_STATUSES:
            return job
    return None


def run_queue(
    *,
    settings: dict[str, Any] | None = None,
    limit: int = 0,
    log: LogFn | None = None,
    stop_when_empty: bool = True,
    poll_seconds: float = 5.0,
) -> list[str]:
    """Process pending jobs oldest-first, downloading and clipping at once.

    The CLI used to walk the queue serially (download, clip, download, ...),
    which meant a two-hour VOD could sit unused on disk while the downloader
    waited for OpenShorts.  Two threads mirror the web worker: one owns the
    ``queued`` -> ``downloaded`` transition, the other clips whatever archive
    is already on disk.  Returns the stories that were worked on.
    """

    ctx = PipelineContext(settings)
    recover_interrupted(
        settings,
        stale_seconds=None if _stages_idle(ctx) else 120.0,
        log=log,
    )

    done: list[str] = []
    started: set[str] = set()
    guard = threading.Lock()
    stop = threading.Event()
    downloader_finished = threading.Event()

    def slot(story: str) -> bool:
        """Reserve one ``--limit`` slot; a job counts once, not per stage."""

        with guard:
            if story in started:
                return True
            if limit and len(started) >= limit:
                return False
            started.add(story)
            return True

    def limit_reached() -> bool:
        with guard:
            return bool(limit and len(started) >= limit)

    def download_loop() -> None:
        try:
            while not stop.is_set() and not limit_reached():
                try:
                    job = ctx.store.claim_next(
                        DOWNLOAD_STATUSES,
                        to_status="downloading",
                        progress=0.0,
                        message="Downloading full VOD",
                    )
                    if job is None:
                        return
                    story = str(job["story"])
                    if not slot(story):
                        # The limit filled up while we were claiming; park it.
                        ctx.store.update(
                            story, status="queued", message="Waiting in the queue"
                        )
                        return
                    if log:
                        log(f"Downloader picked up {story}")
                    run_job(story, ctx=ctx, log=log, stage="download")
                except Exception as exc:  # noqa: BLE001 - keep the worker alive
                    if log:
                        log(f"Downloader error: {exc}")
                    time.sleep(max(2.0, poll_seconds))
        finally:
            downloader_finished.set()

    def clip_loop() -> None:
        # Keep draining archives the downloader already reserved: --limit stops
        # new jobs from starting, not the clip stage of a started job.
        while not stop.is_set():
            job = next_clippable(ctx, include_resumable=False)
            if job is None:
                # A download may be about to finish; only give up once the
                # downloader thread is done and no archive is left.
                if downloader_finished.is_set() or not stop_when_empty:
                    return
                time.sleep(max(0.5, min(5.0, poll_seconds)))
                continue
            story = str(job["story"])
            if not slot(story):
                return
            try:
                if log:
                    log(f"Clip worker picked up {story}")
                run_job(story, ctx=ctx, log=log, from_queue=True, stage="clip")
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                if log:
                    log(f"Clip worker error: {exc}")
                time.sleep(max(0.5, poll_seconds))
                continue
            with guard:
                if story not in done:
                    done.append(story)

    downloader = threading.Thread(
        target=download_loop, name="clipper-run-downloader", daemon=True
    )
    clipper = threading.Thread(
        target=clip_loop, name="clipper-run-clipper", daemon=True
    )
    downloader.start()
    clipper.start()
    try:
        downloader.join()
        clipper.join()
    except KeyboardInterrupt:
        stop.set()
        raise
    return done


def start_downloader(
    *,
    settings: dict[str, Any] | None = None,
    poll_seconds: float = 15.0,
    log: LogFn | None = None,
) -> bool:
    """Start only the VOD download stage.  Returns False if already running."""

    global _downloader_thread
    with _worker_lock:
        if downloader_alive():
            return False
        ctx = PipelineContext(settings)
        recover_interrupted(
            settings,
            stale_seconds=None if _stages_idle(ctx) else 120.0,
            log=log,
        )
        _downloader_stop.clear()

        def download_loop() -> None:
            while not _downloader_stop.is_set():
                try:
                    recover_interrupted(ctx.settings)
                    # Atomic claim: only one thread/process can take a queued
                    # job, so two workers never write the same .part file.
                    job = ctx.store.claim_next(
                        DOWNLOAD_STATUSES,
                        to_status="downloading",
                        progress=0.0,
                        message="Downloading full VOD",
                    )
                    if job is not None:
                        story = str(job["story"])
                        if log:
                            log(f"Downloader picked up {story}")
                        run_job(story, ctx=ctx, log=log, stage="download")
                        continue
                except Exception as exc:  # noqa: BLE001 - keep the worker alive
                    if log:
                        log(f"Downloader error: {exc}")
                if _wait_or_stop(_downloader_stop, poll_seconds):
                    break

        _downloader_thread = threading.Thread(
            target=download_loop, name="clipper-downloader", daemon=True
        )
        _downloader_thread.start()
        return True


def start_clip_worker(
    *,
    settings: dict[str, Any] | None = None,
    poll_seconds: float = 15.0,
    log: LogFn | None = None,
) -> bool:
    """Start only the OpenShorts/clip stage.  Returns False if already running."""

    global _worker_thread
    with _worker_lock:
        if worker_alive():
            return False
        ctx = PipelineContext(settings)
        recover_interrupted(
            settings,
            stale_seconds=None if _stages_idle(ctx) else 120.0,
            log=log,
        )
        _worker_stop.clear()

        def clip_loop() -> None:
            while not _worker_stop.is_set():
                try:
                    recover_interrupted(ctx.settings)
                    job = next_clippable(ctx, include_resumable=False)
                    if job is not None:
                        story = str(job["story"])
                        if log:
                            log(f"Clip worker picked up {story}")
                        run_job(
                            story,
                            ctx=ctx,
                            log=log,
                            from_queue=True,
                            stage="clip",
                        )
                        continue
                except Exception as exc:  # noqa: BLE001 - keep the worker alive
                    if log:
                        log(f"Worker error: {exc}")
                if _wait_or_stop(_worker_stop, poll_seconds):
                    break

        _worker_thread = threading.Thread(
            target=clip_loop, name="clipper-worker", daemon=True
        )
        _worker_thread.start()
        return True


def start_worker(
    *,
    settings: dict[str, Any] | None = None,
    poll_seconds: float = 15.0,
    log: LogFn | None = None,
) -> bool:
    """Start every Clipper stage at once (used by ``--auto-worker``)."""

    started = {
        "downloader": start_downloader(settings=settings, poll_seconds=poll_seconds, log=log),
        "clip": start_clip_worker(settings=settings, poll_seconds=poll_seconds, log=log),
        "upload_scheduler": start_scheduler(settings=settings, log=log),
    }
    # The daily scout queues work for these same two threads.  Import lazily:
    # scout imports pipeline for enqueue_many.
    try:
        import scout

        started["scout_scheduler"] = scout.start_scheduler(settings, log=log)
    except Exception as exc:  # noqa: BLE001 - never break the web worker
        if log:
            log(f"Scout scheduler error: {exc}")
        started["scout_scheduler"] = False
    return any(started.values())


def worker_alive() -> bool:
    return bool(_worker_thread is not None and _worker_thread.is_alive())


def downloader_alive() -> bool:
    return bool(_downloader_thread is not None and _downloader_thread.is_alive())


def worker_stopping() -> bool:
    return worker_alive() and _worker_stop.is_set()


def downloader_stopping() -> bool:
    return downloader_alive() and _downloader_stop.is_set()


def stop_clip_worker(log: LogFn | None = None) -> bool:
    """Stop the clip stage now, cancelling the job it is working on."""

    if not worker_alive():
        return False
    thread = _worker_thread
    _worker_stop.set()
    cancelled = _cancel_active_jobs("clip")
    _join_stopped(thread)
    if log:
        log(
            "Clip worker stopped"
            + (f"; cancelled {', '.join(cancelled)}" if cancelled else "")
        )
    return True


def stop_downloader(log: LogFn | None = None) -> bool:
    """Stop the download stage now, cancelling the job it is working on."""

    if not downloader_alive():
        return False
    thread = _downloader_thread
    _downloader_stop.set()
    cancelled = _cancel_active_jobs("download")
    _join_stopped(thread)
    if log:
        log(
            "Downloader stopped"
            + (f"; cancelled {', '.join(cancelled)}" if cancelled else "")
        )
    return True


def parse_clock(value: Any, default: tuple[int, int] = (9, 30)) -> tuple[int, int]:
    """Parse ``HH:MM`` tolerantly, falling back to ``default``."""

    text = str(value or "").strip()
    try:
        hours, minutes = (int(part) for part in text.split(":", 1))
    except (TypeError, ValueError):
        return default
    if 0 <= hours <= 23 and 0 <= minutes <= 59:
        return hours, minutes
    return default


def upload_due(
    now: datetime, at: tuple[int, int], state: dict[str, Any] | None
) -> bool:
    """True when today's upload plan still has to run.

    A window missed while the PC slept is caught up on the next check instead
    of skipping the day, and a failed attempt is retried after an hour rather
    than hammering flow every minute.
    """

    state = state or {}
    today = now.strftime("%Y-%m-%d")
    if str(state.get("last_run") or "") == today:
        if not state.get("error"):
            return False
        try:
            ran = datetime.fromisoformat(str(state.get("ran_at") or ""))
        except ValueError:
            return True
        retry = float(state.get("retry_seconds") or 3600.0)
        return (now - ran).total_seconds() >= retry
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    return now >= target


def _write_upload_schedule(
    state_dir: Path, at: tuple[int, int], settings: dict[str, Any], summary: dict[str, Any]
) -> None:
    store.write_json(
        state_dir / "upload_schedule.json",
        {
            "last_run": datetime.now().strftime("%Y-%m-%d"),
            "ran_at": datetime.now().isoformat(timespec="seconds"),
            "at": f"{at[0]:02d}:{at[1]:02d}",
            "retry_seconds": max(
                60.0,
                cfg.as_float(settings.get("schedule_upload_retry_minutes"), 60.0)
                * 60.0,
            ),
            "stories": summary.get("stories") or [],
            "error": summary.get("error") or "",
        },
    )


def scheduled_accounts() -> list[dict[str, Any]]:
    """Enabled Clipper accounts this process may schedule uploads for.

    A brand's YouTube and TikTok registry rows share one data folder and one
    finished-shorts queue.  Running both rows would schedule the same clips
    twice, so only one account per brand is returned.  A pinned process always
    uses its own account; an unpinned CLI run gets one account per brand.
    """

    try:
        configured = [a for a in accounts.list_accounts("clipper") if a.get("enabled")]
    except Exception:
        configured = []
    pinned = str(os.environ.get("CLIPPER_ACCOUNT_ID") or "").strip()
    if pinned:
        for account in configured:
            if str(account.get("id") or "") == pinned:
                return [account]
        try:
            pinned_brand = str((accounts.get(pinned) or {}).get("brand") or "")
        except Exception:
            pinned_brand = ""
        for account in configured:
            if pinned_brand and str(account.get("brand") or "") == pinned_brand:
                return [account]
        return []

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for account in configured:
        brand = str(account.get("brand") or account.get("id") or "")
        if brand not in seen:
            seen.add(brand)
            unique.append(account)
    return unique


def run_scheduled_uploads(
    settings: dict[str, Any] | None = None,
    *,
    log: LogFn | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run the daily upload plan for this brand's enabled accounts.

    A process launched for one brand must not schedule uploads for another
    brand, even though the shared registry contains them.  With no registry
    accounts configured this is the original single-account run.
    """

    def cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    ctx = PipelineContext(settings)
    at = parse_clock(ctx.settings.get("schedule_upload_at"))
    configured = scheduled_accounts()
    if cancelled():
        summary = {
            "stories": [],
            "message": "Upload scheduler stopped.",
            "cancelled": True,
        }
        return summary
    if not configured:
        summary = upload.run_uploads(ctx.settings, log=log, should_cancel=should_cancel)
        if log and summary.get("error"):
            log(f"Scheduled upload failed: {summary['error']}")
        _write_upload_schedule(ctx.paths.state, at, ctx.settings, summary)
        return summary

    all_stories: list[Any] = []
    errors: list[str] = []
    results: dict[str, Any] = {}
    for account in configured:
        if cancelled():
            break
        account_id = str(account.get("id") or "")
        account_settings = dict(ctx.settings)
        try:
            accounts.apply_to_settings(account_settings, account_id)
        except Exception as exc:
            errors.append(f"{account_id}: {exc}")
            continue
        account_paths = cfg.paths_for(account_settings)
        cfg.ensure_dirs(account_paths)
        try:
            summary = upload.run_uploads(
                account_settings,
                log=log,
                account_id=account_id,
                should_cancel=should_cancel,
            )
        except Exception as exc:  # keep the other accounts running
            summary = {"error": str(exc), "stories": []}
        _write_upload_schedule(account_paths.state, at, account_settings, summary)
        if summary.get("error"):
            errors.append(f"{account_id}: {summary['error']}")
            if log:
                log(f"Scheduled upload failed for {account_id}: {summary['error']}")
        all_stories.extend(summary.get("stories") or [])
        results[account_id] = summary

    aggregate = {
        "accounts": results,
        "stories": all_stories,
        "error": "; ".join(errors),
    }
    # Keep the legacy state file current so start_scheduler()'s due-check works.
    _write_upload_schedule(ctx.paths.state, at, ctx.settings, aggregate)
    return aggregate


def start_scheduler(
    settings: dict[str, Any] | None = None,
    *,
    poll_seconds: float = 300.0,
    log: LogFn | None = None,
    run_now: bool = False,
) -> bool:
    """Arm the daily upload schedule, optionally running one pass immediately.

    The dashboard always passes ``run_now=True``: pressing Start is an explicit
    request to queue eligible Shorts now, not merely to wait until the next
    configured daily slot (which may already have run and been marked done).
    """

    global _scheduler_thread, _scheduler_stop
    with _scheduler_lock:
        if scheduler_alive():
            return False
        ctx = PipelineContext(settings)
        if not cfg.as_bool(ctx.settings.get("auto_schedule_uploads"), True):
            return False
        at = parse_clock(ctx.settings.get("schedule_upload_at"))
        state_path = ctx.paths.state / "upload_schedule.json"
        # Each run gets its own stop event.  Stop can then mark this scheduler
        # idle immediately without clearing a flag still used by the old pass.
        _scheduler_stop = threading.Event()
        stop = _scheduler_stop
        _upload_force_pass.clear()
        force_first_pass = bool(run_now)

        def scheduler_loop() -> None:
            nonlocal force_first_pass
            while not stop.is_set():
                try:
                    state = store.read_json(state_path, {}) or {}
                    if (
                        force_first_pass
                        or _upload_force_pass.is_set()
                        or upload_due(datetime.now(), at, state)
                    ):
                        force_first_pass = False
                        _upload_force_pass.clear()
                        if stop.is_set():
                            break
                        # Reload settings for each daily run so changes made in
                        # the UI (for example shorts_per_day) take effect even
                        # though this scheduler thread was started earlier.
                        summary = run_scheduled_uploads(
                            None,
                            log=log,
                            should_cancel=stop.is_set,
                        )
                        if log:
                            message = str(summary.get("message") or "").lower()
                            cancelled = (
                                bool(summary.get("cancelled"))
                                or stop.is_set()
                                or "cancel" in message
                                or "stopped" in message
                            )
                            log(
                                "Daily upload scheduling cancelled"
                                if cancelled
                                else "Daily upload scheduling finished"
                            )
                except Exception as exc:  # noqa: BLE001 - keep the loop alive
                    if log:
                        log(f"Scheduler error: {exc}")
                # Sleep until the next check, but wake immediately for Run now.
                deadline = time.monotonic() + poll_seconds
                while not stop.is_set() and not _upload_force_pass.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    stop.wait(min(_STOP_POLL_SECONDS, remaining))
                if stop.is_set():
                    break

        _scheduler_thread = threading.Thread(
            target=scheduler_loop, name="clipper-scheduler", daemon=True
        )
        _scheduler_thread.start()
        return True


def scheduler_alive() -> bool:
    # A stop request is terminal for the UI, even if the daemon thread is still
    # unwinding a Studio wait in the background.
    return bool(
        _scheduler_thread is not None
        and _scheduler_thread.is_alive()
        and not _scheduler_stop.is_set()
    )


def request_upload_pass() -> bool:
    """Ask the running upload scheduler to queue eligible Shorts now.

    Returns False when the daily loop is not active, so the UI can tell the
    user that Start (rather than Run now) is needed.
    """

    if not scheduler_alive():
        return False
    _upload_force_pass.set()
    return True


def scheduler_stopping() -> bool:
    return scheduler_alive() and _scheduler_stop.is_set()


def stop_scheduler(log: LogFn | None = None) -> bool:
    """Stop the daily upload scheduler now, without waiting out its poll."""

    if not scheduler_alive():
        return False
    global _scheduler_thread
    thread = _scheduler_thread
    stop = _scheduler_stop
    stop.set()
    _upload_force_pass.clear()
    _cancel_active_jobs("upload")
    # Drop the UI reference at once: the old thread keeps its own stop event
    # and exits on its next Studio wait, while Start can safely arm a new run.
    _scheduler_thread = None
    _join_stopped(thread)
    if log:
        log("Upload scheduler stopped")
    return True


# --------------------------------------------------------------------------- #
# Actions used by the CLI / web UI
# --------------------------------------------------------------------------- #

def cancel(story: str, *, settings: dict[str, Any] | None = None) -> bool:
    ctx = PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        return False
    fields: dict[str, Any] = {
        "cancel_requested": True,
        # Cancel wins over a pending pause; otherwise the stage would stop as
        # "paused" instead of "cancelled".
        "pause_requested": False,
        "message": "Cancelling...",
    }
    if str(job.get("status")) in PARKED_STATUSES | {"paused"}:
        fields.update(status="cancelled", message="Cancelled")
    ctx.store.update(story, **fields)
    return True


def pause(story: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Ask a job to stop after its current step, keeping all finished work.

    A running download or OpenShorts run is interrupted through the same
    ``should_cancel`` hook used by cancel; ``_guarded_run`` then parks the job
    as ``paused`` instead of ``cancelled``.  Jobs that are only waiting for a
    worker are parked immediately so the worker never picks them up.
    """

    ctx = PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        raise KeyError(f"Unknown job {story!r}")
    status = str(job.get("status") or "")
    if status == "paused":
        return job
    if status in PARKED_STATUSES:
        return ctx.store.update(
            story,
            status="paused",
            pause_requested=False,
            error="",
            message="Paused by user - resume when ready",
        )
    if status not in PAUSABLE_STATUSES:
        return None
    return ctx.store.update(
        story,
        pause_requested=True,
        message="Pausing after the current step...",
    )


def resume(story: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Put a paused job back in the queue without redoing finished chunks."""

    ctx = PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        raise KeyError(f"Unknown job {story!r}")
    status = str(job.get("status") or "")
    if status != "paused":
        if job.get("pause_requested"):
            # The worker has not reached its checkpoint yet; just keep going.
            return ctx.store.update(
                story, pause_requested=False, message="Continuing..."
            ) or {}
        raise ValueError(f"{story} is not paused (status: {status or 'unknown'})")
    source = ctx.paths.job_dir(story) / store.SOURCE_NAME
    archived = source.is_file() and source.stat().st_size > 0
    return ctx.store.update(
        story,
        status="downloaded" if archived else "queued",
        progress=100.0 if archived else 0.0,
        message=(
            "Resuming the clip run from the last finished chunk"
            if archived
            else "Resuming the download"
        ),
        error="",
        cancel_requested=False,
        pause_requested=False,
    ) or {}


def redownload(story: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = PipelineContext(settings)
    job = ctx.store.get(story)
    if job is None:
        raise KeyError(f"Unknown job {story!r}")
    source = ctx.paths.job_dir(story) / store.SOURCE_NAME
    try:
        source.unlink()
    except OSError:
        pass
    # A fresh archive may have a different length/offset, so pre-cut chunks
    # from the old download must never be reused.
    for stale in (ctx.paths.job_dir(story) / "chunks").glob("*"):
        try:
            stale.unlink()
        except OSError:
            pass
    store.clear_clips(ctx.paths, story)
    return ctx.store.update(
        story,
        status="queued",
        progress=0.0,
        message="Re-queued for a fresh download",
        error="",
        clips=[],
        openshorts_job_id="",
        openshorts_chunks=[],
        openshorts_logs=[],
        cancel_requested=False,
        pause_requested=False,
    ) or {}


def retry(story: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Retry a failed job from its last finished step.

    Nothing is thrown away: the downloader resumes the ``.part`` file and the
    clip worker resumes from the last finished chunk, keeping every clip that
    already downloaded.  Use ``reclip`` to deliberately start over.
    """

    ctx = PipelineContext(settings)
    if ctx.store.get(story) is None:
        raise KeyError(f"Unknown job {story!r}")
    source = ctx.paths.job_dir(story) / store.SOURCE_NAME
    archived = source.is_file() and source.stat().st_size > 0
    return ctx.store.update(
        story,
        status="downloaded" if archived else "queued",
        progress=100.0 if archived else 0.0,
        message=(
            "Retrying the clip run from the last finished chunk"
            if archived
            else "Re-queued for a fresh download"
        ),
        error="",
        cancel_requested=False,
        pause_requested=False,
    ) or {}


def reclip(story: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep the downloaded archive but ask OpenShorts for new moments.

    This is the deliberately destructive option: existing clips and chunk
    progress are discarded so the whole VOD is analysed again.
    """

    ctx = PipelineContext(settings)
    if ctx.store.get(story) is None:
        raise KeyError(f"Unknown job {story!r}")
    source = ctx.paths.job_dir(story) / store.SOURCE_NAME
    archived = source.is_file() and source.stat().st_size > 0
    store.clear_clips(ctx.paths, story)
    return ctx.store.update(
        story,
        # A kept archive only needs the clip worker, not another download
        # pass; without one the job has to go back through the downloader.
        status="downloaded" if archived else "queued",
        progress=100.0 if archived else 0.0,
        message="Re-clipping the archived VOD" if archived
        else "Re-queued for a fresh download",
        error="",
        clips=[],
        openshorts_job_id="",
        openshorts_chunks=[],
        openshorts_logs=[],
        cancel_requested=False,
        pause_requested=False,
    ) or {}


def status_summary(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = PipelineContext(settings)
    jobs = ctx.store.all()
    counts: dict[str, int] = {}
    for job in jobs:
        status = str(job.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    summary: dict[str, Any] = {
        "jobs": jobs,
        "counts": counts,
        "worker_alive": worker_alive(),
        "downloader_alive": downloader_alive(),
        "controls": {
            "downloader": downloader_alive(),
            "downloader_stopping": downloader_stopping(),
            "clip": worker_alive(),
            "clip_stopping": worker_stopping(),
            "upload_scheduler": scheduler_alive(),
            "upload_scheduler_stopping": scheduler_stopping(),
        },
        "finished_stories": upload.finished_stories(ctx.paths),
        "free_gb": cfg.free_gb(ctx.paths.data),
        "data_dir": str(ctx.paths.data),
        "queue": sum(1 for job in jobs if str(job.get("status")) == "queued"),
        "pending": sum(
            1
            for job in jobs
            if str(job.get("status")) in set(DOWNLOAD_STATUSES) | set(CLIP_STATUSES)
        ),
    }
    try:
        import scout

        summary["controls"]["scout_scheduler"] = scout.scheduler_alive()
        summary["controls"]["scout_scheduler_stopping"] = scout.scheduler_stopping()
    except Exception:  # noqa: BLE001 - status must survive scout import errors
        summary["controls"]["scout_scheduler"] = False
        summary["controls"]["scout_scheduler_stopping"] = False
    return summary
