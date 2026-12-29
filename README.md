# hCaptcha Tracker + Collector Bot

Production-ready tracker for **new hCaptcha challenges** with a Discord bot that can:

- watch all configured sitekeys and alert on **new challenge families / new structural variants** as professional Discord **embeds** with persistent **Solvable** / **Scrap** buttons (nothing is scraped until you press **Scrap**)
- collect training data as **per-question** Discord ZIP parts (never mixing questions; auto-deleted right after sending)
- review solvability per **question + variant** with `/setup` (two-option cards with previews)
- run targeted `/scrap` jobs for one question across all formats, with optional **reference-image matching**
- store everything in **MongoDB** with automatic **SQLite fallback**
- expose `/health` and a self-contained operations **dashboard** for Render (Docker, port `8080`)

Only `image_drag_drop` and `image_label_area_select` tasks are collected (`image_label_area_select` with `vlas=true` is treated as **video**). `image_label_binary` and unknown types are ignored.

---

## Features

| Area | Details |
| --- | --- |
| Tracker | Samples all enabled targets every `TRACKER_INTERVAL_SECONDS`, stores families + observations, seeds a 53-prompt baseline catalog v2 so only genuinely new questions alert (`SEED_BASELINE=false` alerts on everything). |
| Alerts | Embed alerts for a **new family** (🆕) or a **new structural variant** (🧬) with fields for Type, Captured from (sitekey + host), First seen / seen count, Variant key + descriptor, Review state, Collection policy and Actions plus a contact-sheet preview image. Two persistent buttons: **✅ Solvable** (`hct:msolve:<family_id>:<variant_key>` — mark model-solvable, never scrapes) and **📥 Scrap** (`hct:collect:<family_id>` — collect this question now: 60 tasks normal / 10 tasks video). They use `discord.ui.DynamicItem` templates registered once in `setup_hook`, so they keep working after restarts and on older alert messages. Collection is **manual by default**: a new alert waits for **Scrap**. |
| Per-question batches | **Questions are never mixed.** Every collection job targets exactly one question (fuzzy matched across formats); its ZIP parts, `info.json`, per-task `meta.json` and preview contain only that question. `CollectRequest(question=None)` is rejected. |
| Quotas | **60 tasks** per normal question (drag & drop + still area select) and **10 tasks** per video question. `CollectRequest(total=None)` resolves automatically (60 / 10); an explicit `total` always wins. Per-kind caps default to 60 non-video / 10 video. |
| Auto queue | **Off by default** (`AUTO_COLLECT_ON_START=false`): collection starts only from the alert **Scrap** button or an explicit `/collect`. When enabled, the startup queue and `/collect` without `question` queue **only new/unreviewed questions**, one job per question: new non-baseline families and baseline families that have been reviewed collectable; untouched baseline questions are skipped, and questions whose known variants are all solvable are skipped under `SOLVABLE_POLICY=skip_solvable`. |
| Packaging | Greedy ZIP packing under `DISCORD_UPLOAD_LIMIT_MB` (default 8 MB), max `DISCORD_MAX_ZIP_PARTS` parts, ≤ 10 attachments per message (preview + ZIP parts). `info.json` + per-task `payload.json`/`meta.json` include `question`, `type`, `captured from <sitekey>`, variant and reference-match info. |
| Cleanup | Media, ZIP parts, previews and reference copies are deleted immediately after delivery. Stale temp dirs are cleaned at startup (`jobs`, `notify`, `setup`) and periodically. |
| Target rotation | Every fetch uses a shuffled round-robin over **all enabled targets** (reshuffled each full pass) with per-target exponential cooldowns on 429/5xx errors and shared per-target request pacing (`HCAPTCHA_MIN_DELAY`..`HCAPTCHA_MAX_DELAY`) across all parallel workers — no fixed bias toward one sitekey. When `PROXY_URLS` is set, requests rotate round-robin across rotating + sticky proxies and temporarily skip proxies cooling down after 429/5xx/network failures (`PROXY_COOLDOWN_SECONDS=60` → `PROXY_MAX_COOLDOWN_SECONDS=600`). |
| Parallel workers | `COLLECT_WORKERS=3` fetch workers for `/collect`, the alert **Scrap** button, the auto queue and CLI `collect`; `SCRAP_WORKERS=3` (min 2, max 8) for `/scrap`. Extra workers are lightweight `HCaptchaClient.clone()` instances sharing version cache, per-target cooldowns, proxy rotation and per-target pacing, plus the `HSW_WORKERS` Playwright pool. |
| HSW worker pool | `HSW_WORKERS=1` Playwright thread (default 1 for 512 MB Render containers; capped automatically when cgroup limit ≤ 640 MB), owning a browser and solving HSW tokens / video frames. Prefers `chromium-headless-shell`, runs `--single-process --no-zygote` by default, blocks page network except a local stub document, recycles after `HSW_RECYCLE_SOLVES` (20) / `HSW_RECYCLE_SECONDS` (480), and automatically falls back through launch modes after repeated failures. |
| Solvability review | `/setup` scrapes fresh challenges across all enabled targets, previews each distinct **question+variant** as an ephemeral card with buttons **Model can solve / Model cannot solve / Skip**, and saves the decision per variant in the DB. The **Solvable** button on alert embeds saves the same per-variant decision without running `/setup` and without scraping anything. Previews are temporary only. |
| Variant detection | Deterministic structural signature (`var_<sha1[:16]>`) built only from `request_type`, `is_video`, `shape_type`, min/max shapes, min/max points, normalized answer set, task count and per-task entity counts. Same question + same structure ⇒ same variant every time; image bytes/URLs/task keys/tolerance/random tokens never affect it. |
| Solvability policy | `SOLVABLE_POLICY=skip_solvable` (default): variants marked **solvable** are *not* scraped by automatic or manual collections (alert **Scrap** button, auto queue, `/collect`, `/scrap`); **non-solvable** and all **unreviewed** variants remain eligible. New structural variants never inherit a `True` decision. `force:true` bypasses the policy for one `/collect` or `/scrap` job. |
| `/scrap` | Required `question` + `tasks`; optional `sitekey` (autocomplete, recommended), `host`, `reference` image attachment, `force`. Matches the question text across all formats/variants, spins up extra scraper(s), compresses the reference to ≤ 512 px JPEG (`REFERENCE_MAX_SIDE`, `REFERENCE_JPEG_QUALITY`) and keeps only tasks whose background (or drag entity for drag & drop) perceptually matches it. |
| Storage | MongoDB (`MONGODB_URI`, `MONGODB_DB`) via `AsyncMongoClient`; if unreachable at startup, logs a warning and falls back to `data/tracker.sqlite3` (automatic schema migration). |
| Web | `GET /health` (always open, used by Render + Docker healthcheck + self-ping), `GET /` operations dashboard and `GET /api/status`, protected by `ADMIN_API_KEY` (`?key=...`) when set. The dashboard is server-rendered and self-contained (inline CSS/SVG, no CDNs): KPI strip, bot/tracker/storage/collector/HSW panels, review-progress bar, active job cards, styled targets table, error callouts, 20 s auto-refresh, responsive down to mobile. |

