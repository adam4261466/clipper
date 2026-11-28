"""Generate per-Short hashtags/tags with VEED's free hashtag generator.

The browser tool at ``tools/script-generator/hashtag-generator`` calls a small
JSON endpoint.  Calling that endpoint directly is faster (and works from the
CLI/server without driving a second browser), while still producing exactly
the same hashtags as the page.

Results are cached in ``<data>/state/hashtags.json`` keyed by the clip's story,
part and generator input, so an interrupted upload never pays for the same
generation twice.  A failed provider call is never fatal: the clip is simply
uploaded with whatever hashtags OpenShorts already put in its description.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

import config as cfg
import store

VEED_TOOL_URL = "https://www.veed.io/tools/script-generator/hashtag-generator"
VEED_API_URL = (
    "https://www.veed.io/script-generator-ap/api/generate-non-streaming-text"
)

HASHTAG_RE = re.compile(r"#[^\s#]+", re.UNICODE)
TRAILING_PUNCTUATION = ".,;:!?)]}»\"'،؛؟。）】》"

# Keys the provider uses when it wraps its text in an object instead of
# returning the plain array we see today.
TEXT_KEYS = (
    "hashtags",
    "text",
    "result",
    "results",
    "output",
    "outputs",
    "generated_text",
    "content",
    "choices",
    "data",
)

LogFn = Callable[[str], None]


def _note(log: LogFn | None, message: str) -> None:
    if log is None:
        return
    try:
        log(message)
    except Exception:
        pass


def enabled(settings: dict[str, Any]) -> bool:
    return cfg.as_bool(settings.get("generate_hashtags"), True)


def api_url(settings: dict[str, Any]) -> str:
    value = str(settings.get("veed_hashtags_api_url") or "").strip()
    return value or VEED_API_URL


def tool_url(settings: dict[str, Any]) -> str:
    value = str(settings.get("veed_hashtags_url") or "").strip()
    return value or VEED_TOOL_URL


def timeout_seconds(settings: dict[str, Any]) -> float:
    return max(1.0, cfg.as_float(settings.get("veed_timeout_seconds"), 30.0))


def hashtag_limit(settings: dict[str, Any]) -> int:
    limit = cfg.as_int(settings.get("veed_hashtag_limit"), 20)
    return limit if limit > 0 else 20


def keywords_for(
    title: str, hook: str, *, channel: str = "", limit: int = 600
) -> str:
    """Build the generator's ``keywords`` value from OpenShorts' own copy.

    The source channel is included too when known, so VEED can suggest tags
    that match the YouTuber who actually made the VOD.
    """

    parts: list[str] = []
    for value in (title, hook, channel):
        text = " ".join(str(value or "").split()).lstrip("@")
        if text and text.casefold() not in {item.casefold() for item in parts}:
            parts.append(text)
    keywords = ", ".join(parts)
    if len(keywords) > limit:
        keywords = keywords[:limit].rstrip()
    return keywords


def source_info(paths: cfg.Paths, story: str) -> tuple[str, str]:
    """Return ``(channel, source_url)`` for a finished story, if available."""

    try:
        job = store.JobStore(paths.state / "jobs.json").get(story) or {}
    except Exception:  # noqa: BLE001 - the registry is optional metadata
        return "", ""
    return (
        channel_handle(job.get("channel")),
        str(job.get("url") or job.get("source_url") or "").strip(),
    )


def channel_handle(channel: Any) -> str:
    """``@TmarTn2`` -> ``TmarTn2``; keep unicode letters in channel names."""

    return " ".join(str(channel or "").split()).strip().lstrip("@")


def channel_hashtag(channel: Any) -> str:
    """Turn a channel name into one hashtag token (no spaces/punctuation)."""

    token = re.sub(r"[^\w]+", "", channel_handle(channel), flags=re.UNICODE)
    return f"#{token}" if token else ""


def credit_title(title: Any, channel: Any, *, limit: int = 100) -> str:
    """Append the source YouTuber to a clip title without breaking the limit."""

    clean = " ".join(str(title or "").split())
    name = channel_handle(channel)
    if not name or name.casefold() in clean.casefold():
        return clean[:limit]
    suffix = f" | @{name}"
    if len(clean) + len(suffix) <= limit:
        return clean + suffix
    room = limit - len(suffix)
    if room <= 0:
        return clean[:limit]
    return clean[:room].rstrip(" ,;:-|") + suffix


def credit_description(description: Any, channel: Any, url: Any) -> str:
    """Add a stable source credit line, replacing an older one on re-runs."""

    body = str(description or "").rstrip()
    lines = [
        line
        for line in body.splitlines()
        if not line.strip().casefold().startswith("source:")
    ]
    body = "\n".join(lines).rstrip()
    name = channel_handle(channel)
    link = str(url or "").strip()
    if not name and not link:
        return body
    credit = "Source:"
    if name:
        credit += f" @{name}"
    if link:
        credit += f" — {link}"
    return f"{body}\n\n{credit}" if body else credit


def extract_hashtags(text: Any) -> list[str]:
    """Pull unique hashtag tokens out of arbitrary text, preserving case."""

    found: list[str] = []
    seen: set[str] = set()
    for token in HASHTAG_RE.findall(str(text or "")):
        token = token.rstrip(TRAILING_PUNCTUATION)
        if len(token) <= 1:
            continue
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(token)
    return found


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        # Prefer the known text keys, but fall back to every value so a new
        # provider shape does not silently drop its result.
        ordered = [key for key in TEXT_KEYS if key in value]
        ordered += [key for key in value if key not in ordered]
        for key in ordered:
            yield from _strings(value[key])


def parse_response(payload: Any) -> list[str]:
    """Turn a VEED JSON response into a clean, deduplicated hashtag list."""

    return extract_hashtags(" ".join(_strings(payload)))


def tags_from_hashtags(hashtags: Any) -> list[str]:
    """YouTube's Tags field wants terms without the leading ``#``."""

    tags: list[str] = []
    seen: set[str] = set()
    for value in hashtags or []:
        tag = str(value or "").strip().lstrip("#").strip()
        if not tag:
            continue
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            tags.append(tag)
    return tags


