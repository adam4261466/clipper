"""Find popular videos for a Clipper account and queue them for clipping.

Discovery and stats use the same mechanism as accounts-dashboard's
"Refresh stats": a temporary Chrome tab (CDP) is opened in that account's
YouTube profile, YouTube pages are navigated, and small JS snippets read
``ytInitialData`` / ``ytInitialPlayerResponse``.  No YouTube API key is
involved.

Two discovery modes are supported:

* Default (legacy) / gaming accounts keep the original live path:
  ``youtube.com/gaming/games`` -> "Top live games" -> live hubs -> watch pages.
* Any brand with a ``scout_search_query`` (for example podcast) uses a YouTube
  search for that phrase, then opens only the best result pages for full stats.
  An optional ``scout_language`` sets that search's YouTube locale.

Both modes end in the same filter/rank/enqueue flow, scoped to the selected
account's data folder and CDP profile.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import config as cfg
import pipeline
import store

LogFn = Callable[[str], None]

CDP_HELPER = cfg.PROJECT_ROOT / "scout_cdp.mjs"
TOP_LIVE_GAMES_URL = "https://www.youtube.com/gaming/games"
YOUTUBE_SEARCH_URL = "https://www.youtube.com/results"
YOUTUBE_HOME = "https://www.youtube.com"

# Preferred language for a brand's YouTube search.  YouTube's web search no
# longer exposes a reliable language filter, so this sets `hl` (interface and
# relevance language) plus a matching `gl` region.  Empty = leave YouTube's own
# locale alone.
SCOUT_LANGUAGES: dict[str, tuple[str, str]] = {
    "en": ("English", "us"),
    "ar": ("Arabic", "sa"),
    "es": ("Spanish", "es"),
    "fr": ("French", "fr"),
    "de": ("German", "de"),
    "pt": ("Portuguese", "br"),
    "hi": ("Hindi", "in"),
    "it": ("Italian", "it"),
    "ja": ("Japanese", "jp"),
    "ko": ("Korean", "kr"),
    "ru": ("Russian", "ru"),
    "tr": ("Turkish", "tr"),
    "id": ("Indonesian", "id"),
    "ur": ("Urdu", "pk"),
}

# A native-script hint makes YouTube favour videos actually in that language,
# not just pages about the language.  The watch-page filter below enforces it.
SCOUT_LANGUAGE_HINTS: dict[str, str] = {
    "en": "English",
    "ar": "العربية",
    "es": "español",
    "fr": "français",
    "de": "deutsch",
    "pt": "português",
    "hi": "हिन्दी",
    "it": "italiano",
    "ja": "日本語",
    "ko": "한국어",
    "ru": "русский",
    "tr": "türkçe",
    "id": "bahasa Indonesia",
    "ur": "اردو",
}

# Small stop-word sets for a lightweight local language check.  This is not a
# full language detector, but it reliably rejects the common wrong-language
# results that YouTube still returns after locale and query hints.
_LANGUAGE_WORDS: dict[str, str] = {
    "en": "the and you for with this that from are was were why what how your our but not no about into they them his her has have will can just here there english",
    "ar": "في من على إلى عن مع هذا هذه التي الذي كان كانت ما لا كيف لماذا",
    "es": "el la los las y en con por para que de un una es se no su al como más pero cuando donde",
    "fr": "le la les et en avec pour dans est une un des du au que qui ne pas sur plus mais quand où",
    "de": "der die das und mit für auf ist ein eine den dem des nicht sich auch als aber wenn",
    "pt": "o a os as e em com para de que um uma não se por mais como está mas quando onde",
    "hi": "से में के की और है था थी यह वह क्या कैसे नहीं लिए लिए हम आप",
    "it": "il lo la i gli le e in con per di che un una non si come più ma quando dove",
    "ja": "これはのではありませんましたですからまでにも",
    "ko": "이 것은 그리고 에서 입니다 않습니다 그러나 또는",
    "ru": "и в на с для что это как не от по он она они был была или но",
    "tr": "ve bir için ile bu da de olarak daha çok ne nasıl neden yok var ama",
    "id": "dan yang untuk dengan ini itu tidak dari akan ada pada sebagai lebih tapi",
    "ur": "میں سے کی کے اور ہے ہیں نہیں کیا کیوں کیسے لیکن",
}

_SCRIPT_RANGES = (
    ("arabic", re.compile(r"[\u0600-\u06ff\u0750-\u077f]")),
    ("devanagari", re.compile(r"[\u0900-\u097f]")),
    ("kana", re.compile(r"[\u3040-\u30ff]")),
    ("hangul", re.compile(r"[\uac00-\ud7af]")),
    ("cyrillic", re.compile(r"[\u0400-\u04ff]")),
)

_SCRIPT_LANGUAGES = {
    "arabic": {"ar", "ur"},
    "devanagari": {"hi"},
    "kana": {"ja"},
    "hangul": {"ko"},
    "cyrillic": {"ru"},
}

# The "Top live games" shelf on /gaming/games.  Each gameCardRenderer carries
# the game name, "NNK watching worldwide" and the URL of its Live hub.
EXTRACT_TOP_GAMES = r"""
(() => {
  const out = [];
  function txt(value) {
    if (value == null) return '';
    if (typeof value === 'string') return value.trim().replace(/\s+/g, ' ');
    if (value.simpleText != null) return txt(value.simpleText);
    if (value.content != null) return txt(value.content);
    if (Array.isArray(value.runs)) return value.runs.map(r => r.text || '').join('').trim().replace(/\s+/g, ' ');
    return '';
  }
  function findShelf(node) {
    if (!node || typeof node !== 'object') return null;
    if (Array.isArray(node)) {
      for (const item of node) { const hit = findShelf(item); if (hit) return hit; }
      return null;
    }
    const shelf = node.shelfRenderer;
    if (shelf && /top live games/i.test(txt(shelf.title))) return shelf;
    for (const key of Object.keys(node)) {
      if (key === 'shelfRenderer') continue;
      const hit = findShelf(node[key]);
      if (hit) return hit;
    }
    return null;
  }
  try {
    const shelf = findShelf(window.ytInitialData || {});
    const items = (shelf && shelf.content && shelf.content.gridRenderer && shelf.content.gridRenderer.items) || [];
    for (const entry of items) {
      const card = entry.gameCardRenderer && entry.gameCardRenderer.game &&
        entry.gameCardRenderer.game.gameDetailsRenderer;
      if (!card) continue;
      const name = txt(card.title);
      let url = '';
      const md = card.endpoint && card.endpoint.commandMetadata &&
        card.endpoint.commandMetadata.webCommandMetadata;
      if (md && md.url) url = md.url;
      if (!url && card.endpoint && card.endpoint.browseEndpoint) {
        url = '/channel/' + card.endpoint.browseEndpoint.browseId + '/live';
      }
      if (url && url.charAt(0) === '/') url = 'https://www.youtube.com' + url;
      if (!name || !url || url.indexOf('/live') < 0) continue;
      out.push({name: name, viewers: txt(card.liveViewersText), url: url});
    }
  } catch (e) {}
  return JSON.stringify(out.slice(0, 50));
})()
"""

# ytInitialData uses several renderer shapes over time; collect all we know.
EXTRACT_LIST = r"""
(() => {
  const out = [];
  const seen = new Set();
  function txt(value) {
    if (value == null) return '';
    if (typeof value === 'string') return value.trim().replace(/\s+/g, ' ');
    if (value.simpleText != null) return txt(value.simpleText);
    if (value.content != null) return txt(value.content);
    if (Array.isArray(value.runs)) return value.runs.map(r => r.text || '').join('').trim().replace(/\s+/g, ' ');
    return '';
  }
  function add(id, title, length, published, views, channel, isShort) {
    if (!id || seen.has(id)) return;
    seen.add(id);
    out.push({
      id: id,
      title: (title || '').slice(0, 200),
      url: 'https://www.youtube.com/watch?v=' + id,
      length: length || '',
      published: published || '',
      views: views || '',
      channel: channel || '',
      is_short: !!isShort
    });
  }
  function inspect(node) {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) { for (const item of node) inspect(item); return; }
    const r = node.videoRenderer || node.gridVideoRenderer ||
      (node.richItemContent && node.richItemContent.videoRenderer) ||
      (node.content && node.content.videoRenderer) || node.videoLockupViewModel;
    if (r) {
      const id = r.videoId || r.contentId || '';
      const meta = r.metadata && r.metadata.lockupMetadataViewModel || {};
      const rows = meta.metadata && meta.metadata.contentMetadataViewModel &&
        meta.metadata.contentMetadataViewModel.metadataRows || [];
      const parts = rows.length && rows[0].metadataParts || [];
      const detail = (r.detailedMetadataSnippets && r.detailedMetadataSnippets[0] &&
        r.detailedMetadataSnippets[0].snippetText) || {};
      add(
        id,
        txt(r.title) || txt(meta.title),
        txt(r.lengthText) || txt(parts[0] && parts[0].text) || txt(parts[2] && parts[2].text),
        txt(r.publishedTimeText) || txt(parts[1] && parts[1].text),
        txt(r.viewCountText) || txt(r.detailedMetadataSnippets && r.detailedMetadataSnippets[0] && r.detailedMetadataSnippets[0].snippetText) || txt(detail),
        txt(r.ownerText) || txt(r.longBylineText) || txt(r.shortBylineText) || txt(meta.title),
        false
      );
    }
    if (node.reelItemRenderer) {
      const reel = node.reelItemRenderer;
      add(reel.videoId, txt(reel.headline) || txt(reel.videoId), '', '', '', '', true);
    }
    for (const key of Object.keys(node)) {
      if (key === 'videoRenderer' || key === 'gridVideoRenderer' || key === 'reelItemRenderer') continue;
      inspect(node[key]);
    }
  }
  try { inspect(window.ytInitialData || {}); } catch (e) {}
  if (!out.length) {
    try {
      const anchors = Array.from(document.querySelectorAll('a[href*="/watch?v="], a[href*="/shorts/"]'));
      for (const a of anchors) {
        const href = a.href || '';
        let id = '';
        const short = href.match(/\/shorts\/([A-Za-z0-9_-]{6,})/);
        const watch = href.match(/[?&]v=([A-Za-z0-9_-]{6,})/);
        if (short) id = short[1];
        else if (watch) id = watch[1];
        if (!id) continue;
        add(id, (a.textContent || a.getAttribute('title') || '').trim().replace(/\s+/g, ' '), '', '', '', '', !!short);
      }
    } catch (e) {}
  }
  return JSON.stringify(out.slice(0, 100));
})()
"""

# Same watch-page extraction as accounts-dashboard, plus duration, channel,
# subscriber count and an ISO publish date for velocity scoring.
EXTRACT_WATCH = r"""
(() => {
  function txt(el) { return (el ? (el.textContent || el.innerText || '') : '').trim().replace(/\s+/g, ' '); }
  function numFrom(s) {
    if (!s) return null;
    const t = String(s).replace(/,/g, '').trim();
    const m = t.match(/([\d.]+)\s*([KMBkmb])?/);
    if (!m) return null;
    let n = parseFloat(m[1]);
    const suf = (m[2] || '').toUpperCase();
    if (suf === 'K') n *= 1e3;
    else if (suf === 'M') n *= 1e6;
    else if (suf === 'B') n *= 1e9;
    return Math.round(n);
  }
  const player = window.ytInitialPlayerResponse || {};
  const yd = window.ytInitialData || {};
  const details = player.videoDetails || {};
  const micro = player.microformat && player.microformat.playerMicroformatRenderer || {};
  let title = details.title || txt(document.querySelector('h1.ytd-watch-metadata yt-formatted-string, h1 yt-formatted-string, meta[name="title"]')) || '';
  let views = numFrom(details.viewCount);
  let likes = null;
  let comments = null;
  let published = micro.publishDate || micro.uploadDate || '';
  let publishedText = '';
  let subscribers = null;
  let duration = details.lengthSeconds ? Number(details.lengthSeconds) : null;
  if (!duration && player.streamingData && player.streamingData.approxDurationMs)
    duration = Math.round(Number(player.streamingData.approxDurationMs) / 1000);
  let channel = details.author || '';

  try {
    const primary = (yd.contents && yd.contents.twoColumnWatchNextResults &&
      yd.contents.twoColumnWatchNextResults.results &&
      yd.contents.twoColumnWatchNextResults.results.results &&
      yd.contents.twoColumnWatchNextResults.results.results.contents || [])
      .filter(c => c.videoPrimaryInfoRenderer || c.videoSecondaryInfoRenderer);
    for (const block of primary) {
      const p = block.videoPrimaryInfoRenderer || {};
      if (p.viewCount && p.viewCount.videoViewCountRenderer) {
        const v = p.viewCount.videoViewCountRenderer.viewCount;
        views = views === null ? numFrom(v && (v.simpleText || v.accessibility)) : views;
      }
      if (p.dateText) publishedText = txt(p.dateText) || publishedText;
      const s = block.videoSecondaryInfoRenderer || {};
      const owner = s.owner && s.owner.videoOwnerRenderer || {};
      if (owner.subscriberCountText) subscribers = numFrom(owner.subscriberCountText.simpleText || owner.subscriberCountText.accessibility);
      if (owner.title) channel = channel || txt(owner.title);
    }
  } catch (e) {}

  try {
    const likeBtn = document.querySelector('like-button-view-model button, button[aria-label*="like"], ytd-toggle-button-renderer button[aria-label*="like"]');
    const al = likeBtn ? (likeBtn.getAttribute('aria-label') || '') : '';
    const lm = al.match(/([\d,.KMBkmb]+)\s*like/i);
    if (lm) likes = numFrom(lm[1]);
    if (likes === null) {
      const likeText = document.querySelector('like-button-view-model .yt-spec-button-shape-next__button-text-content, #top-level-buttons-computed button[aria-label*="like"] #text');
      likes = numFrom(txt(likeText));
    }
  } catch (e) {}

  try {
    for (const panel of yd.engagementPanels || []) {
      const header = panel.engagementPanelSectionListRenderer &&
        panel.engagementPanelSectionListRenderer.header &&
        panel.engagementPanelSectionListRenderer.header.engagementPanelTitleHeaderRenderer;
      if (!header) continue;
      const title = txt(header.title);
      if (!/comment/i.test(title)) continue;
      const ctx = (header.contextualInfo && header.contextualInfo.runs || []).map(r => r.text || '').join('');
      comments = numFrom(ctx);
      if (comments !== null) break;
    }
    if (comments === null) {
      const ce = document.querySelector('ytd-comments-header-renderer #count .count-text, h2#count yt-formatted-string span');
      comments = numFrom(txt(ce));
    }
  } catch (e) {}

  // Live streams report lengthSeconds=0; the start timestamp is what tells us
  // how much of the stream is already on air and therefore clippable.
  const topLive = player.liveBroadcastDetails || {};
  const microLive = micro.liveBroadcastDetails || {};
  const isLive = details.isLive === true || microLive.isLiveNow === true || topLive.isLiveNow === true;
  const liveStarted = microLive.startTimestamp || topLive.startTimestamp || '';

  return JSON.stringify({
    title: title,
    url: location.href,
    description: ((micro.description || details.shortDescription || '') + '').slice(0, 800),
    views: views,
    likes: likes,
    comments: comments,
    subscribers: subscribers,
    duration: duration,
    published: published,
    published_text: publishedText,
    channel: channel,
    is_live: !!isLive,
    live_started: liveStarted
  });
})()
"""


# --------------------------------------------------------------------------- #
# CDP wrapper (node helper, same shape as accounts-dashboard/server.py)
# --------------------------------------------------------------------------- #

def _run_node(args: list[str], timeout: int = 30) -> str:
    cmd = ["node", str(CDP_HELPER), *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cfg.PROJECT_ROOT),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "node error").strip()[-1000:]
        raise RuntimeError(detail)
    return (proc.stdout or "").strip()


def cdp_open(cdp: str, url: str) -> dict[str, Any]:
    raw = _run_node(["open", json.dumps({"cdp": cdp, "url": url})], timeout=20)
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def cdp_close(cdp: str, target_id: str) -> None:
    try:
        _run_node(["close", json.dumps({"cdp": cdp, "id": target_id})], timeout=15)
    except Exception:  # noqa: BLE001 - closing a tab must never fail a scout run
        pass


def cdp_navigate(ws: str, url: str, timeout_ms: int = 25000) -> None:
    raw = _run_node(
        ["navigate", json.dumps({"ws": ws, "url": url, "timeoutMs": timeout_ms})],
        timeout=max(35, timeout_ms // 1000 + 10),
    )
    try:
        result = json.loads(raw) if raw else {}
    except ValueError:
        result = {}
    if result.get("error"):
        raise RuntimeError(str(result["error"]))


def cdp_eval(ws: str, expression: str, timeout_ms: int = 15000) -> Any:
    raw = _run_node(
        ["eval", json.dumps({"ws": ws, "expression": expression, "timeoutMs": timeout_ms})],
        timeout=max(30, timeout_ms // 1000 + 10),
    )
    try:
        msg = json.loads(raw) if raw else {}
    except ValueError:
        return None
    if "exceptionDetails" in msg:
        raise RuntimeError(str(msg["exceptionDetails"])[:500])
    return msg.get("result", {}).get("result", {}).get("value")


def wait_for_value(ws: str, expression: str, *, timeout_s: float = 20.0, poll_s: float = 1.0) -> Any:
    deadline = time.monotonic() + timeout_s
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = cdp_eval(ws, expression, timeout_ms=8000)
            if isinstance(last, str) and last.strip() not in ("", "[]", "{}"):
                return last
            if isinstance(last, (list, dict)) and last:
                return last
        except Exception:  # noqa: BLE001 - page may still be rendering
            pass
        time.sleep(poll_s)
    return last


def _open_scout_tab(settings: dict[str, Any], cdp: str, url: str, log: LogFn | None) -> dict[str, Any]:
    """Open the scratch tab, starting the YouTube Chrome profile if needed."""

    try:
        return cdp_open(cdp, url)
    except Exception as first_error:  # noqa: BLE001 - profile may be closed
        if not cfg.as_bool(settings.get("scout_auto_start_chrome"), True):
            raise RuntimeError(
                f"Cannot reach the Clipper YouTube Chrome profile at {cdp}. "
                f"Start it with `py -3.13 clipper.py login youtube` first. ({first_error})"
            ) from first_error
        if log:
            log(f"Scout Chrome profile is down; starting it at {cdp} ...")
        try:
            import upload

            upload.open_login(settings, ["youtube"], log=log)
        except Exception as start_error:  # noqa: BLE001
            raise RuntimeError(
                f"Cannot start the Clipper YouTube Chrome profile at {cdp}: {start_error}"
            ) from start_error
        try:
            return cdp_open(cdp, url)
        except Exception as retry_error:  # noqa: BLE001
            raise RuntimeError(
                f"Chrome started but {cdp} is still unreachable: {retry_error}"
            ) from retry_error


def _json_value(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return None


# --------------------------------------------------------------------------- #
# Parsing helpers (pure functions, unit-tested offline)
# --------------------------------------------------------------------------- #

_RELATIVE_UNITS = {
    "second": 1 / 3600,
    "minute": 1 / 60,
    "hour": 1,
    "day": 24,
    "week": 24 * 7,
    "month": 24 * 30,
    "year": 24 * 365,
}
_RELATIVE_RE = re.compile(
    r"(\d+)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?|mos?|years?|yrs?|y)\s*ago",
    re.IGNORECASE,
)


def _unit_key(token: str) -> str:
    text = str(token).lower()
    if text.startswith("sec") or text == "s":
        return "second"
    if text.startswith("min") or text == "m":
        return "minute"
    if text.startswith("hour") or text.startswith("hr") or text == "h":
        return "hour"
    if text.startswith("day") or text == "d":
        return "day"
    if text.startswith("week") or text == "w":
        return "week"
    if text.startswith("month") or text.startswith("mo"):
        return "month"
    return "year"


_ABSOLUTE_FORMATS = (
    "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%m/%d/%Y",
)


def parse_duration(value: Any) -> float:
    """Seconds from ``lengthSeconds`` or an ``MM:SS`` / ``HH:MM:SS`` label."""

    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip()
    if re.fullmatch(r"\d+", text):
        return float(text)
    parts = text.split(":")
    if 2 <= len(parts) <= 3 and all(part.isdigit() for part in parts):
        total = 0.0
        for part in parts:
            total = total * 60 + int(part)
        return total
    return 0.0


def parse_published(iso: Any, text: Any, *, now: datetime | None = None) -> datetime | None:
    """Turn an ISO date or "Streamed 3 days ago" into an aware datetime."""

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    raw = str(iso or "").strip()
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    label = str(text or "")
    match = _RELATIVE_RE.search(label)
    if match:
        hours = int(match.group(1)) * _RELATIVE_UNITS[_unit_key(match.group(2))]
        return now - timedelta(hours=hours)
    label = re.sub(r"^(streamed|premiered|uploaded)\s+", "", label, flags=re.IGNORECASE).strip()
    for fmt in _ABSOLUTE_FORMATS:
        try:
            parsed = datetime.strptime(label, fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


_COUNT_RE = re.compile(r"([\d.,]+)\s*([KMBkmb])?")


def parse_count(value: Any) -> float:
    """Parse "1.2M views" / "248,960 views" / "3 watching" into a number."""

    if isinstance(value, (int, float)):
        return float(value)
    match = _COUNT_RE.search(str(value or "").replace(",", ""))
    if not match:
        return 0.0
    number = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").upper()
    if suffix == "K":
        number *= 1e3
    elif suffix == "M":
        number *= 1e6
    elif suffix == "B":
        number *= 1e9
    return number


def listing_age_hours(value: Any, *, now: datetime | None = None) -> float:
    """Conservative age from a listing label such as "2d ago".

    YouTube rounds: "2d ago" really means anywhere in 48–72 h.  Treating it as
    exactly 48 h let old videos through the freshness filter and crowded out
    today's smaller uploads.
    """

    now = now or datetime.now(timezone.utc)
    label = str(value or "")
    match = _RELATIVE_RE.search(label)
    if match:
        count = int(match.group(1))
        unit = _unit_key(match.group(2))
        if unit == "day":
            return count * 24 + 12
        if unit == "week":
            return count * 24 * 7 + 84
        if unit == "month":
            return count * 24 * 30 + 360
        return count * _RELATIVE_UNITS[unit]
    published = parse_published("", label, now=now)
    if published:
        return max(0.0, (now - published).total_seconds() / 3600)
    return 24.0


def list_pre_score(item: dict[str, Any], *, now: datetime | None = None) -> float:
    """Cheap ranking from the listing page, used to pick which watch pages to
    open when there are more candidates than ``scout_max_candidates``."""

    views = parse_count(item.get("views"))
    age = listing_age_hours(item.get("published"), now=now)
    # Strongly prefer fresh uploads; a 3-day-old mega-hit must not crowd out a
    # 17-hour-old video that is still climbing.
    return math.log1p(views) - max(0.0, age - 24.0) / 6.0 + (0.5 if age <= 24 else 0.0)


_GAMING_TERMS = (
    "gaming", "gameplay", "gamer", "gta", "grand theft", "fortnite", "minecraft",
    "roblox", "call of duty", "valorant", "esports", "speedrun", "playthrough",
    "walkthrough", "stream", "ps5", "ps4", "xbox", "nintendo", "steam",
    "gamepass", "twitch", "rocket league", "ea fc", "nba2k", "madden",
)


def is_gaming_topic(item: dict[str, Any]) -> bool:
    """Broad topic guard: no game whitelist, just 'is this about games?'."""

    text = " ".join(str(item.get(key) or "") for key in ("title", "channel")).lower()
    return any(term in text for term in _GAMING_TERMS)


def parse_clock(value: Any, default: tuple[int, int] = (9, 0)) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not match:
        return default
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return default
    return hour, minute


def percentile_ranks(values: list[float]) -> list[float]:
    """Rank 0..1 with ties averaged; keeps wildly different scales comparable."""

    if not values:
        return []
    if len(values) == 1:
        return [1.0]
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index
        while end + 1 < len(order) and values[order[end + 1]] == values[order[index]]:
            end += 1
        rank = (index + end) / 2 / (len(order) - 1)
        for position in range(index, end + 1):
            ranks[order[position]] = rank
        index = end + 1
    return ranks


def rank_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add ``score`` to each live candidate using viewers, game and quality."""

    if not candidates:
        return []
    metrics = {
        # Concurrent viewers are the truest "trending now" signal for a live
        # stream; fall back to views/hour for a stream that ended mid-scout.
        "viewers": [
            math.log1p(float(item.get("live_viewers") or item.get("views_per_hour") or 0))
            for item in candidates
        ],
        # A stream inside a huge live game has a deeper highlight pool.
        "game": [math.log1p(float(item.get("game_viewers") or 0)) for item in candidates],
        "likes": [float(item.get("like_ratio") or 0) for item in candidates],
        "channel": [math.log1p(float(item.get("subscribers") or 0)) for item in candidates],
    }
    weights = {"viewers": 0.5, "game": 0.2, "likes": 0.15, "channel": 0.15}
    ranks = {name: percentile_ranks(values) for name, values in metrics.items()}
    for index, item in enumerate(candidates):
        score = sum(weights[name] * ranks[name][index] for name in weights)
        item["score"] = round(score, 4)
    return sorted(
        candidates,
        key=lambda item: (
            float(item.get("score") or 0),
            float(item.get("live_viewers") or item.get("views_per_hour") or 0),
        ),
        reverse=True,
    )


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