---

## Quick start (local)

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env      # then fill in Discord values
python -m hctracker doctor  # checks config, storage, Playwright and one live fetch
python -m hctracker run     # bot + web server
```

Requirements: Python 3.12+ (tested on 3.12–3.14), Playwright Chromium, `discord.py==2.7.1` (persistent buttons use `discord.ui.DynamicItem`), `PyJWT`, `requests`, `aiohttp`, `tls-client`, `Pillow`, `pymongo[srv]`.

### Required `.env` values

```dotenv
DISCORD_BOT_TOKEN=...       # Bot token
DISCORD_CHANNEL_ID=...      # default alert + collection channel
DISCORD_OWNER_ID=...        # only this user may run collector commands
DISCORD_GUILD_ID=...        # optional: instant slash command sync in one guild
MONGODB_URI=mongodb://localhost:27017   # or Atlas URI; unreachable -> SQLite fallback
MONGODB_DB=hcaptcha_tracker
```

See `.env.example` for every option (targets, tracker, uploads, policy, `/scrap` + `/setup` limits, HSW worker tuning, proxies, web).

### Discord setup

1. Create an application at <https://discord.com/developers/applications> → **Bot** → copy the token.
2. Invite it to your server with scopes `bot` and `applications.commands` (Send Messages + Attach Files + Embed Links permissions).
3. Put the channel ID in `DISCORD_CHANNEL_ID`, your user ID in `DISCORD_OWNER_ID`, optionally a guild ID in `DISCORD_GUILD_ID` while testing.
4. Start the bot. On startup it syncs slash commands, registers the persistent alert buttons, cleans stale temp dirs, starts the tracker, the periodic cleanup loop and the Render self-ping (when `RENDER_EXTERNAL_URL` is set). Collection does **not** start automatically: new-challenge alerts wait for **Scrap**. Optionally set `AUTO_COLLECT_ON_START=true` to add a sequential startup queue that collects each **new/unreviewed question separately** (60 tasks normal / 10 tasks video).

---

## Slash commands

All commands require the owner (`DISCORD_OWNER_ID`) or, if that is unset, Manage Server permission.

| Command | Description |
| --- | --- |
| `/start` | Start the 24/7 background tracker loop immediately (or trigger an immediate poll cycle if already running) to watch all enabled sitekeys and alert on new drops. |
| `/stop` | Stop the 24/7 background tracker loop cleanly while keeping the bot, web dashboard, `/collect`, `/scrap`, and `/review` online. |
| `/terminal [filter] [live]` | Open a live, interactive activity console embed showing clean logs (questions seen, tracker polls, jobs, review decisions, and secret-free proxy/429 errors) with one-click filter & pause controls. |
| `/collect [question] [total] [drag_drop_cap] [video_cap] [sitekey] [force]` | Collect as per-question ZIP parts. **With `question`**: one job for that question (fuzzy match across formats); `total` defaults to **60 normal / 10 video**, caps default to 60 non-video / 10 video, `force:true` ignores the policy for this job. **Without `question`**: queues only new/unreviewed questions, one job per question; `total`, `drag_drop_cap` and `video_cap` are rejected because each question uses its own quota. Mixed-question ZIPs are never produced. |
| `/scrap question:<text> tasks:<n> [sitekey] [host] [reference:<image>] [force]` | Targeted scrape of one question. `sitekey` is recommended and has autocomplete; `host` overrides the host sent for the selected target(s), e.g. `discord.com` (bare domain). Uses `SCRAP_WORKERS` (min 2, default 3, max 8) parallel scrapers sharing the HSW worker pool and client state. With `reference`, the image is compressed and only matching tasks are accepted; worker progress shows `checked / matched / rejected`, and matching tasks get `reference_match` metadata plus `reference.jpg` in the job dir for the record. |
| `/setup [samples] [question] [sitekey] [include_reviewed]` | Scrape fresh challenges across all enabled sitekeys, show one ephemeral preview embed per distinct question+variant (up to 10), with buttons **Model can solve / Model cannot solve / Skip**. Decisions are saved per variant (`set_variant_solvable`); the final embed summarizes the session and scrape stats. |
| `/review` | **Continuous review mode** (no parameters): pauses background new-challenge tracking, cycles through all enabled sitekeys, and displays one challenge preview embed at a time with **✅ Solvable**, **📥 Scrap**, and **⏹️ Stop Review** buttons to rapidly populate the DB. |
| `/stop_review` | Stop active `/review` mode from anywhere and immediately resume background polling for new challenges. |
| `/status` | Tracker/storage/collector/HSW/target status embed, including variant review counts and policy. |
| `/newest [count] [include_baseline]` | Latest discovered families with format, source, variant review state. |
| `/targets` | Configured sitekeys, hosts, enabled flags and live runtime stats/cooldowns. |
| `/subscribe` / `/unsubscribe` | Add/remove this channel as an alert destination. |
| `/cancel` | Cancel the active collection in this channel; temp files are deleted. |

### Per-question quota and batch rules

- **One question per job.** `Collector.collect` requires `question` and raises `ValueError` otherwise; each job writes its own ZIP set, `info.json`, preview and batch record with that question.
- **Quota:** 60 tasks for a normal question (drag & drop + still area select), 10 tasks for a video question. A question counts as video only when every stored format family matching its text is video; if the same prompt also exists as a still/drag format, the normal 60-task quota applies (and the 10-task video cap still limits video tasks).
- **Auto queue (`AUTO_COLLECT_ON_START` and `/collect` without `question`):**
  - new (non-baseline) questions are queued unless the policy skips them because all known variants are model-solvable;
  - baseline questions are queued only after a review decision exists (a variant marked non-solvable or needs review makes the question collectable);
  - untouched baseline questions stay skipped;
  - questions are deduplicated across format families sharing the same canonical prompt; video questions (10 tasks) run before normal ones.
- **Alert button `Solvable`** acknowledges the click immediately in place (deferred update) before any DB write, then marks that question+variant model-solvable in the DB (same effect as `/setup`), adds a “Review saved” field to the embed and disables the button. It never starts a collection.
- **Alert button `Scrap`** acknowledges immediately (deferred “thinking” message) before any DB lookup, then starts a single-question job with its quota (60 normal / 10 video). The solvability policy still applies, so a variant marked solvable is skipped (use `/collect … force:true` or `/scrap … force:true` to override); unreviewed/non-solvable variants are scraped.
- **No interaction timeouts:** all interactive handlers (`/collect`, `/scrap`, `/subscribe`, `/unsubscribe`, alert buttons) call Discord's defer within the 3-second deadline before slow storage work, and preview rendering / ZIP packing run in worker threads so the event loop stays responsive.

### How `/setup` decisions drive collection

- Decisions are stored **per variant**: `families.variants[<var_key>].solvable = true | false | null`.
- `family.solvable` is only a summary: `true` if all known variants are `true`, `false` if all are `false`, otherwise `null` (`unreviewed`, `needs_review`, `solvable`, `unsolvable`, `mixed`).
- `SOLVABLE_POLICY=skip_solvable` (default): skip only variants whose own decision is `true`. Unreviewed or new variants remain eligible (alert **Scrap**, `/collect`, `/scrap`); a variant marked `false` remains eligible too.
- `SOLVABLE_POLICY=only_solvable`: collect only variants marked `true`.
- `SOLVABLE_POLICY=off`: ignore decisions.
- Every job’s progress line shows `policy`; skipped challenges increment `skipped_policy`.
- `/setup` cards always bypass the policy (they are reviewing, not collecting), and `/setup` stores observations/variants in the DB without keeping preview media.

### Variant signature (deterministic, structure-only)

`var_<sha1[:16]>` over canonical JSON of:

`rt` (request_type), `v` (is_video), `shape` (shape_type), `min_s/max_s` (shapes per image), `min_p/max_p` (points), sorted normalized `answers` + `has_answers`, `tasks` (tasklist length), `ents` (per-task entity counts).

Excluded on purpose: image bytes/URLs, `task_key`, `captcha_key`, tolerance/velocity/random tokens, question wording. The same question with a different structure (e.g. 1–3 shapes vs 1–4 shapes, 2 vs 3 images, different entity count, video vs still) gets a different variant key and must be reviewed separately — so a solved question can never silently hide a new format variant.

---

## Collection pipeline

1. Pick a target from the shuffled rotation (waits for the shared per-target pacing/cooldown slot); fetch via cached `api.js` version → `checksiteconfig` preflight → Playwright HSW solve from the `HSW_WORKERS` pool (`hsw_worker.py`) → `getcaptcha`. Parallel workers overlap network, HSW solves and media downloads while different sitekeys run in parallel.
2. Filter: allowed type → question matcher (one question only) → per-kind caps (60 non-video / 10 video by default) → solvability policy → download media to a unique staging dir (streaming, magic-byte sniffing, per-file/per-task caps, optional reference matching).
3. Accept under an `asyncio.Lock`: move staging dir to `tasks/task_NNNN`, write `payload.json` + `meta.json`.
4. Pack greedy ZIP parts under the upload limit, render a contact-sheet preview (off the event loop), compose Discord **embed** messages: the first message shows the question, type, captured-from, tasks/counts, archives, reference summary and the preview image via `attachment://`; extra ZIP-part messages get compact embeds. Plain `content` is kept as a CLI fallback.
5. Deliver sequentially (≤ 10 attachments per message, embeds via `discord.Embed`), replace the progress message with a final summary embed, then delete the job directory in `finally`.

