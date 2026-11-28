# Clipper

Turn **full YouTube / Kick VODs** into the **best vertical Shorts**, then
schedule them on **YouTube Shorts** and **TikTok** with the same browser
automation [flow](../flow) already uses.

Clipper is a thin orchestrator around three proven pieces:

1. **yt-dlp** downloads the complete live/VOD first, so nothing is lost when a
   stream ends or a clip expires.
2. **OpenShorts** (self-hosted, `D:\Projects\openshorts`) transcribes the whole
   VOD, lets Gemini pick the strongest moments, reframes to 9:16, burns
   captions/hooks and returns ready-to-post clips with platform metadata.
3. **flow's uploaders** (`youtube_uploader.py`, `tiktok_uploader.py`) open
   YouTube Studio / TikTok in Chrome profiles owned by Clipper and schedule
   **3 Shorts per day** (configurable) ending at the configured publish time.
   Pick a brand such as **Gaming Clips** or **podcast** in the web UI, and Clipper
   uses that brand's signed-in YouTube and TikTok accounts — separate from
   flow's own logins.

No API keys for YouTube/TikTok: sign in once per profile and Clipper reuses it.

> **Multiple brands/channels?** The web UI's **Account / brand** picker collapses
> the shared registry's per-platform accounts into one choice per brand. For a
> brand, the platform checkboxes are hidden and the enabled platforms come from
> the registry. **Default (legacy)** keeps the old manual YouTube/TikTok
> checkboxes and `settings.json` URLs. The CLI uses `--account ID` (for example
> `py -3 run_account.py --account clipper-gaming-youtube ...`);
> `py -3 setup_account.py --list` shows the ids. See
> [MULTI_ACCOUNT_README.md](../MULTI_ACCOUNT_README.md) for the full setup.

---

## Quick start

```powershell
cd C:\Users\kabli\OneDrive\Desktop\projects\clipper

# 1. Dependencies (once)
py -3.13 -m pip install -r requirements.txt

# 2. Check everything (OpenShorts, flow, ffmpeg, disk space)
py -3.13 clipper.py doctor --start

# 3. The one launcher: start both hidden brand servers and open both dashboards
run_web.bat

# 4. Later: stop both brand servers
run_web.bat stop
```

`run_web.bat` is the only launcher and control entry point. It starts one
hidden Clipper process per brand (only if that brand is not already running),
then opens each brand's own dashboard:

| Brand | Dashboard | Data folder | Settings file |
|---|---|---|---|
| Gaming | <http://127.0.0.1:8765> | `D:\ClipperData` | `D:\ClipperData\settings.json` |
| Podcast | <http://127.0.0.1:8770> | `D:\ClipperData\accounts\podcast` | `D:\ClipperData\accounts\podcast\settings.json` |

Both servers start **idle**. Use the **Control center** inside each brand's
dashboard to Start/Stop *that brand's* downloader, clip worker, upload scheduler
and popular-video scout. The account picker is locked to the brand whose window
you are in, so you cannot drive another brand from the wrong tab. `8766` stays
free and Flow keeps `8767`.

Each brand has its own queue, jobs, logs, PID file, Chrome/CDP ports and
settings file. Saving settings in one window never overwrites another brand's,
and one brand's scout/upload/clip never waits for or affects another's.

There are no separate start/stop `.pyw` files and no shared manager dashboard:
everything runs through `run_web.bat`. `run_account.py` is an internal helper
used by `run_web.pyw`; the CLI commands elsewhere in this document are for
setup and diagnostics only.

---

## How a job flows

```
URL
 │
 ├─ yt-dlp ─────────────► D:\ClipperData\jobs\<story>\source.mp4   (full archive)
 │
 ├─ upload archive ────► OpenShorts picks best moments, renders 9:16 clips
 │
 ├─ download clips ─────► D:\ClipperData\library\<story>\shorts\<story>_short_01.mp4
 │                        + metadata.json (AI titles, captions, hooks, scores)
 │
 ├─ publish ────────────► title.txt, description.txt, video/final_video.mp4
 │
 └─ flow uploaders ─────► selected brand's YouTube Studio + TikTok scheduling
                            (3/day by default, last slot at publish_time)
```

The library folder is byte-for-byte compatible with flow's `output/<story>/`
layout, including `shorts/metadata.json`, so flow's exact title/caption/hook
logic is reused unchanged.

### Why the full VOD is downloaded first

- Live streams disappear; a local master can be re-clipped later without
  re-downloading.
- Clipper streams that archive into OpenShorts (`openshorts_input=file`), so a
  job never downloads the VOD twice. OpenShorts' own URL ingest is still
  available (`url`) and is used automatically (`auto`) when an instance's
  upload cap rejects the file; raise `MAX_FILE_SIZE_MB` in the OpenShorts
  `docker-compose.yml` to lift that cap (16 GB here).