def normalize_list(values: Any, *, hashtags: bool = False) -> list[str]:
    """Normalize a stored list (or comma/space separated string)."""

    if isinstance(values, str):
        items = values.replace(",", " ").split()
    elif isinstance(values, (list, tuple)):
        items = [str(item or "") for item in values]
    else:
        items = []
    if hashtags:
        return extract_hashtags(" ".join(items))
    return tags_from_hashtags(items)


def merge_unique(*groups: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group or []:
            text = str(item or "").strip()
            if not text:
                continue
            key = text.casefold()
            if key not in seen:
                seen.add(key)
                result.append(text)
    return result


def append_hashtags(text: Any, hashtags: list[str]) -> str:
    """Append new hashtags to a description/caption without duplicating any."""

    body = str(text or "").rstrip()
    if not hashtags:
        return body
    existing = {item.casefold() for item in extract_hashtags(body)}
    additions = [item for item in hashtags if item.casefold() not in existing]
    if not additions:
        return body

    lines = body.splitlines()
    last = lines[-1].strip() if lines else ""
    tokens = last.split()
    if last and tokens and all(token.startswith("#") for token in tokens):
        lines[-1] = f"{lines[-1].rstrip()} {' '.join(additions)}"
        return "\n".join(lines)
    if not body:
        return " ".join(additions)
    return f"{body}\n\n{' '.join(additions)}"


def format_tags(tags: list[str], *, limit: int = 500) -> str:
    """Comma-separated YouTube tags, within the Studio 500-character limit."""

    chosen: list[str] = []
    used = 0
    for tag in tags:
        item = str(tag or "").strip()
        if not item:
            continue
        extra = len(item) + (1 if chosen else 0)
        if used + extra > limit:
            continue
        chosen.append(item)
        used += extra
    return ",".join(chosen)


def _cache_path(paths: cfg.Paths) -> Path:
    return paths.state / "hashtags.json"


def _cache_key(story: str, part: int, keywords: str, api: str) -> str:
    payload = f"{story}|{part}|{api}|{keywords}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cache_key(story: str, part: int, keywords: str, api: str) -> str:
    """Public form used by the offline tests."""

    return _cache_key(story, part, keywords, api)


def generate_for_clip(
    paths: cfg.Paths,
    settings: dict[str, Any],
    *,
    story: str,
    part: int,
    title: str,
    hook: str,
    channel: str = "",
    log: LogFn | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(hashtags, tags)`` for one clip, using the disk cache."""

    keywords = keywords_for(title, hook, channel=channel)
    if not keywords:
        return [], []
    api = api_url(settings)
    key = _cache_key(story, part, keywords, api)
    cache_path = _cache_path(paths)

    with store.file_lock(paths.state / "hashtags.lock", timeout=60.0) as held:
        cache = store.read_json(cache_path, {}) if held else {}
        if not isinstance(cache, dict):
            cache = {}
        cached = cache.get(key)
        if isinstance(cached, dict):
            return (
                normalize_list(cached.get("hashtags"), hashtags=True),
                normalize_list(cached.get("tags")),
            )

        # VEED's prompt filter occasionally rejects a hook (for example a
        # violent phrase in an otherwise fine clip).  Retry with just the
        # OpenShorts title before giving up on the clip.
        variants: list[str] = []
        for value in (
            keywords,
            keywords_for(title, "", channel=channel),
            keywords_for(title[:120], "", channel=channel),
        ):
            if value and value not in variants:
                variants.append(value)

        payload: Any = None
        last_error: Exception | None = None
        for attempt, variant in enumerate(variants):
            body = json.dumps(
                {
                    "topic": None,
                    "keywords": variant,
                    "vibe": None,
                    "format": None,
                    "slug": "hashtag-generator",
                    "number": 1,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            request = urllib.request.Request(
                api,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Referer": tool_url(settings),
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                },
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout_seconds(settings)
                ) as response:
                    payload = json.loads(response.read().decode("utf-8", "replace"))
                keywords = variant  # cache the prompt that actually worked
                break
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code == 400 and attempt + 1 < len(variants):
                    _note(
                        log,
                        f"VEED rejected the full prompt for {story} part {part}; "
                        "retrying with the title only.",
                    )
                    continue
                break
            except Exception as exc:  # noqa: BLE001 - the network is optional
                last_error = exc
                break
        if payload is None:
            _note(log, f"VEED hashtags skipped for {story} part {part}: {last_error}")
            return [], []

        hashtags = parse_response(payload)[: hashtag_limit(settings)]
        if not hashtags:
            _note(log, f"VEED returned no hashtags for {story} part {part}.")
            return [], []
        tags = tags_from_hashtags(hashtags)
        if held:
            cache[key] = {
                "story": story,
                "part": part,
                "keywords": keywords,
                "hashtags": hashtags,
                "tags": tags,
                "generated_at": store.now_iso(),
            }
            store.write_json(cache_path, cache)
        return hashtags, tags


def enrich_metadata(
    paths: cfg.Paths,
    settings: dict[str, Any],
    story: str,
    *,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Add generated hashtags/tags to one story's ``shorts/metadata.json``.

    The library's metadata is updated in place so the UI, flow and the upload
    view all see the same titles, descriptions, hashtags and tags.  Existing
    hashtags are kept; generated ones are appended only when missing.
    """

    metadata = store.load_clip_metadata(paths, story)
    if not isinstance(metadata, dict):
        return {}
    clips = metadata.get("clips")
    if not isinstance(clips, list) or not clips:
        return metadata

    credit = cfg.as_bool(settings.get("credit_source_channel"), True)
    channel, source_url = source_info(paths, story) if credit else ("", "")

    updated: list[dict[str, Any]] = []
    for clip in clips:
        if not isinstance(clip, dict):
            updated.append(clip)
            continue
        part = int(clip.get("part") or 0)
        title = str(clip.get("title") or "")
        hook = str(clip.get("hook") or "")
        description = str(clip.get("description") or "")
        caption = str(clip.get("tiktok_caption") or description)

        hashtags = normalize_list(clip.get("hashtags"), hashtags=True)
        tags = normalize_list(clip.get("tags"))
        source = str(clip.get("hashtags_source") or "")
        # A clip that only has hashtags scraped from OpenShorts' text still
        # needs one VEED attempt.  ``hashtags_source`` prevents a successful
        # generation from being repeated on every upload run.
        if source != "veed" and enabled(settings):
            generated, generated_tags = generate_for_clip(
                paths,
                settings,
                story=story,
                part=part,
                title=title,
                hook=hook,
                channel=channel,
                log=log,
            )
            hashtags = merge_unique(hashtags, generated)
            tags = merge_unique(tags, generated_tags, tags_from_hashtags(hashtags))
            if generated:
                source = "veed"

        if credit and channel:
            # Keep the source credit first so it survives a tight hashtag cap.
            token = channel_hashtag(channel)
            hashtags = merge_unique([token] if token else [], hashtags)
            tags = merge_unique([channel_handle(channel)], tags)

        if not hashtags:
            # Provider down (or generation disabled): still remember the
            # hashtags OpenShorts already wrote, so the Tags field works.
            hashtags = extract_hashtags(f"{description} {caption}")
            tags = merge_unique(tags, tags_from_hashtags(hashtags))

        record = dict(clip)
        record["title"] = credit_title(title, channel if credit else "")
        if hashtags:
            record["hashtags"] = hashtags[: hashtag_limit(settings)]
            record["hashtags_source"] = source or "description"
        if tags:
            record["tags"] = tags[: hashtag_limit(settings)]
        record["description"] = append_hashtags(
            credit_description(description, channel if credit else "", source_url if credit else ""),
            hashtags,
        )
        record["tiktok_caption"] = append_hashtags(
            credit_description(caption, channel if credit else "", source_url if credit else ""),
            hashtags,
        )
        updated.append(record)

    # Re-read just before writing: the clip worker can finish another chunk
    # while we were calling VEED.  Merge by part instead of replacing blindly.
    fresh = store.load_clip_metadata(paths, story) or metadata
    fresh_clips = fresh.get("clips")
    if not isinstance(fresh_clips, list):
        fresh_clips = []
    for record in updated:
        part = record.get("part")
        for index, current in enumerate(fresh_clips):
            if isinstance(current, dict) and current.get("part") == part:
                fresh_clips[index] = record
                break
        else:
            fresh_clips.append(record)
    fresh["clips"] = fresh_clips
    if credit:
        if channel:
            fresh["source_channel"] = channel
        if source_url:
            fresh["source_url"] = source_url
    store.write_json(store.metadata_path(paths, story), fresh)
    return fresh