def scout_query(settings: dict[str, Any]) -> str:
    """Search phrase for a brand's popular-video finder.

    Legacy (no ``account_id``) always keeps the original live-games scout, even
    though the base settings still carry the old ``gaming`` example query.
    """

    if not str(settings.get("account_id") or "").strip():
        return ""
    return str(settings.get("scout_search_query") or "").strip()


def is_search_scout(settings: dict[str, Any]) -> bool:
    """True when this account finds popular videos by content focus."""

    return bool(scout_query(settings))


def scout_language(settings: dict[str, Any]) -> str:
    """Normalised language code for this account's YouTube search."""

    raw = str(settings.get("scout_language") or "").strip().lower().replace("_", "-")
    if not raw or raw in {"auto", "any", "none", "default"}:
        return ""
    code = raw.split("-", 1)[0]
    if code in SCOUT_LANGUAGES:
        return code
    for key, (label, _) in SCOUT_LANGUAGES.items():
        if raw == label.lower():
            return key
    return ""


def scout_language_info(settings: dict[str, Any]) -> dict[str, str]:
    """Code, label and region used by the popular-video finder."""

    code = scout_language(settings)
    if not code:
        return {"code": "", "label": "Auto", "region": ""}
    label, region = SCOUT_LANGUAGES[code]
    return {"code": code, "label": label, "region": region}


