"""Configuration and filesystem layout for Clipper.

The code lives next to ``flow`` (so it can reuse flow's browser uploaders), but
all large media is stored outside OneDrive on ``D:\\ClipperData`` by default.

Settings are read from ``settings.json`` next to this file for the legacy
account, and from ``<data_dir>/settings.json`` for each registered brand.
Every important key can also be overridden with an environment variable (see
``DEFAULTS`` and ``_ENV_OVERRIDES``) which makes scheduled/automated runs easy.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
SETTINGS_PATH = PROJECT_ROOT / "settings.json"

DEFAULT_DATA_DIR = Path(r"D:\ClipperData")
DEFAULT_FLOW_DIR = PROJECT_ROOT.parent / "flow"
DEFAULT_OPENSHORTS_DIR = Path(r"D:\Projects\openshorts")

OPENSHORTS_DEFAULT_URL = "http://localhost:8000"
CDP_DEFAULT_URL = "http://127.0.0.1:9222"

# Clipper keeps its own logins, apart from flow's main Chrome profile: each
# platform gets a dedicated profile directory and its own debug port.
PLATFORM_CDP_DEFAULTS: dict[str, str] = {
    "youtube": "http://127.0.0.1:9231",
    "tiktok": "http://127.0.0.1:9232",
}

DEFAULTS: dict[str, Any] = {
    # Shared accounts registry id.  Empty = legacy single-account behaviour.
    "account_id": "",
    # Where downloads, clips and manifests live.  Keep this off OneDrive.
    "data_dir": str(DEFAULT_DATA_DIR),
    # The flow checkout whose uploaders are reused.
    "flow_dir": str(DEFAULT_FLOW_DIR),
    # --- OpenShorts -------------------------------------------------------
    "openshorts_api_url": OPENSHORTS_DEFAULT_URL,
    "openshorts_dir": str(DEFAULT_OPENSHORTS_DIR),
    # Leave empty to reuse flow's dashboard_settings.json key.
    "openshorts_gemini_key": "",
    "openshorts_api_key": "",
    # "file" streams our local archive into OpenShorts (default: no second
    # yt-dlp pass, no YouTube 403s).  "url" lets OpenShorts download the
    # source itself.  "auto" tries the archive first and falls back to the
    # URL only when the instance's upload cap rejects it.
    "openshorts_input": "file",
    "openshorts_job_timeout": 43200,  # 12 hours; 0 = no timeout
    "openshorts_poll_seconds": 10,
    # A restarting/heavily-loaded backend can refuse connections for a while;
    # keep polling (instead of failing the job) for this many seconds.
    "openshorts_unreachable_grace": 300.0,
    # OpenShorts runs one transcription at a time; a multi-hour VOD can peak
    # past the Docker VM's memory (it is capped at ~7.3 GB).  Longer sources
    # are processed in runs of about this many minutes and their clips are
    # merged into one story.  20 min peaks around 5 GB on CPU; 30 min already
    # reached 6.65 GB and triggered OOM kills.
    "openshorts_chunk_minutes": 20.0,
    # OpenShorts' own yt-dlp also needs cookies for age-restricted sources.
    # When true, Clipper writes YOUTUBE_COOKIES into the OpenShorts .env and
    # restarts its backend once after a change.
    "openshorts_sync_cookies": True,
    # The AI key is sent as X-Gemini-Key on every request, but a restarted or
    # differently configured OpenShorts backend can still lose it.  Mirroring
    # it into the same .env makes the child pipeline robust even when the
    # header is dropped.  Only a changed key triggers a backend restart.
    "openshorts_sync_gemini_key": True,
    "openshorts_env_file": "",  # empty = <openshorts_dir>/.env
    "auto_start_docker": True,
    "docker_wait_seconds": 240,
    # --- Clip selection ---------------------------------------------------
    "target_clips": 10,  # OpenShorts accepts 1-15, 0 = let the AI decide
    "clip_min_seconds": 15,
    "clip_max_seconds": 60,
    "captions": True,
    "auto_hook": True,
    "auto_hook_style": "pill",
    "layouts": "auto",
    # --- Download ---------------------------------------------------------
    "download_format": "",  # empty = best <= max_height
    "max_height": 1080,
    "download_cookies": "",  # Netscape cookies.txt for private/age-gated VODs
    # "auto" reuses flow's logged-in Chrome profile (best for age-restricted
    # YouTube lives). Use "chrome", "edge", "firefox", or "browser:PROFILE".
    # Set to "" / "none" to disable reading browser cookies.
    "download_cookies_from_browser": "auto",
    # Prefer one audio language when a VOD ships several dubs.  Codes come
    # from yt-dlp's YouTube audioTrack ids (en, es, ...).  "" / "all" keeps
    # yt-dlp's default (usually the video's original/default track).
    "download_language": "en",
    # YouTube throttles single connections; ranged chunks bypass it.
    # "1M" measured ~7x faster than one long request. "" disables.
    "download_chunk_size": "1M",
    # YouTube/Kick sometimes answer 503/429 mid-download. Retry with backoff;
    # yt-dlp resumes from the partial .part file each time.
    "download_retries": 4,
    "download_retry_delay": 5.0,  # seconds; doubles per attempt, max 120
    "download_archive": True,  # keep the full source under data/jobs/<story>
    # yt-dlp needs a JS runtime for YouTube in 2025+.  "auto" uses whichever of
    # deno/node/bun/quickjs is installed; set e.g. "node" to force one.
    "ytdlp_js_runtimes": "auto",
    # Challenge-solver script yt-dlp fetches once from GitHub (recommended).
    # Set to "" to disable remote downloads.
    "ytdlp_remote_components": "ejs:github",
    # --- Publishing (flow's browser uploaders) ----------------------------
    "platforms": "youtube,tiktok",
    "publish_time": "10:00",
    # How many Shorts to publish on each day (3 = three per day, spaced before
    # publish_time).  1 keeps flow's original one-per-day behaviour.
    "shorts_per_day": 3,
    "tiktok_publish_time": "10:00",
    "start_date": "",  # empty = tomorrow, like flow
    "max_uploads": 0,  # 0 = no limit
    "tiktok_schedule_days": 10,
    "dry_run_upload": False,
    # The server re-runs the upload plan once a day so flow keeps extending
    # the one-Short-per-day 10:00 series as new clips finish.
    "auto_schedule_uploads": True,
    "schedule_upload_at": "09:30",
    "schedule_upload_retry_minutes": 60,
    # Fallback used only when a platform's own cdp_url below is left empty.
    "cdp_url": CDP_DEFAULT_URL,
    # Different account per platform: YouTube and TikTok each get their own
    # Chrome profile, so signing in to one never touches the other (and never
    # changes flow's own logins).  Empty profile = <data_dir>/chrome/<platform>.
    "youtube_cdp_url": PLATFORM_CDP_DEFAULTS["youtube"],
    "youtube_chrome_profile": "",
    "tiktok_cdp_url": PLATFORM_CDP_DEFAULTS["tiktok"],
    "tiktok_chrome_profile": "",
    # --- Metadata (VEED hashtag generator) --------------------------------
    # For every finished Short, generate fresh hashtags from the title + hook
    # OpenShorts picked, append them to the YouTube description and TikTok
    # caption, and save the same terms as YouTube Studio Tags.  The tool URL is
    # only used as the generator's Referer; the JSON endpoint is called
    # directly so no browser session is needed.
    "generate_hashtags": True,
    "veed_hashtags_url": "https://www.veed.io/tools/script-generator/hashtag-generator",
    "veed_hashtags_api_url": (
        "https://www.veed.io/script-generator-ap/api/generate-non-streaming-text"
    ),
    "veed_timeout_seconds": 30,
    "veed_hashtag_limit": 20,
    # Credit the original YouTuber on every Short.  The channel is added to
    # the title (when it fits), description, YouTube tags and TikTok hashtags.
    "credit_source_channel": True,
    # --- Daily Gaming scout ------------------------------------------------
    # The scout reads YouTube's "Top live games" shelf through the Clipper
    # YouTube Chrome profile (the same CDP scraping the accounts dashboard
    # uses), opens each game's Live hub, and queues the best live streams.
    "scout_enabled": True,
    "scout_run_at": "09:00",
    "scout_batch_size": 5,
    # Empty = reuse youtube_cdp_url (9231).  Needs remote debugging enabled.
    "scout_cdp_url": "",
    # How many Top live games' Live hubs to check each run.
    "scout_top_live_games": 5,
    "scout_search_query": "",
    "scout_language": "",
    "scout_require_gaming_topic": True,
    # A live stream must have been on air this long before it is worth clipping.
    "scout_live_min_minutes": 15.0,
    "scout_max_age_hours": 48.0,
    "scout_min_duration_seconds": 600.0,
    "scout_max_duration_seconds": 14400.0,  # skip streams on air over 4 h
    "scout_max_candidates": 40,
    "scout_auto_upload": True,
    "scout_auto_start_chrome": True,
    "scout_retry_minutes": 60.0,
    "scout_poll_seconds": 300.0,
    # --- Local web UI -----------------------------------------------------
    "http_host": "127.0.0.1",
    # Flow owns 8765; Clipper uses the next port so either start order works.
    "http_port": 8766,
}

# Environment variable -> settings key.  These win over settings.json.
_ENV_OVERRIDES = {
    "CLIPPER_ACCOUNT_ID": "account_id",
    "CLIPPER_DATA_DIR": "data_dir",
    "CLIPPER_FLOW_DIR": "flow_dir",
    "OPENSHORTS_API_URL": "openshorts_api_url",
    "OPENSHORTS_DIR": "openshorts_dir",
    "OPENSHORTS_GEMINI_KEY": "openshorts_gemini_key",
    "GEMINI_API_KEY": "openshorts_gemini_key",
    "OPENSHORTS_API_KEY": "openshorts_api_key",
    "CLIPPER_CDP_URL": "cdp_url",
    "CLIPPER_YOUTUBE_CDP_URL": "youtube_cdp_url",
    "CLIPPER_YOUTUBE_PROFILE": "youtube_chrome_profile",
    "CLIPPER_TIKTOK_CDP_URL": "tiktok_cdp_url",
    "CLIPPER_TIKTOK_PROFILE": "tiktok_chrome_profile",
    "CLIPPER_DOWNLOAD_LANGUAGE": "download_language",
    "CLIPPER_GENERATE_HASHTAGS": "generate_hashtags",
    "CLIPPER_VEED_HASHTAGS_URL": "veed_hashtags_url",
    "CLIPPER_VEED_API_URL": "veed_hashtags_api_url",
    "CLIPPER_VEED_TIMEOUT": "veed_timeout_seconds",
    "CLIPPER_VEED_HASHTAG_LIMIT": "veed_hashtag_limit",
    "CLIPPER_CREDIT_SOURCE_CHANNEL": "credit_source_channel",
    "CLIPPER_SCOUT_ENABLED": "scout_enabled",
    "CLIPPER_SCOUT_CDP_URL": "scout_cdp_url",
    "CLIPPER_SCOUT_RUN_AT": "scout_run_at",
    "CLIPPER_SCOUT_BATCH_SIZE": "scout_batch_size",
    "CLIPPER_HTTP_PORT": "http_port",
    "CLIPPER_SHORTS_PER_DAY": "shorts_per_day",
}

FALSE_VALUES = {"0", "false", "no", "off", "disabled"}


def as_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in FALSE_VALUES


def as_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Paths:
    data: Path
    jobs: Path
    library: Path
    state: Path
    logs: Path
    outbox: Path

    def job_dir(self, story: str) -> Path:
        return self.jobs / story

    def library_dir(self, story: str) -> Path:
        return self.library / story


def account_settings_path(account_id: str | None = None) -> Path:
    """Settings file for one brand, stored inside that brand's data folder.

    Legacy (no account) keeps using ``settings.json`` next to the code.  A
    registered brand uses ``<data_dir>/settings.json`` so two Clipper processes
    never write each other's options.
    """

    account_id = str(account_id or os.environ.get("CLIPPER_ACCOUNT_ID") or "").strip()
    if not account_id:
        return SETTINGS_PATH
    try:
        import accounts  # local import: registry is optional

        probe = dict(DEFAULTS)
        accounts.apply_to_settings(probe, account_id)
        data_dir = Path(str(probe.get("data_dir") or DEFAULT_DATA_DIR)).expanduser()
    except Exception:
        data_dir = PROJECT_ROOT / "accounts" / account_id
    return data_dir / "settings.json"


def load_account_settings(account_id: str | None = None) -> dict[str, Any]:
    """Read a brand's own settings file (empty when it does not exist yet)."""

    path = account_settings_path(account_id)
    if path == SETTINGS_PATH:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def load_settings(
    *, apply_account: bool = True, account_id: str | None = None
) -> dict[str, Any]:
    """Return defaults merged with the base file, brand file and env overrides.

    ``apply_account=False`` leaves the stored account id untouched without
    swapping in that brand's data folder / CDP ports.  Request handlers use it
    so an explicit **Default (legacy)** selection cannot inherit a saved brand.
    """

    settings = dict(DEFAULTS)
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        # Keep extra keys too: settings.json is the user's file, and saving one
        # value must not silently drop settings that config.py does not know.
        for key, value in raw.items():
            settings[key] = value
    # Brand overrides are layered on top of the legacy file.  A process pinned
    # with CLIPPER_ACCOUNT_ID reads its own file automatically; handlers can
    # pass an explicit id for a one-off request.
    for key, value in load_account_settings(account_id).items():
        settings[key] = value
    for env_name, key in _ENV_OVERRIDES.items():
        value = os.environ.get(env_name)
        if value is not None and value.strip():
            settings[key] = value.strip()

    # A shared account selects its own data dir / CDP ports / schedule.  Keep
    # this lazy so the module (and the existing tests) never depend on the
    # optional accounts registry being importable.
    if apply_account:
        try:
            import accounts  # local import: avoids a registry import at module load

            accounts.apply_to_settings(settings)
        except Exception:
            # A stored account id that can no longer be resolved must not break a
            # plain legacy run.  An explicit CLIPPER_ACCOUNT_ID is left untouched so
            # the caller gets the registry's clear ValueError.
            if not os.environ.get("CLIPPER_ACCOUNT_ID"):
                settings["account_id"] = ""
    return settings


