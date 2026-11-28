"""Download a full YouTube / Kick VOD with yt-dlp.

The download is the archive master: OpenShorts is then pointed at the original
URL (whole-VOD mode), so the file here is never re-uploaded and stays available
for re-clipping later.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import config as cfg
import store


class DownloadCancelled(RuntimeError):
    pass


class DownloadError(RuntimeError):
    pass


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_error(message: str) -> str:
    """yt-dlp can colourise errors; keep job logs readable."""

    return _ANSI_RE.sub("", message).strip()


def _cookie_copy_failure(message: str) -> bool:
    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "could not copy chrome cookie database",
            "failed to decrypt with dpapi",
            "could not find chrome cookies database",
        )
    )


_TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "remote end closed connection",
    "incompleteread",
    "temporary failure",
    "temporarily unavailable",
    "network is unreachable",
    "getaddrinfo failed",
    "name or service not known",
    "giving up after",
)


def _is_transient_error(message: str) -> bool:
    """True for network/HTTP hiccups that are worth retrying (resume-safe)."""

    lowered = message.lower()
    if "http error 5" in lowered or "http error 429" in lowered:
        return True
    return any(marker in lowered for marker in _TRANSIENT_MARKERS)


def _stale_range_error(message: str) -> bool:
    """True when a resumed ``.part`` no longer matches the source length.

    A live VOD that grew or was trimmed leaves a partial file at or past the
    remote size; yt-dlp then asks for a byte range the server cannot satisfy
    (HTTP 416).  Deleting the partials and starting over is the only fix.
    """

    lowered = message.lower()
    return "http error 416" in lowered or "range not satisfiable" in lowered


def discard_partials(target: Path) -> list[Path]:
    """Delete a broken resume state (``*.part``, ``*.ytdl``) for ``target``."""

    # ``target`` is usually yt-dlp's output template (``source.%(ext)s``), so
    # compare on the literal prefix before the placeholder.
    literal = target.name.split("%(")[0]
    prefix = literal.rstrip(".") or target.stem
    removed: list[Path] = []
    try:
        entries = list(target.parent.iterdir())
    except OSError:
        return removed
    for path in entries:
        name = path.name
        if path == target or not path.is_file() or not name.startswith(prefix):
            continue
        if ".part" not in name and not name.endswith(".ytdl"):
            continue
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            pass
    return removed


def _sign_in_hint(has_cookies: bool) -> str:
    """Explain how to unblock a video yt-dlp cannot authenticate."""

    if has_cookies:
        return (
            "\nHint: cookies were supplied but YouTube still demands a "
            "signed-in, age-verified account for this video. Sign that account "
            "in and verify its age in Chrome, refresh the jar with "
            "`clipper.py cookies`, or skip this URL."
        )
    return (
        "\nHint: this video needs a signed-in session. Set "
        "download_cookies_from_browser=auto (reuses flow's Chrome profile) or "
        "download_cookies=<cookies.txt>."
    )


def _needs_sign_in(message: str) -> bool:
    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "sign in to confirm your age",
            "confirm your age",
            "login required",
            "this video is private",
            "members-only",
            "join this channel",
        )
    )


class _Logger:
    """Route yt-dlp warnings/errors into the job message stream."""

    def __init__(self, log: Callable[[str], None] | None) -> None:
        self.log = log

    def debug(self, msg: str) -> None:  # noqa: D401 - yt-dlp protocol
        if msg.startswith("[debug] "):
            return

    def info(self, msg: str) -> None:
        return

    def warning(self, msg: str) -> None:
        if self.log and msg:
            self.log(f"yt-dlp: {clean_error(msg)}")

    def error(self, msg: str) -> None:
        if self.log and msg:
            self.log(f"yt-dlp error: {clean_error(msg)}")


def _human_bytes(value: float | int | None) -> str:
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "?"


def _human_eta(value: Any) -> str:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return "?"
    if seconds < 0:
        return "?"
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {sec:02d}s"
    return f"{sec}s"


_LANGUAGE_ALIASES = {
    "english": "en",
    "eng": "en",
    "en-us": "en",
    "en-gb": "en",
}


def download_languages(settings: dict[str, Any]) -> list[str]:
    """Audio language codes to keep (``[]`` means no preference).

    YouTube exposes every dubbed audio track as a separate yt-dlp format with
    a ``language`` field.  Without a selector yt-dlp may pick a dub that is not
    the one we want to transcribe, so Clipper asks for English by default.
    """

    # Missing key means "use the default"; an explicit blank means "no filter".
    raw = str(settings.get("download_language", "en") or "").strip().lower()
    if raw in {"", "*", "all", "any", "none", "no", "off", "disabled", "auto"}:
        return []
    codes: list[str] = []
    for item in raw.replace(";", ",").split(","):
        code = _LANGUAGE_ALIASES.get(item.strip(), item.strip())
        if code and code not in codes:
            codes.append(code)
    return codes


def _audio_selector(settings: dict[str, Any]) -> str:
    """A grouped yt-dlp audio selector preferring the configured language."""

    codes = download_languages(settings)
    if not codes:
        return "ba"
    exact = "/".join(f"ba[language={code}]" for code in codes)
    prefix = "/".join(f"ba[language^={code}]" for code in codes)
    return f"({exact}/{prefix})"


def _muxed_selector(settings: dict[str, Any]) -> str:
    """A grouped single-file selector, language-preferred when configured."""

    codes = download_languages(settings)
    if not codes:
        return "b"
    options = (
        [f"b[language={code}]" for code in codes]
        + [f"b[language^={code}]" for code in codes]
        + ["b"]
    )
    return f"({'/'.join(options)})"


def default_format(settings: dict[str, Any]) -> str:
    configured = str(settings.get("download_format") or "").strip()
    if configured:
        return configured
    height = cfg.as_int(settings.get("max_height"), 1080)
    height = max(360, min(2160, height))
    audio = _audio_selector(settings)
    muxed = _muxed_selector(settings)
    # Ask for exactly ``max_height`` (1080p by default) first, then accept
    # anything smaller.  H.264/AAC is the most reliable YouTube download and
    # the most compatible input for OpenShorts' ffmpeg pipeline.  The final
    # ``ba``/``b`` branches keep videos without language metadata working.
    return (
        f"bv*[height={height}][vcodec^=avc1]+{audio}[acodec^=mp4a]/"
        f"bv*[height={height}]+{audio}/"
        f"bv*[height<={height}][vcodec^=avc1]+{audio}[acodec^=mp4a]/"
        f"bv*[height<={height}]+{audio}/"
        f"{muxed}[height={height}]/"
        f"{muxed}[height<={height}]/"
        f"bv*+{audio}/bv*+ba/b"
    )


def fallback_format(settings: dict[str, Any]) -> str:
    """Last-resort single-file format used when a segmented download 403s."""

    height = cfg.as_int(settings.get("max_height"), 1080)
    height = max(360, min(2160, height))
    muxed = _muxed_selector(settings)
    return (
        f"{muxed}[height={height}][ext=mp4]/"
        f"{muxed}[height={height}]/"
        f"{muxed}[height<={height}][ext=mp4]/"
        f"{muxed}[height<={height}]/"
        f"{muxed}"
    )


def _format_failure(message: str) -> bool:
    """True when retrying with one muxed format could plausibly help."""

    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "http error 403",
            "requested format is not available",
            "unable to download video data",
            "fragment",
        )
    )


def js_runtimes(settings: dict[str, Any]) -> dict[str, dict[str, str]]:
    """yt-dlp JS runtimes for YouTube's challenge solver.

    yt-dlp 2025+ deprecates YouTube extraction without a JS runtime.  Deno is
    the bundled default but node is much more likely to be installed already,
    so pick whichever is on PATH.
    """

    configured = str(settings.get("ytdlp_js_runtimes") or "auto").strip().lower()
    names = (
        [item.strip() for item in configured.split(",") if item.strip()]
        if configured not in ("auto", "", "default")
        else ["deno", "node", "bun", "quickjs"]
    )
    found: dict[str, dict[str, str]] = {}
    for name in names:
        path = shutil.which(name)
        if path:
            found[name] = {"path": path}
    return found


def http_chunk_size(settings: dict[str, Any]) -> int | None:
    """Ranged-request size for YouTube downloads (``1M``, ``512K``, ``0``).

    YouTube throttles single long-lived connections hard on some ISPs (often
    to ~100 KB/s).  Splitting a DASH track into ranged chunks opens a fresh
    connection per chunk and measured 3-7x faster on a 12 Mbit/s link.
    """

    raw = str(settings.get("download_chunk_size") or "").strip().lower()
    if raw in {"", "0", "none", "off", "false"}:
        return None
    multiplier = 1
    if raw.endswith("k"):
        multiplier, raw = 1024, raw[:-1]
    elif raw.endswith("m"):
        multiplier, raw = 1024 * 1024, raw[:-1]
    elif raw.endswith("g"):
        multiplier, raw = 1024 * 1024 * 1024, raw[:-1]
    try:
        size = int(float(raw) * multiplier)
    except ValueError:
        return None
    return size if size > 0 else None


def remote_components(settings: dict[str, Any]) -> set[str]:
    """Challenge-solver components yt-dlp may fetch (``ejs:github``)."""

    raw = str(settings.get("ytdlp_remote_components") or "").replace(";", ",")
    return {item.strip() for item in raw.split(",") if item.strip()}


def export_cookies(settings: dict[str, Any], dest: Path) -> Path | None:
    """Export the configured browser cookies to a Netscape ``cookies.txt``.

    OpenShorts' container cannot read the browser profile, but it does accept
    the same cookie jar as the ``YOUTUBE_COOKIES`` env var.
    """

    source = browser_cookies(settings)
    if source is None:
        return None
    browser, profile = source
    try:
        from yt_dlp.cookies import extract_cookies_from_browser

        jar = extract_cookies_from_browser(browser, profile or None)
    except Exception:  # noqa: BLE001 - browser may be locked or unsupported
        return None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        jar.save(str(dest), ignore_discard=True, ignore_expires=True)
    except (OSError, ValueError):
        return None
    return dest if dest.is_file() and dest.stat().st_size > 0 else None


_BROWSER_ALIASES = {
    "chrome": "chrome",
    "chromium": "chromium",
    "edge": "edge",
    "firefox": "firefox",
    "brave": "brave",
    "opera": "opera",
    "vivaldi": "vivaldi",
    "safari": "safari",
}


def _cookie_db(profile: Path) -> Path | None:
    """Chrome keeps cookies in ``Network/Cookies`` (older: ``Cookies``)."""

    for relative in ("Network/Cookies", "Cookies"):
        candidate = profile / relative
        if candidate.is_file():
            return candidate
    return None


def _auto_cookie_profiles(settings: dict[str, Any]) -> list[tuple[str, Path]]:
    """Candidate (browser, profile dir) pairs, most useful first."""

    flow = cfg.flow_dir(settings)
    candidates: list[tuple[str, Path]] = []
    # flow's dashboard stores the real Chrome profile paths (accounts may live
    # outside the checkout), so prefer those over guessing.
    try:
        accounts = json.loads(
            (flow / "gemini_accounts.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        accounts = {}
    if isinstance(accounts, dict):
        for account in accounts.get("accounts") or []:
            if not isinstance(account, dict) or account.get("enabled") is False:
                continue
            raw = str(account.get("profile") or "").strip()
            if not raw:
                continue
            profile = Path(raw).expanduser()
            if not profile.is_absolute():
                profile = flow / profile
            candidates.append(("chrome", profile))
    candidates.extend(
        [
            ("chrome", flow / "chrome-profile"),
            ("chrome", flow / "chrome-profile-2"),
        ]
    )
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        base = Path(local)
        candidates.extend(
            [
                ("chrome", base / "Google" / "Chrome" / "User Data" / "Default"),
                ("edge", base / "Microsoft" / "Edge" / "User Data" / "Default"),
            ]
        )
    return candidates


def browser_cookies(settings: dict[str, Any]) -> tuple[str, str | None] | None:
    """Return ``(browser, profile_path)`` for yt-dlp's cookie reader.

    ``auto`` prefers flow's Chrome profile because it is already signed in to
    YouTube/TikTok.  An explicit value looks like ``chrome`` or
    ``chrome:C:\\path\\to\\Default`` (also ``edge``, ``firefox``, ...).
    """

    raw = str(settings.get("download_cookies_from_browser") or "auto").strip()
    lowered = raw.lower()
    if lowered in {"", "none", "off", "disabled", "0", "false"}:
        return None
    if lowered == "auto":
        for browser, profile in _auto_cookie_profiles(settings):
            resolved = profile
            if not _cookie_db(resolved):
                # A user-data-dir was given; Chrome's real profile is Default.
                nested = resolved / "Default"
                if _cookie_db(nested):
                    resolved = nested
            if _cookie_db(resolved):
                return browser, str(resolved)
        return None
    if lowered in {"default", "yes", "true", "1"}:
        return "chrome", None

    browser, _, profile = raw.partition(":")
    browser = browser.strip().lower()
    if browser not in _BROWSER_ALIASES:
        return None
    return _BROWSER_ALIASES[browser], (profile.strip() or None)


def download(
    url: str,
    story: str,
    *,
    settings: dict[str, Any],
    paths: cfg.Paths,
    progress: Callable[[float, str], None] | None = None,
    log: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Download ``url`` into ``<data>/jobs/<story>/`` and return source info."""

    try:
        import yt_dlp
    except ImportError as exc:  # pragma: no cover - setup error
        raise DownloadError(
            "yt-dlp is not installed. Run: py -3.13 -m pip install -r requirements.txt"
        ) from exc

    job_dir = paths.job_dir(story)
    job_dir.mkdir(parents=True, exist_ok=True)
    target = job_dir / f"source.%(ext)s"

    def report(percent: float, message: str) -> None:
        if progress:
            try:
                progress(max(0.0, min(100.0, float(percent))), message)
            except Exception:
                pass

    last_emit = {"at": 0.0}

    def hook(data: dict[str, Any]) -> None:
        if should_cancel and should_cancel():
            raise DownloadCancelled("Cancelled by user")
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            done = data.get("downloaded_bytes") or 0
            percent = (float(done) / float(total) * 100.0) if total else 0.0
            now = time.monotonic()
            if now - last_emit["at"] >= 1.0:
                last_emit["at"] = now
                speed = data.get("speed")
                speed_text = f"{_human_bytes(speed)}/s" if speed else "?"
                report(
                    percent,
                    (
                        f"Downloading {percent:.1f}% "
                        f"({_human_bytes(done)} / {_human_bytes(total)}, "
                        f"{speed_text}, ETA {_human_eta(data.get('eta'))})"
                    ),
                )
        elif status == "finished":
            report(97.0, "Download finished; finalizing file...")

    cookiefile = str(settings.get("download_cookies") or "").strip()
    cookie_path = Path(cookiefile).expanduser() if cookiefile else None
    if cookie_path and not cookie_path.is_file():
        if log:
            log(f"Cookie file not found, ignoring: {cookie_path}")
        cookie_path = None
    browser_cookie: tuple[str, str | None] | None = None
    if not cookie_path:
        browser_cookie = browser_cookies(settings)

    configured_format = str(settings.get("download_format") or "").strip()
    languages = download_languages(settings)
    if log:
        if configured_format:
            log(
                f"Using custom download_format: {configured_format} "
                "(download_language is ignored)"
            )
        elif languages:
            log("Preferred audio language: " + ", ".join(languages))
        else:
            log("Audio language: yt-dlp default (no preference).")

    ydl_opts: dict[str, Any] = {
        "format": configured_format or default_format(settings),
        "merge_output_format": "mp4",
        "outtmpl": str(target),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocheckcertificate": True,
        "socket_timeout": 60,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "continuedl": True,
        "overwrites": False,
        "windowsfilenames": True,
        "restrictfilenames": False,
        "cachedir": False,
        "logger": _Logger(log),
        "progress_hooks": [hook],
        "ffmpeg_location": store.ffmpeg_exe(),
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            ),
        },
    }
    chunk_size = http_chunk_size(settings)
    if chunk_size:
        ydl_opts["http_chunk_size"] = chunk_size
        if log:
            log(f"Downloading in {(chunk_size / 1048576):g} MB ranged chunks.")
    if cookie_path:
        ydl_opts["cookiefile"] = str(cookie_path)
        if log:
            log(f"Using cookie file: {cookie_path}")
    elif browser_cookie:
        browser, profile = browser_cookie
        ydl_opts["cookiesfrombrowser"] = (browser, profile, None, None)
        if log:
            log(
                "Using cookies from "
                + (f"{browser} profile {profile}" if profile else f"{browser}")
            )
    elif log:
        log(
            "No cookies configured; private/age-restricted videos will fail. "
            "Set download_cookies or download_cookies_from_browser."
        )
    runtimes = js_runtimes(settings)
    if runtimes:
        ydl_opts["js_runtimes"] = runtimes
        if log:
            log("yt-dlp JS runtime(s): " + ", ".join(sorted(runtimes)))
    elif log:
        log(
            "No JS runtime found for yt-dlp; YouTube may fail. "
            "Install Node.js (or Deno) and re-run doctor."
        )
    components = remote_components(settings)
    if components:
        ydl_opts["remote_components"] = components

    report(0.0, "Reading source metadata...")
    if log:
        log(f"Downloading full source: {url}")

    retries = max(1, cfg.as_int(settings.get("download_retries"), 4))
    base_delay = max(0.0, cfg.as_float(settings.get("download_retry_delay"), 5.0))

    def attempt(options: dict[str, Any]) -> Any:
        attempt_no = 0
        state = {"restarted": False}
        while True:
            if should_cancel and should_cancel():
                raise DownloadCancelled("Cancelled by user")
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    return ydl.extract_info(url, download=True)
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - decide below
                message = clean_error(str(exc)) or exc.__class__.__name__
                if not state["restarted"] and _stale_range_error(message):
                    # The partial file belongs to a different source length;
                    # retrying it can only fail again.
                    state["restarted"] = True
                    removed = discard_partials(target)
                    if log:
                        log(
                            "The resumed download no longer matches the source "
                            f"(HTTP 416); restarting from scratch "
                            f"({len(removed)} partial file(s) removed)."
                        )
                    report(0.0, "Restarting the download from scratch...")
                    continue
                attempt_no += 1
                if attempt_no >= retries or not _is_transient_error(message):
                    raise
                # 5s, 10s, 20s ... capped at 2 minutes. yt-dlp keeps the .part
                # file, so the next attempt resumes instead of restarting.
                delay = min(base_delay * (2 ** (attempt_no - 1)), 120.0)
                first_line = (message.splitlines() or [""])[0][:160]
                if log:
                    log(
                        f"Transient download error ({first_line}); retry "
                        f"{attempt_no}/{retries - 1} in {_human_eta(delay)}."
                    )
                report(0.0, f"Connection lost; retrying in {_human_eta(delay)}...")
                deadline = time.monotonic() + delay
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if should_cancel and should_cancel():
                        raise DownloadCancelled("Cancelled by user")
                    time.sleep(min(1.0, remaining))

    try:
        info = attempt(ydl_opts)
    except DownloadCancelled:
        raise
    except Exception as exc:  # yt-dlp raises many subclasses
        message = clean_error(str(exc)) or exc.__class__.__name__
        if _needs_sign_in(message):
            message += _sign_in_hint(bool(cookie_path or browser_cookie))
        if browser_cookie and _cookie_copy_failure(message):
            # Chrome holds a lock on the cookie DB while it is open (the CDP
            # upload browser does).  Reuse the jar exported earlier instead.
            jar = paths.state / "youtube_cookies.txt"
            if jar.is_file():
                if log:
                    log(
                        "Chrome is using the cookie profile; falling back to "
                        f"the exported cookie jar {jar}."
                    )
                ydl_opts.pop("cookiesfrombrowser", None)
                ydl_opts["cookiefile"] = str(jar)
                try:
                    info = attempt(ydl_opts)
                except Exception as jar_exc:  # noqa: BLE001 - report both
                    jar_message = (
                        clean_error(str(jar_exc)) or jar_exc.__class__.__name__
                    )
                    raise DownloadError(
                        "yt-dlp could not download this URL: " + jar_message
                    ) from jar_exc
            else:
                raise DownloadError(
                    "yt-dlp could not read Chrome's cookies while Chrome is "
                    "using that profile, and no exported cookie jar exists. "
                    "Close Chrome, or export cookies to "
                    f"{jar} (clipper.py doctor shows the source)."
                ) from exc
        elif not _format_failure(message):
            raise DownloadError(f"yt-dlp could not download this URL: {message}") from exc
        else:
            safer = fallback_format(settings)
            if log:
                log(f"Download failed ({message.splitlines()[0][:160]}); retrying as {safer}")
            ydl_opts["format"] = safer
            try:
                info = attempt(ydl_opts)
            except Exception as retry_exc:  # noqa: BLE001 - surface the original failure
                retry_message = clean_error(str(retry_exc)) or retry_exc.__class__.__name__
                raise DownloadError(
                    f"yt-dlp could not download this URL: {message} "
                    f"(fallback format also failed: {retry_message})"
                ) from retry_exc

    if not isinstance(info, dict):
        raise DownloadError("yt-dlp returned no metadata for this URL.")

    # A channel URL can expand into a playlist; we always asked for one video.
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [entry for entry in info["entries"] if isinstance(entry, dict)]
        if entries:
            info = entries[0]

    file_path = _downloaded_path(info, job_dir)
    if file_path is None:
        raise DownloadError(
            "The download finished but no source file was found in "
            f"{job_dir}. Check the yt-dlp output."
        )

    video_path = store.remux_to_mp4(file_path, job_dir / store.SOURCE_NAME)
    if video_path != file_path:
        # Keep only the mp4 master; the original container is redundant.
        try:
            file_path.unlink()
        except OSError:
            pass

    duration = 0.0
    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        duration = store.probe_duration(video_path)

    platform = store.detect_platform(url)
    source_info = {
        "url": url,
        "platform": platform,
        "id": str(info.get("id") or ""),
        "title": str(info.get("title") or "").strip(),
        "channel": str(
            info.get("channel")
            or info.get("uploader")
            or info.get("creator")
            or ""
        ).strip(),
        "duration": round(duration, 2),
        "is_live": bool(info.get("is_live")),
        "was_live": bool(info.get("was_live")),
        "extractor": str(info.get("extractor_key") or info.get("extractor") or ""),
        "webpage_url": str(info.get("webpage_url") or url),
        "thumbnail": str(info.get("thumbnail") or ""),
        "description": str(info.get("description") or "")[:4000],
        "source_path": str(video_path),
        "size_bytes": video_path.stat().st_size if video_path.is_file() else 0,
        "downloaded_at": store.now_iso(),
    }
    store.write_json(job_dir / "source.json", source_info)
    report(100.0, "Full source downloaded.")
    if log:
        log(
            "Saved full source: "
            f"{video_path.name} ({_human_bytes(source_info['size_bytes'])}, "
            f"{_format_duration(duration)})"
        )
    return source_info


def _downloaded_path(info: dict[str, Any], job_dir: Path) -> Path | None:
    candidates: list[str] = []
    for item in info.get("requested_downloads") or []:
        if isinstance(item, dict):
            candidates.append(str(item.get("filepath") or ""))
    for key in ("filepath", "_filename"):
        value = info.get(key)
        if value:
            candidates.append(str(value))

    for raw in candidates:
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = job_dir / path
        if path.is_file() and path.stat().st_size > 0:
            return path

    # The merge may have produced a different suffix; take the largest final
    # media file in the job folder.
    best: Path | None = None
    try:
        entries = list(job_dir.iterdir())
    except OSError:
        return None
    for path in entries:
        if not path.is_file():
            continue
        if path.name.endswith((".part", ".ytdl", ".json", ".tmp")):
            continue
        if path.suffix.lower() not in {
            ".mp4",
            ".mkv",
            ".webm",
            ".mov",
            ".flv",
            ".ts",
            ".m4v",
        }:
            continue
        if best is None or path.stat().st_size > best.stat().st_size:
            best = path
    return best


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, sec = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {sec:02d}s"
    return f"{sec}s"