def language_matches(item: dict[str, Any], code: str) -> bool:
    """Cheap local check that a candidate fits the chosen search language.

    YouTube's web UI no longer offers a dependable language filter, so the
    scout adds a native-language hint to the query and then drops results whose
    title/channel/description clearly belong to another language.  Unknown or
    mixed-language rows are kept; only confident mismatches are removed.
    """

    if not code:
        return True

    title = str(item.get("title") or "")
    text = " ".join(
        (
            title,
            title,
            str(item.get("channel") or ""),
            str(item.get("description") or "")[:800],
        )
    )
    lower = text.lower()

    script = ""
    script_hits = 0
    for name, pattern in _SCRIPT_RANGES:
        hits = len(pattern.findall(text))
        if hits > script_hits:
            script, script_hits = name, hits
    if script and code not in _SCRIPT_LANGUAGES.get(script, set()):
        return False
    if script in {"arabic", "devanagari", "kana", "hangul", "cyrillic"}:
        return True

    words = re.findall(r"[^\W\d_]+", lower, flags=re.UNICODE)
    scores = {
        lang: sum(1 for word in words if word in set(terms.split()))
        for lang, terms in _LANGUAGE_WORDS.items()
    }
    wanted = scores.get(code, 0)
    best_other = max((value for lang, value in scores.items() if lang != code), default=0)
    if wanted == 0:
        return best_other == 0
    return wanted >= max(1, best_other)