def save_settings(values: dict[str, Any], account_id: str | None = None) -> Path:
    """Persist only known keys into the right brand's own settings file."""

    path = account_settings_path(account_id)
    # Persist the base/legacy values, not a brand's derived data folder/ports.
    current = load_settings(apply_account=False, account_id=account_id)
    for key, value in values.items():
        if key in DEFAULTS:
            current[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(current, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def paths_for(settings: dict[str, Any]) -> Paths:
    data = Path(str(settings.get("data_dir") or DEFAULT_DATA_DIR)).expanduser()
    return Paths(
        data=data,
        jobs=data / "jobs",
        library=data / "library",
        state=data / "state",
        logs=data / "logs",
        outbox=data / "outbox",
    )


def ensure_dirs(paths: Paths) -> None:
    for folder in (
        paths.data,
        paths.jobs,
        paths.library,
        paths.state,
        paths.logs,
        paths.outbox,
    ):
        folder.mkdir(parents=True, exist_ok=True)


def flow_dir(settings: dict[str, Any]) -> Path:
    return Path(str(settings.get("flow_dir") or DEFAULT_FLOW_DIR)).expanduser()


def openshorts_dir(settings: dict[str, Any]) -> Path:
    return Path(
        str(settings.get("openshorts_dir") or DEFAULT_OPENSHORTS_DIR)
    ).expanduser()


def flow_gemini_key(settings: dict[str, Any]) -> str:
    """The OpenShorts key saved by flow's dashboard, if the user set one."""

    configured = str(settings.get("openshorts_gemini_key") or "").strip()
    if configured:
        return configured
    candidates = [
        flow_dir(settings) / "dashboard_settings.json",
        PROJECT_ROOT / "dashboard_settings.json",
    ]
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            value = str(data.get("openshorts_gemini_key") or "").strip()
            if value:
                return value
    return ""


def api_headers(settings: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    key = flow_gemini_key(settings)
    if key:
        headers["X-Gemini-Key"] = key
    api_key = str(settings.get("openshorts_api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def apply_flow_environment(settings: dict[str, Any]) -> None:
    """Mirror clipper settings onto the variables flow's modules read."""

    os.environ.setdefault(
        "OPENSHORTS_API_URL",
        str(settings.get("openshorts_api_url") or OPENSHORTS_DEFAULT_URL),
    )
    os.environ.setdefault(
        "OPENSHORTS_DIR",
        str(openshorts_dir(settings)),
    )
    key = flow_gemini_key(settings)
    if key:
        os.environ.setdefault("OPENSHORTS_GEMINI_KEY", key)
    api_key = str(settings.get("openshorts_api_key") or "").strip()
    if api_key:
        os.environ.setdefault("OPENSHORTS_API_KEY", api_key)
    os.environ.setdefault(
        "FLOW_SHORTS_AUTO_DOCKER",
        "1" if as_bool(settings.get("auto_start_docker"), True) else "0",
    )
    os.environ.setdefault(
        "FLOW_SHORTS_DOCKER_WAIT",
        str(as_int(settings.get("docker_wait_seconds"), 240)),
    )
    os.environ.setdefault(
        "FLOW_SHORTS_JOB_TIMEOUT",
        str(as_int(settings.get("openshorts_job_timeout"), 43200) or 43200),
    )
    os.environ.setdefault(
        "FLOW_SHORTS_POLL_SECONDS",
        str(as_int(settings.get("openshorts_poll_seconds"), 10)),
    )
    target = as_int(settings.get("target_clips"), 10)
    os.environ.setdefault(
        "FLOW_SHORTS_TARGET_CLIPS", str(target if 1 <= target <= 15 else 0)
    )
    os.environ.setdefault(
        "FLOW_SHORTS_LAYOUTS", str(settings.get("layouts") or "auto")
    )
    os.environ.setdefault(
        "FLOW_SHORTS_HOOK_STYLE",
        str(settings.get("auto_hook_style") or "pill"),
    )
    os.environ.setdefault(
        "FLOW_SHORTS_CAPTIONS",
        "1" if as_bool(settings.get("captions"), True) else "0",
    )


def free_gb(path: Path) -> float | None:
    try:
        target = path if path.exists() else path.anchor
        return round(shutil.disk_usage(str(target)).free / (1024**3), 1)
    except OSError:
        return None


def masked_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Settings safe to show in the web UI (no keys)."""

    safe = dict(settings)
    for key in ("openshorts_gemini_key", "openshorts_api_key", "download_cookies"):
        if safe.get(key):
            safe[key] = "***"
    return safe