Per-question ZIP layout (matches `dataset/` directly):

```
<request_type>/                  e.g. image_label_area_select or image_drag_drop
    task_<ms>_<suffix>/
        bg_0.jpg|webm            task image(s) or video (`bg_0`, `bg_1`, ...)
        piece_0.png              drag entities (`image_drag_drop`, if any)
        example_0.jpg            optional question example media
        info.json                request_type, question, timestamp, pieces_count, example_images, example_urls
```

Labels/answers are intentionally not included.

### Reference image matching (`imghash.py`)

Pure Pillow (no NumPy): 32×32 DCT pHash, dHash, aHash, 16×16 normalized gray cosine, mean RGB and three center-crop fingerprints (0.95 / 0.88 / 0.78) to tolerate resizes, recompression, mild crops/padding and brightness/contrast shifts. Calibrated on the repository dataset: all transforms match, distinct images are rejected. Media screening checks the task background first; for non-video tasks with entities it also checks drag entities (matched role `entity`, index recorded). `/scrap` rejects oversized (> 12 MB) or undecodable references before starting the job.

---

## CLI

```powershell
python -m hctracker run                      # bot + web dashboard
python -m hctracker doctor                   # config + storage + Playwright + live fetch
python -m hctracker probe [--samples 3] [--sitekey KEY]
python -m hctracker collect --question "..." [--total 20] [--workers 3] [--force] [--reference img.jpg]
python -m hctracker scrap --question "..." --tasks 5 [--sitekey KEY] [--host discord.com] [--workers 3] [--reference img.jpg] [--force]
python -m hctracker setup --samples 6 [--question "..."] [--sitekey KEY] [--include-reviewed]
```