def source_urls(settings: dict[str, Any]) -> list[str]:
    """Discovery page for this account: search results or Top live games."""

    query = scout_query(settings)
    if query:
        params: dict[str, str] = {"search_query": query}
        language = scout_language_info(settings)
        if language["code"]:
            hint = SCOUT_LANGUAGE_HINTS.get(language["code"], "")
            if hint and hint.lower() not in query.lower():
                params["search_query"] = query + " " + hint
            params["hl"] = language["code"]
            params["gl"] = language["region"]
        return [YOUTUBE_SEARCH_URL + "?" + urllib.parse.urlencode(params)]
    return [TOP_LIVE_GAMES_URL]


def parse_search_listing(
    items: Any,
    query: str,
    *,
    skip_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Turn YouTube search results into ranked discovery rows."""

    seen = set(skip_ids or ())
    found: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        video_id = str(item.get("id") or "").strip()
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        row = dict(item)
        row.update(
            {
                "game": query,
                "game_rank": 0,
                "game_viewers": 0.0,
                "live_viewers": 0.0,
                "listing_views": parse_count(item.get("views")),
                "list_score": list_pre_score(item),
            }
        )
        found.append(row)
    return found


def parse_top_games(items: Any, *, limit: int = 5) -> list[dict[str, Any]]:
    """Turn JS-extracted game cards into unique live-hub URLs, viewers first."""

    games: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if url.startswith("/"):
            url = YOUTUBE_HOME + url
        clean = url.split("?")[0].rstrip("/")
        if not name or not clean.startswith("https://www.youtube.com/") or "/live" not in clean:
            continue
        if clean in seen:
            continue
        seen.add(clean)
        games.append(
            {
                "name": name,
                "url": clean,
                "viewers": str(item.get("viewers") or "").strip(),
                "viewer_count": parse_count(item.get("viewers")),
                "rank": len(games) + 1,
            }
        )
    games.sort(key=lambda game: game["viewer_count"], reverse=True)
    for index, game in enumerate(games, 1):
        game["rank"] = index
    return games[: max(1, limit)]


def _video_id(url: str) -> str:
    match = re.search(r"[?&]v=([A-Za-z0-9_-]{6,})", url or "")
    return match.group(1) if match else ""


def collect_candidates(
    settings: dict[str, Any],
    *,
    limit: int,
    skip_ids: set[str] | None = None,
    log: LogFn | None = None,
) -> list[dict[str, Any]]:
    """Discover candidate videos, then read full stats from their watch pages."""

    cdp = str(settings.get("scout_cdp_url") or "").strip() or str(
        settings.get("youtube_cdp_url") or "http://127.0.0.1:9231"
    )
    query = scout_query(settings)
    discovered: list[dict[str, Any]] = []
    # Keep dedupe local to this pass.  Seeding it with the persistent `seen`
    # list made repeat clicks discard every scraped video and then report
    # "No YouTube results found", although YouTube returned results fine.
    # Freshness is decided in run_scout(), which reports "nothing new" cleanly.
    seen_ids: set[str] = set()
    tab: dict[str, Any] = {}
    ws = ""
    try:
        tab = _open_scout_tab(settings, cdp, source_urls(settings)[0], log)
        ws = str(tab.get("webSocketDebuggerUrl") or "")
        if not ws:
            raise RuntimeError(f"No webSocketDebuggerUrl from {cdp}.")

        time.sleep(1.5)
        if query:
            raw = wait_for_value(ws, EXTRACT_LIST, timeout_s=25.0, poll_s=2.0)
            discovered = parse_search_listing(
                _json_value(raw) or [], query, skip_ids=seen_ids
            )
            if not discovered:
                raise RuntimeError(f"No YouTube results found for {query!r}.")
            if log:
                already = sum(1 for item in discovered if item.get("id") in (skip_ids or ()))
                log(
                    f"Scout search {query!r}: {len(discovered)} result(s)"
                    + (f" ({already} already seen)" if already else "")
                )
        else:
            raw = wait_for_value(ws, EXTRACT_TOP_GAMES, timeout_s=25.0, poll_s=2.0)
            games = parse_top_games(
                _json_value(raw) or [],
                limit=cfg.as_int(settings.get("scout_top_live_games"), 5),
            )
            if not games:
                raise RuntimeError("No 'Top live games' cards found on the Gaming page.")
            if log:
                log(
                    "Scout top live games: "
                    + ", ".join(f"{game['name']} ({game['viewers']})" for game in games)
                )

            for index, game in enumerate(games, 1):
                try:
                    cdp_navigate(ws, game["url"])
                    time.sleep(1.5)
                    raw = wait_for_value(ws, EXTRACT_LIST, timeout_s=20.0, poll_s=2.0)
                    items = _json_value(raw) or []
                    added = 0
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        video_id = str(item.get("id") or "")
                        if not video_id or video_id in seen_ids:
                            continue
                        seen_ids.add(video_id)
                        item["game"] = game["name"]
                        item["game_rank"] = game["rank"]
                        item["game_viewers"] = game["viewer_count"]
                        # On a game's Live hub the listing's view count is the
                        # concurrent "NN watching" number, not total lifetime views.
                        item["live_viewers"] = parse_count(item.get("views"))
                        discovered.append(item)
                        added += 1
                    if log:
                        log(
                            f"Scout game {index}/{len(games)} {game['name']}: "
                            f"{added} live stream(s)"
                        )
                except Exception as exc:  # noqa: BLE001 - one bad hub must not kill the run
                    if log:
                        log(f"Scout game {index}/{len(games)} {game['name']} failed: {exc}")

            if not discovered:
                raise RuntimeError("No live streams found on the Top live games hubs.")

        # Concurrent viewers pick the live pages; fresh popular uploads are
        # ranked by a cheap views/age score.  The rest stay unseen for later.
        score_key = "list_score" if query else "live_viewers"
        discovered.sort(key=lambda item: item.get(score_key, 0.0), reverse=True)
        selected = discovered[:limit]
        if log:
            noun = "search result(s)" if query else "live streams"
            log(f"Scout checking {len(selected)} of {len(discovered)} {noun}")

        candidates: list[dict[str, Any]] = []
        for index, item in enumerate(selected, start=1):
            watch_url = str(item.get("url") or f"https://www.youtube.com/watch?v={item['id']}")
            detail: dict[str, Any] = {}
            try:
                cdp_navigate(ws, watch_url)
                time.sleep(1.5)
                detail = _json_value(wait_for_value(ws, EXTRACT_WATCH, timeout_s=15.0, poll_s=1.0)) or {}
            except Exception as exc:  # noqa: BLE001 - keep the rest of the batch
                if log:
                    log(f"Scout stats failed for {item['id']}: {exc}")
            is_live = bool(detail.get("is_live"))
            started = (
                parse_published(detail.get("live_started"), "")
                if is_live and detail.get("live_started")
                else None
            )
            published = parse_published(
                detail.get("published"), detail.get("published_text") or item.get("published")
            )
            now_utc = datetime.now(timezone.utc)
            if started:
                published = started
            age_hours = (
                max(0.0, (now_utc - published).total_seconds() / 3600) if published else 0.0
            )
            views = detail.get("views")
            views = float(views) if isinstance(views, (int, float)) and views else 0.0
            if not views and query:
                views = float(item.get("listing_views") or parse_count(item.get("views")))
            duration = parse_duration(detail.get("duration") or item.get("length"))
            if started:
                # Lives report lengthSeconds=0; time on air is the amount of
                # footage the downloader can archive and OpenShorts can clip.
                duration = max(0.0, (now_utc - started).total_seconds())
            live_viewers = float(item.get("live_viewers") or 0)
            if not query and not live_viewers:
                live_viewers = parse_count(item.get("views"))
            candidates.append(
                {
                    "id": item["id"],
                    "url": watch_url,
                    "title": str(detail.get("title") or item.get("title") or item["id"]),
                    "channel": str(detail.get("channel") or item.get("channel") or ""),
                    "description": str(detail.get("description") or ""),
                    "game": str(item.get("game") or ""),
                    "game_rank": int(item.get("game_rank") or 0),
                    "game_viewers": float(item.get("game_viewers") or 0),
                    "is_live": is_live,
                    "live_viewers": live_viewers,
                    "duration": duration,
                    "views": views,
                    "likes": float(detail.get("likes") or 0),
                    "comments": float(detail.get("comments") or 0),
                    "subscribers": float(detail.get("subscribers") or 0),
                    "published": published.isoformat() if published else "",
                    "age_hours": round(age_hours, 2),
                    "views_per_hour": round(views / max(age_hours, 1.0), 2),
                    "like_ratio": round((float(detail.get("likes") or 0) / views), 5) if views else 0.0,
                }
            )
            if log and index % 5 == 0:
                log(f"Scout stats {index}/{len(selected)}")
        return candidates
    finally:
        if tab.get("id"):
            cdp_close(cdp, str(tab["id"]))


def eligible_candidates(
    candidates: list[dict[str, Any]],
    *,
    max_age_hours: float,
    min_duration_seconds: float,
    max_duration_seconds: float = 0.0,
) -> list[dict[str, Any]]:
    """Keep fresh, long-enough-but-not-enormous videos with real view counts."""

    return [
        item for item in candidates
        if item.get("views", 0) > 0
        and item.get("duration", 0) >= min_duration_seconds
        and (not max_duration_seconds or item.get("duration", 0) <= max_duration_seconds)
        and 0 < item.get("age_hours", 0) <= max_age_hours
    ]


# --------------------------------------------------------------------------- #
# State, locking and scheduling
# --------------------------------------------------------------------------- #

@contextlib.contextmanager
def _scout_lock(path: Path) -> Any:
    """Cross-process lock so two workers never scout at the same time."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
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
        try:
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


def state_path(settings: dict[str, Any]) -> Path:
    return cfg.paths_for(settings).state / "scout.json"


def load_state(settings: dict[str, Any]) -> dict[str, Any]:
    state = store.read_json(state_path(settings), {}) or {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("seen", {})
    state.setdefault("picked", {})
    state.setdefault("last_report", [])
    return state


def save_state(settings: dict[str, Any], state: dict[str, Any]) -> None:
    # Keep the file small even after months of daily runs.
    seen = state.get("seen") or {}
    if len(seen) > 5000:
        state["seen"] = dict(list(seen.items())[-5000:])
    picked = state.get("picked") or {}
    if len(picked) > 500:
        state["picked"] = dict(list(picked.items())[-500:])
    store.write_json(state_path(settings), state)


def scout_due(now: datetime, at: tuple[int, int], state: dict[str, Any], retry_seconds: float) -> bool:
    """True when today's run has not succeeded yet (or an error is retryable)."""

    today = now.strftime("%Y-%m-%d")
    last_run = str(state.get("last_run") or "")
    if last_run == today:
        if not state.get("error"):
            return False
        try:
            ran = datetime.fromisoformat(str(state.get("ran_at") or ""))
        except ValueError:
            return True
        return (now - ran).total_seconds() >= retry_seconds
    target = now.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    return now >= target


def run_scout(
    settings: dict[str, Any] | None = None,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    force: bool = False,
    ignore_seen: bool | None = None,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Discover, rank and queue one daily batch.  Returns a short summary.

    ``force`` (used by the UI's Start / Run now and by ``scout --force``) also
    ignores the persistent ``seen`` list, so an explicit click can queue the
    best eligible videos again.  The unattended daily scheduler keeps the seen
    guard and never re-queues the same discovery.
    """
    if ignore_seen is None:
        ignore_seen = force

    settings = settings or cfg.load_settings()
    ctx = pipeline.PipelineContext(settings)
    now = datetime.now()
    batch = cfg.as_int(limit if limit is not None else settings.get("scout_batch_size"), 5)
    batch = max(1, batch)
    if not dry_run and not force:
        state = load_state(settings)
        at = parse_clock(settings.get("scout_run_at"))
        retry = max(60.0, cfg.as_float(settings.get("scout_retry_minutes"), 60.0) * 60.0)
        if not scout_due(now, at, state, retry):
            return {"skipped": True, "reason": "already ran today", "picked": []}

    with _scout_lock(ctx.paths.state / "scout.lock"):
        state = load_state(settings)
        existing = {
            _video_id(str(job.get("url") or ""))
            for job in ctx.store.all()
            if _video_id(str(job.get("url") or ""))
        }
        skip_ids = existing | set(state.get("picked") or {})
        if not dry_run and not ignore_seen:
            skip_ids |= set(state.get("seen") or {})
        try:
            candidates = collect_candidates(
                settings,
                limit=max(batch * 6, cfg.as_int(settings.get("scout_max_candidates"), 30)),
                skip_ids=skip_ids,
                log=log,
            )
            wanted_language = scout_language(settings)
            if wanted_language:
                before = len(candidates)
                candidates = [
                    item for item in candidates if language_matches(item, wanted_language)
                ]
                if log:
                    log(
                        f"Scout language {scout_language_info(settings)['label']}: "
                        f"kept {len(candidates)} of {before} candidate(s)"
                    )
            ranked = rank_candidates(candidates)
            # A live stream must have been on air long enough to contain good
            # moments; "duration" for lives is the time since startTimestamp.
            min_live = cfg.as_float(settings.get("scout_live_min_minutes"), 15.0) * 60.0
            min_seconds = max(
                cfg.as_float(settings.get("scout_min_duration_seconds"), 600.0), min_live
            )
            eligible = eligible_candidates(
                ranked,
                max_age_hours=cfg.as_float(settings.get("scout_max_age_hours"), 48.0),
                min_duration_seconds=min_seconds,
                max_duration_seconds=cfg.as_float(
                    settings.get("scout_max_duration_seconds"), 14400.0
                ),
            )
            fresh = [
                item for item in eligible
                if item["id"] not in existing
                and item["id"] not in (state.get("picked") or {})
                and (dry_run or ignore_seen or item["id"] not in (state.get("seen") or {}))
            ][:batch]
            report = [
                {
                    key: item.get(key)
                    for key in (
                        "id", "url", "title", "channel", "game", "is_live", "live_viewers",
                        "game_viewers", "duration", "views", "likes",
                        "comments", "age_hours", "views_per_hour", "like_ratio", "score",
                    )
                }
                for item in ranked[:20]
            ]
            result: dict[str, Any] = {
                "skipped": False,
                "candidates": len(candidates),
                "eligible": len(eligible),
                "picked": [],
                "dry_run": dry_run,
                "report": report,
                "shortlist": [
                    {
                        key: item.get(key)
                        for key in (
                            "id", "url", "title", "channel", "game", "is_live", "live_viewers",
                            "duration", "views", "age_hours", "views_per_hour",
                            "like_ratio", "score",
                        )
                    }
                    for item in eligible[:batch]
                ],
            }
            if not fresh:
                if log:
                    log("Scout found no new eligible videos today.")
            elif dry_run:
                result["picked"] = [item["url"] for item in fresh]
            else:
                auto_upload = cfg.as_bool(settings.get("scout_auto_upload"), True)
                jobs = pipeline.enqueue_many(
                    [item["url"] for item in fresh],
                    settings=settings,
                    auto_upload=auto_upload,
                )
                by_url = {str(job.get("url") or ""): job for job in jobs}
                for item in fresh:
                    job = by_url.get(item["url"], {})
                    state["picked"][item["id"]] = {
                        "picked_at": now.isoformat(timespec="seconds"),
                        "story": job.get("story") or "",
                        "score": item.get("score"),
                        "views_per_hour": item.get("views_per_hour"),
                        "live_viewers": item.get("live_viewers"),
                        "game": item.get("game"),
                        "title": item.get("title"),
                        "url": item["url"],
                    }
                    result["picked"].append(
                        {"url": item["url"], "story": job.get("story") or "", "score": item.get("score")}
                    )
                if log:
                    if is_search_scout(settings):
                        source = f"search {scout_query(settings)!r}"
                        language = scout_language_info(settings)["label"]
                        if language != "Auto":
                            source += f" ({language}, {scout_language_info(settings)['region'].upper()})"
                    else:
                        source = "Top live games"
                    log(f"Scout queued {len(result['picked'])} video(s) from {source}")
            if not dry_run:
                for item in candidates:
                    state["seen"].setdefault(item["id"], now.isoformat(timespec="seconds"))
                state["last_report"] = report
                state["last_run"] = now.strftime("%Y-%m-%d")
                state["ran_at"] = now.isoformat(timespec="seconds")
                state["error"] = ""
                save_state(settings, state)
            return result
        except Exception as exc:  # noqa: BLE001 - remember the failure for retry
            message = f"{exc.__class__.__name__}: {exc}"
            if not dry_run:
                state["last_run"] = now.strftime("%Y-%m-%d")
                state["ran_at"] = now.isoformat(timespec="seconds")
                state["error"] = message[:800]
                save_state(settings, state)
            if log:
                log(f"Scout failed: {message}")
            raise


_scheduler_lock = threading.Lock()
_scheduler_thread: threading.Thread | None = None
_scheduler_stop = threading.Event()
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


def scheduler_alive() -> bool:
    return bool(_scheduler_thread is not None and _scheduler_thread.is_alive())


def scheduler_stopping() -> bool:
    return scheduler_alive() and _scheduler_stop.is_set()


def stop_scheduler(log: LogFn | None = None) -> bool:
    """Stop the daily scout scheduler now, without waiting out its poll."""

    if not scheduler_alive():
        return False
    thread = _scheduler_thread
    _scheduler_stop.set()
    if thread is not None:
        try:
            thread.join(_STOP_JOIN_SECONDS)
        except Exception:  # noqa: BLE001 - mocks / unusual thread implementations
            pass
    if log:
        log("Popular-video scout stopped")
    return True


def _scheduler_loop(settings: dict[str, Any], poll_seconds: float, log: LogFn | None) -> None:
    at = parse_clock(settings.get("scout_run_at"))
    retry = max(60.0, cfg.as_float(settings.get("scout_retry_minutes"), 60.0) * 60.0)
    while not _scheduler_stop.is_set():
        try:
            if scout_due(datetime.now(), at, load_state(settings), retry):
                if log:
                    log("Daily popular-video scout started")
                run_scout(settings, log=log)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            if log:
                log(f"Scout scheduler error: {exc}")
        if _wait_or_stop(_scheduler_stop, poll_seconds):
            break


def start_scheduler(
    settings: dict[str, Any] | None = None,
    *,
    poll_seconds: float | None = None,
    log: LogFn | None = None,
) -> bool:
    """Start the daily 09:00 scout thread (used by the web UI / CLI loop)."""

    global _scheduler_thread
    with _scheduler_lock:
        settings = settings or cfg.load_settings()
        if not cfg.as_bool(settings.get("scout_enabled"), True):
            return False
        if scheduler_alive():
            return False
        poll = poll_seconds if poll_seconds is not None else cfg.as_float(
            settings.get("scout_poll_seconds"), 300.0
        )
        _scheduler_stop.clear()
        _scheduler_thread = threading.Thread(
            target=_scheduler_loop,
            args=(settings, poll, log),
            name="clipper-scout",
            daemon=True,
        )
        _scheduler_thread.start()
        return True


def watch(settings: dict[str, Any] | None = None, *, log: LogFn | None = None) -> None:
    """Foreground version of the scheduler for `clipper.py scout --watch`."""

    settings = settings or cfg.load_settings()
    at = parse_clock(settings.get("scout_run_at"))
    poll = max(30.0, cfg.as_float(settings.get("scout_poll_seconds"), 300.0))
    if log:
        log(
            f"Watching for new popular videos at {at[0]:02d}:{at[1]:02d} "
            "(Ctrl+C to stop)"
        )
    try:
        _scheduler_loop(settings, poll, log)
    except KeyboardInterrupt:
        if log:
            log("Scout stopped.")


def status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    settings = settings or cfg.load_settings()
    state = load_state(settings)
    return {
        "enabled": cfg.as_bool(settings.get("scout_enabled"), True),
        "mode": "search" if is_search_scout(settings) else "live",
        "query": scout_query(settings),
        "language": scout_language(settings),
        "language_label": scout_language_info(settings)["label"],
        "run_at": parse_clock(settings.get("scout_run_at")),
        "last_run": state.get("last_run") or "",
        "ran_at": state.get("ran_at") or "",
        "error": state.get("error") or "",
        "seen": len(state.get("seen") or {}),
        "picked": len(state.get("picked") or {}),
        "last_report": state.get("last_report") or [],
    }