- The archive is also available to OpenShorts on the fresh jobs that still
  download by URL.

### Downloading while clipping

When started from the **Control center**, the two pipeline threads are a
**downloader** and a **clip worker**. A new VOD starts downloading as soon as
it is queued, while OpenShorts is still transcribing/rendering an older one,
so the slow CPU stages are never idle. Both use cross-process locks
(`state/download.lock`, `state/pipeline.lock`), and `JobStore.claim_next`
guarantees only one thread takes a queued job.

The same two threads drive `clipper.py run` / `add --run` / `queue --run`, so
the CLI downloads the next VOD while it clips the current one. In the web UI
the Control center shows separate **Downloader** and **Clip worker** switches,
and the activity line names both jobs when they run in parallel. **Add to
queue** only queues work; use **Download & clip** or the Control center Start
buttons to process it. **Stop** is immediate: it cancels the current job and
returns that stage to idle instead of waiting for the job to finish.

### Long VODs are clipped in chunks

OpenShorts transcribes on CPU here, and one transcription of a multi-hour
stream peaks past the Docker VM's memory (it is capped at ~7.3 GB). A source
longer than `openshorts_chunk_minutes` (default **20**) is therefore split into
bounded runs:

1. The archive is stream-copied (`-c copy`, no re-encode) into that range, so
   only ~1 GB is uploaded per run instead of the whole VOD again.
2. OpenShorts processes that excerpt like any normal job.
3. Its clips are downloaded and numbered after the previous run's, and
   `shorts/metadata.json` is rewritten after every chunk.
4. The excerpt is deleted; a retry regenerates it in seconds.

A run interrupted by a crash resumes its own OpenShorts job (the id is stored
in `openshorts_chunks`) instead of transcribing again, and a failed or empty
chunk never throws away the clips earlier chunks already produced. Clip
timestamps are shifted back onto the whole-VOD timeline.

`pause <story>` stops the run at its next checkpoint (the end of the current
download/transcription poll, or before the next chunk). Finished chunks, their
clips and the in-flight OpenShorts id are kept, and `resume <story>` continues
at the next unfinished chunk instead of starting over. The OpenShorts job for
the chunk that was running is left alive, so resuming usually collects its
finished result instead of transcribing it again. A pause requested while a job
is only waiting for a worker parks it immediately. `cancel` still discards the
run, and a pending pause is cleared by it.

The limit is memory: a 30-minute run on CPU was measured at a **6.65 GB peak**
(limit 7.3 GB) and was OOM-killed twice before finishing, while 20 minutes
stays below that. OpenShorts' `AUTO_RETRY_LIMIT` is raised to 3 in its
`docker-compose.yml` so an occasional kill retries instead of failing the job.

### Why an "upload view" is built