`collect` requires `--question` (one question per run); without `--total` it uses the per-question quota (60 normal / 10 video). `--workers` defaults to `COLLECT_WORKERS=3` for `collect` and `SCRAP_WORKERS=3` (min 2) for `scrap` (max 8). `collect` / `scrap` keep ZIP parts, `preview.jpg` and `messages.txt` in `--out` (default `./batch_out` / `./scrap_out`). `setup` saves preview cards + `cards.txt` in `--out` (default `./setup_out`); use Discord `/setup` to save decisions interactively (the CLI sampler only stores observations/variants, not decisions).

---

## Storage

- **MongoDB** (primary when `MONGODB_URI` is set and reachable): collections `families`, `observations`, `subscriptions`, `batches`, `kv`. Documents mirror the SQLite schema, including `variants` and `reviewed_variant_keys`.
- **SQLite** (fallback): `data/tracker.sqlite3`, WAL mode, automatic migration adding `solvable`, `solvable_at`, `solvable_by`, `variants`, `reviewed_variant_keys`. Existing databases are upgraded in place.

`create_storage()` pings Mongo with a 5 s server-selection timeout; on any error it logs a warning and opens SQLite instead.

---

## Tests

```powershell
python -m pytest -q
```

Covered: variant signature determinism/structure-only behaviour, SQLite migration + variant-level solvability + policy + stats + review filters, imghash transform/negative calibration + reference compression, collector rotation/parallel workers/client clones/policy/force/reference filtering/ZIP metadata/cleanup, **per-question quota resolution + batch question selection + auto-quota collector flow**, **HSW worker pool parallel dispatch + shared client state/pacing + worker env clamping**, media drag-entity reference matching, `/setup` review sampler flow and temp cleanup, **alert embed + dynamic button templates + dashboard rendering**.

---

## Deploying to Render

See [`docs/RENDER.md`](docs/RENDER.md). Short version: push the hostable files (the `hcap-tracker/` folder contains the exact set: `hctracker/`, `Dockerfile`, `render.yaml`, `requirements.txt`, `.env.example`, docs) to GitHub, create a Blueprint from `render.yaml` (Docker runtime, `/health` check, free plan), fill the secret env vars when prompted (`DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_OWNER_ID`, `DISCORD_GUILD_ID`, `MONGODB_URI`, `ADMIN_API_KEY`, plus optional `PROXY_URLS` / `TARGETS_JSON`), deploy. `.env` is intentionally **not** in the hosted folder (it is git/docker-ignored); on Render the same values go into the dashboard Environment settings. `render.yaml` pins `TMP_DIR=/tmp/hctracker` and `DATA_DIR=/app/data`, and the self-ping loop keeps the service warm via `RENDER_EXTERNAL_URL`.

### Docker (local or any host)

```powershell
docker build -t hcaptcha-tracker .
docker run --rm -p 8080:8080 --env-file .env -v hctracker_data:/app/data hcaptcha-tracker
```

Health check: `GET http://127.0.0.1:8080/health`.

---

## Notes / limits

- Public sitekeys in `DEFAULT_TARGETS` are not secrets. Override targets with `TARGETS_JSON`; disabled targets are never used by the tracker/auto queue and are rejected by `/collect` and `/scrap`.
- **Proxies (optional):** set `PROXY_URLS` (comma- or newline-separated) or `PROXY_FILE`. Both residential styles work with the full hCaptcha flow: sticky sessions (same exit IP for a session) and rotating endpoints (new exit IP per request). Leave `PROXY_URLS` empty to use the host IP. Parallel workers rotate round-robin across the list (so sticky sessions are spread out and rarely reused) and share per-target pacing/cooldowns. A proxy that returns 429, 5xx, bad JSON or a network error is cooled down exponentially (`PROXY_COOLDOWN_SECONDS=60` up to `PROXY_MAX_COOLDOWN_SECONDS=600`) and skipped until ready; a successful challenge resets its failure streak. The dashboard shows configured proxies + cooling count, and `/status` exposes secret-free proxy pool stats. Validate a proxy with `python -m hctracker probe --samples 1` before enabling it in production; lower `COLLECT_WORKERS`/`SCRAP_WORKERS` or raise `HCAPTCHA_MIN_DELAY`/`HCAPTCHA_MAX_DELAY` if you still see 429s.
- **HSW on 512 MB containers:** `HSW_WORKERS=1` Playwright lane starts with `chromium-headless-shell` + `--single-process --no-zygote`, blocks page network and recycles the browser (`HSW_RECYCLE_SOLVES=20`, `HSW_RECYCLE_SECONDS=480`). On containers with cgroup memory ≤ 640 MB, `HSW_WORKERS` > 1 is automatically capped to `1` to avoid OOM restarts (set `HSW_FORCE_MULTI=true` to override). Tune via `HSW_WORKERS`, `HSW_HEADLESS_CHANNEL`, `HSW_SINGLE_PROCESS`, `HSW_RECYCLE_SOLVES`, `HSW_RECYCLE_SECONDS`.
- Respect hCaptcha’s terms and the target sites’ policies; use proxies (`PROXY_URLS` / `PROXY_FILE`) and conservative pacing if you collect at volume.
- The bundled Playwright browser is required for the HSW solve step and video frame extraction; the Dockerfile installs Chromium with system dependencies (`playwright install --with-deps chromium` includes the headless shell).
- Existing dataset tooling (`scraper_v2.py`, `scraper.py`, `hsw.py`, `motion.py`, `server.py`, `prepare_dataset.py`, `labeling_dashboard.html`, `dataset/`) is untouched and independent of the `hctracker` package.