`state/upload_view/` contains hardlinks to **only fully finished stories**.
Flow's uploaders therefore never see a half-downloaded job, and hardlinks mean
no extra disk usage on `D:\`.

---

## Commands

For normal use, `run_web.bat` is the only launcher/control surface. These CLI
commands are for one-off setup and diagnostics.

| Command | What it does |
| --- | --- |
| `clipper.py add <url...> [--run]` | Queue one or more URLs |
| `clipper.py scout [--dry-run] [--force] [--watch] [--status]` | Find fresh popular Gaming videos, rank them and queue the best 3–5 |
| `clipper.py queue [--run]` | Queue every URL in `queue.txt` |
| `clipper.py run [--loop]` | Process the queue (downloads and clips in parallel) |
| `clipper.py download <story>` | Download only the full VOD |
| `clipper.py clip <story>` | Download + OpenShorts + publish |
| `clipper.py upload [--dry-run] [--account ID]` | Schedule finished Shorts for a brand (`ID`) or legacy settings |
| `clipper.py shorts list [--platform …] [--status …] [--query …]` | List Shorts flow already scheduled/published |
| `clipper.py shorts reschedule --story ID --part N --when "YYYY-MM-DD HH:MM" [--apply]` | Re-date one still-editable YouTube Short |
| `clipper.py shorts reschedule --start-date … --time 10:00 [--apply]` | Plan/re-date every still-editable scheduled YouTube Short |
| `clipper.py login [youtube\|tiktok\|all] [--account ID]` | Open sign-in tabs for a brand's own profiles (or legacy) |
| `clipper.py list` | List jobs and progress |
| `clipper.py show <story> --logs` | Inspect a job, clips, metadata |
| `clipper.py cancel <story>` | Cancel a running job |
| `clipper.py pause <story>` | Pause now, keeping finished chunks and clips |
| `clipper.py resume <story>` | Continue a paused job where it stopped |
| `clipper.py retry <story>` | Resume from the last finished step (keeps clips + chunks) |
| `clipper.py retry <story> --reclip` | Re-clip from scratch (keeps archive, drops clips) |
| `clipper.py retry <story> --redownload` | Re-download from scratch |
| `clipper.py delete <story> [--purge]` | Remove a job (optionally its media) |
| `clipper.py serve` | Start the local web UI idle (no stages running) |
| `clipper.py serve --auto-worker` | Start the UI and every stage automatically |
| `clipper.py settings --set key=value` | Show/change settings |
| `clipper.py cookies [--output PATH]` | Export browser cookies for yt-dlp + OpenShorts |
| `clipper.py doctor [--start]` | Check deps, disk, OpenShorts, Chrome |

Useful flags:

```powershell
clipper.py add <url> --clips 8 --min-seconds 20 --max-seconds 55 --auto-upload
clipper.py upload --platforms youtube --dry-run --time 10:00 --per-day 5
clipper.py upload --account clipper-gaming-youtube --dry-run
clipper.py upload --story story_1763500000
clipper.py shorts list --platform youtube --status scheduled
clipper.py shorts reschedule --story story_1795015029 --part 1 --when "2026-11-22 10:00" --apply
```

---

## Web UI

A single stdlib page (no Flask/FastAPI) served by `webui.py`:

- **Control center** with Start/Stop for Downloader, Clip worker, Upload
  scheduler and Popular-video scout (plus **Start all** / **Stop all**). The
  upload scheduler Start button queues eligible Shorts now, then arms the daily
  schedule. The scout Start button runs a search now for the selected account and
  shows the latest finds on the card; while either daily loop is active its
  button becomes **Run now**
- paste URL(s), choose clip count/length, queue or start immediately
- live status, progress bars and OpenShorts logs
- vertical clip previews with playback (byte-range streaming)
- per-job actions: run, pause, resume, cancel, **retry** (keeps clips), re-clip (deletes clips), upload, delete
- publish controls: **Account / brand** picker (platforms chosen automatically
  for a brand), plus dry run, start date, publish time and Shorts per day
- **Shorts saved on this PC** table listing every clip file under `library/`, with
  in-page video preview, per-clip Keep/Delete, bulk Keep all / Delete selected,
  and review progress (review state is stored in each clip's `metadata.json`)
- published/scheduled Shorts table (Clipper's own manifests) with filters, row picking, single and bulk re-date
- accounts: **Gaming Clips**, **podcast** and **Default (legacy)**; each brand
  uses its own per-platform Chrome profile/port from the registry, with **Log in**
  buttons
- **Shorts saved on this PC** and **Published / scheduled Shorts** are both
  scoped to the selected account: a brand reads only its own data folder, so
  podcast cannot inherit gaming's, legacy's or flow's rows. Row actions keep
  that same account context
- settings editor (writes `settings.json`)

Background stages are opt-in. Press Start in the Control center to drain
queued jobs, run the daily upload plan or run the daily scout. `--auto-worker`
starts all four stages with the server for the old always-on behaviour.

### Running alongside flow

Clipper and [flow](../flow) can run at the same time:

- **Ports.** Flow normally owns `8765`. If it is already listening there,
  Clipper checks the `Server: Flow/...` header and moves to `8766` (or the next
  free port) automatically. An explicit `--port` is honoured and does *not*
  fall back, so a real conflict fails loudly instead of silently switching
  ports. Two Clipper workers on the same `data_dir` are still refused.
- **Browser profiles.** Flow uses CDP `9222`; the default Clipper profiles use
  `9231` for YouTube and `9233` for TikTok (`settings.json`). Registered brands
  can add their own endpoints — podcast currently uses `9300` for YouTube and
  `9301` for TikTok. Keep every endpoint and profile directory separate; do not
  point two accounts or apps at one Chrome.
- **Uploader state.** When Clipper imports flow's uploaders in-process it sets
  `FLOW_OUTPUT_ROOT`, `FLOW_OUTBOX_ROOT`, `FLOW_MANIFESTS_DIR`,
  `FLOW_LEDGER_PATH` and the per-platform manifest paths under Clipper's own
  `<data_dir>/state` / `<data_dir>/outbox`. Flow's dashboard keeps using
  `flow/output`, so neither app steals the other's `*_upload.lock`, ledger or
  scheduled-shorts manifest.
- **Still shared.** Both apps talk to the same OpenShorts backend and the same
  shared accounts registry. Clipper only rewrites/restarts OpenShorts when a
  synced cookie or Gemini-key marker actually changes; avoid editing those
  (or account records) while flow jobs are in flight.

---

## Popular-video finder (scout)

Instead of pasting URLs yourself, `scout.py` finds videos with the **selected
account's YouTube profile**. The Clipper UI shows **Preview popular videos** and
**Find & queue popular videos** for every account, including podcast.

There are two discovery modes:

- **Live mode** — Default (legacy) and accounts with no content focus keep the
  original **Top live games** flow below.
- **Search mode** — any account with `scout_search_query` (set in the Accounts
  Dashboard's **Content focus** field) searches YouTube for that phrase, opens
  the best result pages for full stats, then ranks them by views/hour, like
  ratio and channel size. Podcast ships with `podcast`, a 168-hour age window
  and `en` as its preferred search language.
- **Search language** — each account also has a **Search language** preference
  in the Accounts Dashboard. It adds a native-language hint to the search and
  sets YouTube's `hl`/`gl` locale, then drops candidates whose title/channel/
  description clearly belong to another language. `Auto` leaves YouTube's own
  locale and result mix in place.

The live flow is:

1. It opens <https://www.youtube.com/gaming/games> in the **Clipper YouTube
   Chrome profile** at `youtube_cdp_url` (port 9231) and reads the `Top live
   games` shelf from `ytInitialData` — each game card has a name, a "watching
   worldwide" count and the URL of that game's Live hub. This is the same
   browser/CDP scraping mechanism as the accounts dashboard's **Refresh
   stats** — no YouTube Data API key. The profile is launched automatically if
   it is down (`scout_auto_start_chrome`), or start it once with
   `py -3.13 clipper.py login youtube`.
2. It visits the Live hub of the top `scout_top_live_games` (default 5) games —
   e.g. `/channel/.../live` for Counter-Strike 2 — and collects the **currently
   live streams** listed there, with each stream's **concurrent viewer count**.
3. It visits each stream's watch page and reads **isLive, stream start time,
   views, likes, comments, channel and subscribers** from `ytInitialData` /
   `ytInitialPlayerResponse`. A live stream reports `lengthSeconds=0`, so its
   usable length is computed from `liveBroadcastDetails.startTimestamp`.
4. It discards streams on air for less than `scout_live_min_minutes` (default
   15), older than 48 hours or on air over 4 hours, and anything already seen
   or already in the job registry.
5. The rest are ranked by **concurrent viewers** (50%), **the game's worldwide
   viewer count** (20%), **like ratio** (15%) and **channel size** (15%), using
   percentile ranks so the different scales stay comparable.
6. The best **3–5** are queued with `auto_upload=True`, so the existing
   download → OpenShorts → upload-scheduling pipeline takes over with no input
   from you.

Note: a stream that is still live is archived only up to the moment yt-dlp
stops, so very fresh streams are skipped by the 15-minute rule. The downloader
records `is_live` / `was_live` in `source.json` and long archives are clipped in
bounded chunks as usual.

Run it from the UI buttons, or manually with
`py -3.13 clipper.py scout --account clipper-podcast-youtube` (add `--dry-run`
to only print the ranking, `--force` to ignore the once-a-day guard and the
already-seen list; omit `--account` for the legacy live-games flow). Start the
**Popular-video scout** stage in the Control center to search immediately for
the selected account and show the latest finds on the card, then keep the daily
scheduler active at **09:00**; `--auto-worker` only arms that daily scheduler.
An explicit **Start / Run now** (and `--force`) can queue already-seen videos
again while skipping anything already queued or picked; the unattended 09:00
run keeps the seen guard. `clipper.py scout --watch --account ID` runs just that
account's loop in a terminal.
State lives in `<data_dir>/state/scout.json` (seen IDs, picks, last report and
any error); a failed run is retried after `scout_retry_minutes`.

For a setup that does not require `serve` to stay open, schedule
`run_scout.bat` with Windows Task Scheduler at 09:00 — it scouts once, then
drains the queue.

---

## Settings

`config.py` ships sane defaults; `settings.json` overrides them. Start from
`settings.example.json`:

```powershell
Copy-Item settings.example.json settings.json
```

Keys you will likely touch:

| Key | Default | Meaning |
| --- | --- | --- |
| `data_dir` | `D:\ClipperData` | All downloads/clips (keep off OneDrive) |
| `flow_dir` | `..\flow` | Checkout whose uploaders are reused |
| `openshorts_api_url` | `http://localhost:8000` | OpenShorts API |
| `openshorts_dir` | `D:\Projects\openshorts` | Used to start Docker/compose |
| `openshorts_gemini_key` | *(empty)* | Empty = reuse flow's `dashboard_settings.json` key |
| `openshorts_input` | `file` | `file` streams the local archive (no second download), `url` lets OpenShorts fetch it, `auto` tries `file` then `url` |
| `openshorts_sync_cookies` | `true` | Copy YouTube cookies into OpenShorts `.env` for age-gated sources |
| `openshorts_sync_gemini_key` | `true` | Mirror the Gemini key into OpenShorts `.env` and restart once when it changes |
| `openshorts_env_file` | *(empty)* | Empty = `<openshorts_dir>/.env` |
| `openshorts_chunk_minutes` | `20` | Long VODs are clipped in runs of about this many minutes (10 min floor) |
| `openshorts_unreachable_grace` | `300` | Keep polling through a backend restart/heavy load instead of failing the job |
| `ytdlp_js_runtimes` | `auto` | JS runtime for YouTube challenges; auto-detects deno/node/bun/quickjs |
| `ytdlp_remote_components` | `ejs:github` | yt-dlp fetches the `n`/signature challenge solver once; `""` disables |
| `download_format` | *(empty)* | Empty = H.264/AAC ≤ `max_height`, with automatic fallback |
| `download_language` | `en` | Prefer one audio track when a VOD has several dubs (`en`, `es`, `en,es`; `all`/`""` keeps yt-dlp's default). Override with `CLIPPER_DOWNLOAD_LANGUAGE` |
| `download_cookies` | *(empty)* | Netscape `cookies.txt` for private/age-gated videos |
| `download_cookies_from_browser` | `auto` | Reuse flow's signed-in Chrome profile (`""` disables) |
| `download_chunk_size` | `1M` | Ranged request size; works around YouTube single-connection throttling (`""` disables) |
| `download_retries` / `download_retry_delay` | `4` / `5.0` | Retry 5xx/429/timeout errors, resuming the `.part`; the delay doubles up to 2 min |
| `target_clips` | `10` | 1–15; `0` lets the AI decide |
| `clip_min_seconds` / `clip_max_seconds` | `15` / `60` | Clip length window |
| `captions`, `auto_hook`, `auto_hook_style`, `layouts` | on / `pill` / `auto` | OpenShorts styling |
| `account_id` | *(empty)* | Brand selected in the web UI; empty = Default (legacy). Set by the picker, rarely edited by hand |
| `platforms` | `youtube,tiktok` | Publish targets for Default (legacy); a brand derives them from the registry and ignores this value |
| `youtube_cdp_url` | `http://127.0.0.1:9231` | YouTube Chrome debug endpoint |
| `youtube_chrome_profile` | *(empty)* | Empty = `<data_dir>/chrome/youtube` |
| `tiktok_cdp_url` | `http://127.0.0.1:9232` | TikTok Chrome debug endpoint |
| `tiktok_chrome_profile` | *(empty)* | Empty = `<data_dir>/chrome/tiktok` |
| `cdp_url` | `http://127.0.0.1:9222` | Fallback when a platform URL above is blank |
| `generate_hashtags` | `true` | Generate VEED hashtags/tags from each clip's OpenShorts title + hook |
| `veed_hashtags_url` | VEED tool page | Generator page (used as the request `Referer`) |
| `veed_hashtags_api_url` | VEED JSON endpoint | Override if the page's endpoint changes |
| `veed_timeout_seconds` | `30` | Per-clip generator timeout; failures are non-fatal |
| `veed_hashtag_limit` | `20` | Max hashtags/tags stored per clip |
| `credit_source_channel` | `true` | Credit the source YouTuber in the title, description/link, tags and hashtags |
| `scout_enabled` | `true` | Allow the daily scout when its Control center stage is started / with `run --loop` |
| `scout_run_at` | `09:00` | Daily scout time (`HH:MM`) |
| `scout_search_query` | `""` | Brand content focus; non-empty switches that account to YouTube search mode |
| `scout_language` | `""` | Preferred search locale (`en`, `ar`, `es`, …); empty = YouTube default |
| `scout_batch_size` | `5` | Videos queued per day (best 3–5 by score) |
| `scout_cdp_url` | *(empty)* | Empty = `youtube_cdp_url` (port 9231); must have remote debugging enabled |
| `scout_top_live_games` | `5` | How many games from `Top live games` to check each run |
| `scout_live_min_minutes` | `15` | Minimum time a live stream must have been on air before it is clipped |
| `scout_max_age_hours` / `scout_min_duration_seconds` | `48` / `600` | Freshness and minimum duration filters (podcast account overrides age to 168 h) |
| `scout_max_duration_seconds` | `14400` | Skip streams on air longer than this (4 h cap) |
| `scout_max_candidates` | `40` | Watch pages checked per run (highest concurrent viewers first) |
| `scout_auto_upload` | `true` | Queue picks with immediate upload scheduling after clipping |
| `scout_auto_start_chrome` | `true` | Launch the YouTube Chrome profile itself if port 9231 is down |
| `scout_retry_minutes` / `scout_poll_seconds` | `60` / `300` | Failure retry delay and scheduler poll interval |
| `publish_time` | `10:00` | Last publishing slot of each day (per platform) |
| `shorts_per_day` | `3` | Shorts scheduled per day, spaced before `publish_time` (1 = old behaviour) |
| `dry_run_upload` | `false` | Plan uploads without touching the browser |
| `auto_schedule_uploads` | `true` | Re-run the upload plan once a day while the Upload scheduler stage is started |
| `schedule_upload_at` | `09:30` | Time of that daily run (`HH:MM`) |
| `schedule_upload_retry_minutes` | `60` | Wait before retrying a failed scheduled upload |
| `auto_start_docker` | `true` | Start Docker + OpenShorts when down |

Environment variables override the file: `CLIPPER_DATA_DIR`,
`OPENSHORTS_API_URL`, `OPENSHORTS_GEMINI_KEY`, `CLIPPER_CDP_URL`,
`CLIPPER_HTTP_PORT`, …

Selecting **Gaming Clips** or **podcast** in the web UI saves `account_id` plus
the brand's derived `platforms`, and swaps in that brand's registry CDP
endpoints and Chrome profiles. Switching back to **Default (legacy)** restores
the editable platform checkboxes.

### Gemini key

If `openshorts_gemini_key` is blank, Clipper reads
`flow/dashboard_settings.json` → `openshorts_gemini_key`. The same key is sent
to OpenShorts as `X-Gemini-Key`. You can also set `GEMINI_API_KEY`.

Before each clip job, Clipper also writes that key to `GEMINI_API_KEY` in
OpenShorts' `.env`. This is what fixes the old
`GEMINI_API_KEY not found in environment variables` failure on jobs that were
resumed after a backend restart. A changed key restarts `openshorts-backend`
once (running jobs resume); an unchanged key only reads a small hash marker.
Set `openshorts_sync_gemini_key` to `false` to manage the `.env` yourself.
`clipper.py doctor` reports whether the key is present there.

### Titles, descriptions, hashtags and YouTube Tags

OpenShorts already supplies each clip's **title**, **description**, TikTok
caption and **hook**; flow uses them verbatim through `shorts_service`. Before a
finished story is handed to flow, Clipper calls VEED's
[hashtag generator](https://www.veed.io/tools/script-generator/hashtag-generator)
with that clip's `title + hook` and stores the result in
`shorts/metadata.json`:

- `hashtags` — unique `#...` tokens, appended to the YouTube description and
  TikTok caption (existing hashtags are never duplicated);
- `tags` — the same terms without `#`, written into YouTube Studio's **Tags**
  field by `flow/youtube_uploader.py` (best-effort; a layout change only skips
  tags, it never fails the upload).

Results are cached in `state/hashtags.json`, so a retry does not call VEED
again. Set `generate_hashtags` to `false` to keep OpenShorts' text untouched.
A network failure is logged and the upload continues with the text OpenShorts
already produced.

When `credit_source_channel` is on, the channel recorded for the VOD
(`source.json` → `channel`) is added in all four places: ` | @channel` on the
YouTube/TikTok title, a `Source: @channel — <original URL>` line in the
description and TikTok caption, `@channel` in the YouTube Tags field, and a
`#channel` hashtag in both captions. Turn it off if you want OpenShorts' text
verbatim. Already-scheduled Studio posts are not edited retroactively.

### Controlling Shorts that are already scheduled/published

`clipper.py shorts list` flattens Clipper's own
`<data_dir>/state/youtube_shorts_uploads.json` and
`<data_dir>/state/tiktok_shorts_uploads.json` into one row per part, with status
and scheduled time. Flow's older `output/` manifests are only a fallback for
**Default (legacy)**; a selected brand reads only its own data folder. The web UI
shows the same list under **Published / scheduled Shorts**, plus a **Shorts saved
on this PC** table
that lists every clip file in `<data_dir>/library` (even ones never scheduled).
That table can preview each Short in-page, mark it kept, or delete the file;
deleted clips disappear from the library and are skipped by future upload plans.

`clipper.py shorts reschedule` reuses flow's existing
`YouTubeStudioUploader.schedule_existing_video` automation, so it moves an
existing video instead of uploading a duplicate. It drives the **same YouTube
account that uploaded the Shorts** — Clipper's dedicated profile (CDP `9231` /
`youtube_cdp_url`) by default, not flow's account:

```powershell
# Dry run — prints the proposed slots, changes nothing
clipper.py shorts reschedule --start-date 2026-11-20 --time 10:00 --interval-days 1

# Move one already-scheduled/private Short
clipper.py shorts reschedule --story story_1795015029 --part 1 --when "2026-11-22 10:00" --apply

# A video id from Studio also works without a manifest row
clipper.py shorts reschedule --video-id VIDEO_ID --title "Exact Studio title" --when "2026-11-22 10:00" --apply
```

Only **Scheduled** or **Private/Uploaded** YouTube videos in that profile's
Shorts tab can be re-dated; a public Short is listed but cannot be moved by
YouTube. TikTok is listed for reference only—flow has no management automation
for published TikTok posts. Use `--cdp-url` only if the account's Chrome is on a
different debug port.
The re-date runs behind flow's `UploadLock`; each success is written back to the
Shorts manifest with a timestamped `.bak` file. The UI's single-row action
uses the same dry-run/`--apply` model and reports progress in the activity log.

---

## Disk layout

```
D:\ClipperData\
├── jobs\
│   └── story_1763500000\
│       ├── source.mp4        full VOD master
│       └── source.json       title, channel, duration, platform
├── library\
│   └── story_1763500000\
│       ├── video\final_video.mp4   hardlink to source.mp4
│       ├── title.txt
│       ├── description.txt
│       ├── source.json
│       └── shorts\
│           ├── story_1763500000_short_01.mp4
│           ├── story_1763500000_short_02.mp4
│           └── metadata.json
├── state\
│   ├── jobs.json                  job registry
│   ├── youtube_uploads.json       flow's full-video manifest
│   ├── youtube_shorts_uploads.json
│   ├── tiktok_uploads.json
│   ├── tiktok_shorts_uploads.json
│   └── upload_view\               temporary hardlink view for flow
├── logs\
└── outbox\
```

Plan roughly **1 GB per hour** of 1080p VOD. `doctor` reports free space; the
default data drive should keep at least ~15 GB headroom.

---

## Scheduling

Clipper itself does not need a Windows task for the download step: start the
**Downloader** and **Clip worker** in the Control center (or launch `serve
--auto-worker`) to drain the queue. While the **Upload scheduler** stage is
running, Clipper re-runs the upload plan once a day at `schedule_upload_at`
(default **09:30**, settable to any `HH:MM`), so the daily series keeps
extending as new clips finish. A missed window is caught up on the next check;
a failed attempt is retried after `schedule_upload_retry_minutes` (default
60). Set `auto_schedule_uploads` to `false` to disable it.

You can always schedule by hand:

```powershell
py -3.13 clipper.py upload
```

or press **Schedule finished Shorts** in the UI. In the UI, choose the brand in
**Account / brand** first: **Gaming Clips** and **podcast** automatically enable
only that brand's registered platforms and use its Chrome profiles; **Default
(legacy)** still uses the manual YouTube/TikTok checkboxes and `settings.json`
URLs. Uploads are spaced `shorts_per_day` Shorts per day per platform (default
**3**), starting from `start_date` (default: tomorrow) and ending at
`publish_time` (default **10:00**); with three a day the slots are evenly spread
across the day (for a 22:00 `publish_time`: 14:00, 18:00 and 22:00).
A live upload starts Chrome for each chosen platform with that brand's own
profile and debug port, so YouTube and TikTok keep different accounts and
neither touches flow's Chrome profile.

Sign in once per brand profile first (or use the **Log in** buttons in the UI
after selecting the brand). For a brand, pass its registry account id:

```powershell
py -3.13 clipper.py login all --account clipper-gaming-youtube
```

The new profiles start empty; stories already recorded in the per-platform
manifests stay on whichever account uploaded them.

Flow's TikTok scheduler only accepts dates inside a ~10-day window, so clips
beyond that upload on later runs automatically.

---

## Troubleshooting

**OpenShorts is not reachable.** Start Docker Desktop, then
`cd D:\Projects\openshorts; docker compose up -d`, or run
`clipper.py doctor --start`. First model load can take a couple of minutes.

**OpenShorts rejects the job / asks for a key.** Set
`openshorts_gemini_key` (or `GEMINI_API_KEY`). Low-resolution sources trigger a
confirmation prompt; Clipper retries automatically with `force_low_quality`.

**`needs_confirmation` loops.** Very low-quality sources may still fail; try a
higher-quality VOD.

**"only accepts 2048 MB per upload".** The OpenShorts instance still has its
default upload cap. Raise `MAX_FILE_SIZE_MB` in its `docker-compose.yml`
(this repo's local instance uses 16384) and recreate the backend, or set
`openshorts_input=auto` so Clipper falls back to URL ingest for that job.

**Whole-VOD jobs take hours.** OpenShorts runs on CPU here (no NVIDIA GPU).
Expect transcription + moment selection + 10 renders to take a while for a
multi-hour stream. Progress and logs are visible in the UI; the archive is kept
so a failed clip run can be retried with `retry <story>`, or stopped and picked
up later with `pause`/`resume`. Both resume at the last finished chunk without
downloading or re-rendering anything again.

**yt-dlp warns that YouTube extraction is deprecated / formats are missing.**
yt-dlp 2025+ needs a JavaScript runtime to solve YouTube's `n` challenge.
Install Node.js (`winget install OpenJS.NodeJS.LTS`) or Deno; `doctor` prints the
runtime it found. Clipper also sets `remote_components=ejs:github`, which lets
yt-dlp fetch the challenge-solver script once from GitHub (set it to `""` to
work fully offline).

**A download fails with `Sign in to confirm your age`.** yt-dlp needs a signed-in
session. `download_cookies_from_browser=auto` (the default) reuses flow's Chrome
profile, which is already logged in to YouTube. Alternatively export a
`cookies.txt` and set `download_cookies` to its path. `doctor` shows which source
is active.

**`Could not copy Chrome cookie database`.** Chrome locks its cookie SQLite file
while it is open, and Clipper keeps a debuggable Chrome running for uploads.
Export the jar once (`clipper.py cookies`, with Chrome closed) and point
`download_cookies` at it; the jar is then reused for both downloads and
OpenShorts. The downloader also falls back to that jar automatically when it
cannot read the live profile.

**OpenShorts fails to download an age-gated source.** OpenShorts runs its own
yt-dlp inside Docker and cannot read the Windows Chrome profile. With
`openshorts_sync_cookies=true` (default) Clipper exports the same cookie jar,
writes `YOUTUBE_COOKIES` into `D:\Projects\openshorts\.env`, and restarts the
backend once so it picks the cookies up. Ensure `openshorts_env_file` points at
the `.env` your compose stack loads (default: inside the checkout).

**A VOD downloads in the wrong language.** By default Clipper asks yt-dlp for
the English audio track (`download_language=en`), including when a video ships
several dubs. Change it to another code (for example `es`, or `en,es`) or set
it to `all` to keep yt-dlp's own default. A non-empty `download_format` is used
verbatim, so it overrides the language preference.

**A download fails with `HTTP Error 403`.** Some YouTube formats need a browser
session or PO token; Clipper prefers H.264/AAC and automatically retries with a
single muxed MP4 before giving up. If it still fails, export cookies with a
browser extension and set `download_cookies` to the `cookies.txt` path.

**A download fails with `HTTP Error 416`.** A live VOD changed length while it
was being archived, so the saved `.part` no longer matches the remote file.
Clipper notices this, deletes the stale partials and restarts that download
from zero automatically; re-queue the job only if the source itself is gone.

**Clip progress jumps back to chunk 1.** Older builds could hit
`[WinError 5] Access is denied` while replacing `state/jobs.json` if another
process had the file open (for example a `list`/`show` running at the same
moment). Registry writes now retry the rename with backoff, and `retry` no longer
clears finished clips; use `retry <story> --reclip` only when you deliberately
want to start the analysis over. In the web UI, **Retry** is the safe action;
**Re-clip** deletes every generated Short for that story (a confirmation shows
the count first).

**A Short is live but still says `scheduled` or `failed`.** The uploader writes
its status once when it queues the video; YouTube never reports the final state
back to Clipper. Click **Mark live** on the row in **Published / scheduled
Shorts**, or select it and use **Correct selected status** to set any status
(paste the video URL to store its ID/link too). This edits only Clipper's
manifest, keeps a timestamped `.bak-*` copy, and never contacts YouTube.

**TikTok says `scheduled` but no post ever went live.** Older uploads were
recorded as successful when the browser merely left the upload editor. The
uploader now requires a real post ID or a matching row/link in TikTok Studio's
content list before calling an upload successful. Clipper also moves any
unverified TikTok result into `failed`, so a redirect or generic "scheduled"
message cannot create a fake scheduled row. If an old row is wrong, use
**Correct selected status** to set it to `failed`; delete no clips. Re-uploads
only run after the dedicated TikTok profile is signed in, and are recorded only
when a post is confirmed.

**Uploads do nothing.** Run `clipper.py upload --dry-run` first to see the
plan. Real uploads need Chrome on each selected brand's CDP port with a signed-in
YouTube/TikTok session; choose the brand in the UI and use **Log in**, or run
`clipper.py login all --account BRAND_ACCOUNT_ID` once per brand. A lock file
prevents two uploaders running at once.

**Clip previews do not play.** The web UI streams from
`http://127.0.0.1:8765/media/...`; only files under `data_dir` are served, and
byte-range requests are supported.

---

## Tests

```powershell
py -3.13 -m unittest discover -s tests -v
```

The tests cover URL parsing, platform detection, safe names, clip ranking,
metadata shape, hashtag parsing/caching/enrichment, job store CRUD,
pause/resume recovery, brand grouping/account-scoped manifest isolation and
media path traversal protection. They do not need network access, Docker or a
browser.

---

## Project layout

```
clipper.py      CLI entry point
config.py       settings, paths, flow environment
store.py        job registry, library layout, media helpers
ingest.py       yt-dlp full-VOD download
openshorts.py   OpenShorts REST client (+ Docker bootstrap)
pipeline.py     download → clip → publish → upload orchestration
upload.py       flow uploader bridge and upload view
hashtags.py     VEED hashtag/tag generation, caching and metadata enrichment
webui.py        stdlib HTTP server + JSON API
web/index.html  single-page UI
```
