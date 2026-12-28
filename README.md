# hCaptcha Tracker + Collector Bot

Production-ready tracker for **new hCaptcha challenges** with a Discord bot that can:

- watch all configured sitekeys and alert on **new challenge families / new structural variants**
- collect training data as Discord ZIP parts (auto-deleted right after sending)
- review solvability per **question + variant** with `/setup` (two-option cards with previews)
- run targeted `/scrap` jobs for one question across all formats, with optional **reference-image matching**
- store everything in **MongoDB** with automatic **SQLite fallback**
- expose `/health` and a small dashboard for Render (Docker, port `8080`)

Only `image_drag_drop` and `image_label_area_select` tasks are collected (`image_label_area_select` with `vlas=true` is treated as **video**). `image_label_binary` and unknown types are ignored.

---

## Features

| Area | Details |
| --- | --- |
| Tracker | Samples all enabled targets every `TRACKER_INTERVAL_SECONDS`, stores families + observations, seeds a 53-prompt baseline catalog v2 so only genuinely new questions alert (`SEED_BASELINE=false` alerts on everything). |
| Alerts | New family (🆕) or new structural variant (🧬) alert with question, type (`image_label_area_select`, video label), source sitekey/host, preview image and a persistent “Collect 100 of this question” button (`hct:collect:<family_id>`). |
| Collector quotas | Default `total=100`, drag & drop cap `60`, video cap `10`, rest still-image area select. Question batches default caps to `total`. Caps are configurable per command / in auto batch. |
| Packaging | Greedy ZIP packing under `DISCORD_UPLOAD_LIMIT_MB` (default 8 MB), max `DISCORD_MAX_ZIP_PARTS` parts, ≤ 10 attachments per message (preview + ZIP parts). `info.json` + per-task `payload.json`/`meta.json` include `question`, `type`, `captured from <sitekey>`, variant and reference-match info. |
| Cleanup | Media, ZIP parts, previews and reference copies are deleted immediately after delivery. Stale temp dirs are cleaned at startup (`jobs`, `notify`, `setup`) and periodically. |
| Target rotation | Every fetch uses a shuffled round-robin over **all enabled targets** (reshuffled each full pass) with per-target cooldowns on 429/5xx errors — no fixed bias toward one sitekey. |
| Parallel scrapers | `CollectRequest.parallel_workers` + extra `HCaptchaClient` instances share one persistent Playwright `HswWorker` (cheap on Render 512 MB). `/scrap` defaults to `SCRAP_WORKERS=2` (main + one dedicated extra scraper). |
| Solvability review | `/setup` scrapes fresh challenges across all enabled targets, previews each distinct **question+variant** as an ephemeral card with buttons **Model can solve / Model cannot solve / Skip**, and saves the decision per variant in the DB. Previews are temporary only. |
| Variant detection | Deterministic structural signature (`var_<sha1[:16]>`) built only from `request_type`, `is_video`, `shape_type`, min/max shapes, min/max points, normalized answer set, task count and per-task entity counts. Same question + same structure ⇒ same variant every time; image bytes/URLs/task keys/tolerance/random tokens never affect it. |
| Solvability policy | `SOLVABLE_POLICY=skip_solvable` (default): variants marked **model can solve** are *not* scraped; **model cannot solve** and all **unreviewed** variants keep being scraped. New structural variants never inherit a `True` decision. `force:true` bypasses the policy for one job. |
| `/scrap` | Required `question` + `tasks`; optional `sitekey` (autocomplete, recommended), `host`, `reference` image attachment, `force`. Matches the question text across all formats/variants, spins up extra scraper(s), compresses the reference to ≤ 512 px JPEG (`REFERENCE_MAX_SIDE`, `REFERENCE_JPEG_QUALITY`) and keeps only tasks whose background (or drag entity for drag & drop) perceptually matches it. |
| Storage | MongoDB (`MONGODB_URI`, `MONGODB_DB`) via `AsyncMongoClient`; if unreachable at startup, logs a warning and falls back to `data/tracker.sqlite3` (automatic schema migration). |
| Web | `GET /health` (always open, used by Render + Docker healthcheck + self-ping), `GET /` HTML dashboard and `GET /api/status`, protected by `ADMIN_API_KEY` (`?key=...`) when set. |

---

## Quick start (local)

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env      # then fill in Discord values
python -m hctracker doctor  # checks config, storage, Playwright and one live fetch
python -m hctracker run     # bot + web server
```

Requirements: Python 3.12+ (tested on 3.12–3.14), Playwright Chromium. `PyJWT`, `requests`, `aiohttp`, `tls-client`, `Pillow`, `pymongo[srv]`, `discord.py`.

### Required `.env` values

```dotenv
DISCORD_BOT_TOKEN=...       # Bot token
DISCORD_CHANNEL_ID=...      # default alert + auto-collect channel
DISCORD_OWNER_ID=...        # only this user may run collector commands
DISCORD_GUILD_ID=...        # optional: instant slash command sync in one guild
MONGODB_URI=mongodb://localhost:27017   # or Atlas URI; unreachable -> SQLite fallback
MONGODB_DB=hcaptcha_tracker
```

See `.env.example` for every option (targets, tracker, uploads, policy, `/scrap` + `/setup` limits, proxies, web).

### Discord setup

1. Create an application at <https://discord.com/developers/applications> → **Bot** → copy the token.
2. Invite it to your server with scopes `bot` and `applications.commands` (Send Messages + Attach Files + Embed Links permissions).
3. Put the channel ID in `DISCORD_CHANNEL_ID`, your user ID in `DISCORD_OWNER_ID`, optionally a guild ID in `DISCORD_GUILD_ID` while testing.
4. Start the bot. On startup it syncs slash commands, cleans stale temp dirs, starts the tracker, the periodic cleanup loop, the Render self-ping (when `RENDER_EXTERNAL_URL` is set) and — if `AUTO_COLLECT_ON_START=true` — the startup batch (default 100 tasks, drag cap 60, video cap 10).

---

## Slash commands

All commands require the owner (`DISCORD_OWNER_ID`) or, if that is unset, Manage Server permission.

| Command | Description |
| --- | --- |
| `/collect [total] [question] [drag_drop_cap] [video_cap] [sitekey] [force]` | Batch collection into ZIP parts. Without `question`: mixed batch (defaults 100 / drag 60 / video 10). With `question`: fuzzy question match across formats; caps default to `total`. `force:true` ignores the solvability policy for this job. |
| `/scrap question:<text> tasks:<n> [sitekey] [host] [reference:<image>] [force]` | Targeted scrape of one question. `sitekey` is recommended and has autocomplete; `host` overrides the host sent for the selected target(s), e.g. `discord.com` (bare domain). Uses `SCRAP_WORKERS` (min 2) parallel scrapers sharing the HSW browser. With `reference`, the image is compressed and only matching tasks are accepted; worker progress shows `checked / matched / rejected`, and matching tasks get `reference_match` metadata plus `reference.jpg` in the job dir for the record. |
| `/setup [samples] [question] [sitekey] [include_reviewed]` | Scrape fresh challenges across all enabled sitekeys, show one ephemeral preview card per distinct question+variant (up to 10), with buttons **Model can solve / Model cannot solve / Skip**. Decisions are saved per variant (`set_variant_solvable`); the final message summarizes the session and scrape stats. |
| `/status` | Tracker/storage/collector/HSW/target status embed, including variant review counts and policy. |
| `/newest [count] [include_baseline]` | Latest discovered families with format, source, variant review state. |
| `/targets` | Configured sitekeys, hosts, enabled flags and live runtime stats/cooldowns. |
| `/subscribe` / `/unsubscribe` | Add/remove this channel as an alert destination. |
| `/cancel` | Cancel the active collection in this channel; temp files are deleted. |

### How `/setup` decisions drive collection

- Decisions are stored **per variant**: `families.variants[<var_key>].solvable = true | false | null`.
- `family.solvable` is only a summary: `true` if all known variants are `true`, `false` if all are `false`, otherwise `null` (`unreviewed`, `needs_review`, `solvable`, `unsolvable`, `mixed`).
- `SOLVABLE_POLICY=skip_solvable` (default): skip only variants whose own decision is `true`. Unreviewed or new variants are always collected; a variant marked `false` keeps being collected.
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

1. Pick a target from the shuffled rotation; fetch via cached `api.js` version → `checksiteconfig` preflight → Playwright HSW solve (`hsw_worker.py`) → `getcaptcha`.
2. Filter: allowed type → question matcher → per-kind caps → solvability policy → download media to a unique staging dir (streaming, magic-byte sniffing, per-file/per-task caps, optional reference matching).
3. Accept under an `asyncio.Lock`: move staging dir to `tasks/task_NNNN`, write `payload.json` + `meta.json`.
4. Pack greedy ZIP parts under the upload limit, render a contact-sheet preview, compose Discord messages (question, type, captured-from, counts, reference summary).
5. Deliver sequentially (≤ 10 attachments per message), then delete the job directory in `finally`.

Batch layout inside each ZIP:

```
info.json                 question, type, captured_from[], counts, parts, tasks[] metadata
tasks/task_0001/
    payload.json          raw getcaptcha payload
    meta.json             question, type, sitekey/host, kind, variant_key/descriptor, reference_match, files
    task_00_bg.jpg|webm   task image or video
    task_00_entity_0.png  drag entities (coords/size in meta.json)
    ...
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
python -m hctracker collect --total 20 [--question "..."] [--workers 2] [--force] [--reference img.jpg]
python -m hctracker scrap --question "..." --tasks 5 [--sitekey KEY] [--host discord.com] [--workers 2] [--reference img.jpg] [--force]
python -m hctracker setup --samples 6 [--question "..."] [--sitekey KEY] [--include-reviewed]
```

`collect` / `scrap` keep ZIP parts, `preview.jpg` and `messages.txt` in `--out` (default `./batch_out` / `./scrap_out`). `setup` saves preview cards + `cards.txt` in `--out` (default `./setup_out`); use Discord `/setup` to save decisions interactively (the CLI sampler only stores observations/variants, not decisions).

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

Covered: variant signature determinism/structure-only behaviour, SQLite migration + variant-level solvability + policy + stats + review filters, imghash transform/negative calibration + reference compression, collector rotation/parallel workers/policy/force/reference filtering/ZIP metadata/cleanup, media drag-entity reference matching, `/setup` review sampler flow and temp cleanup.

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

- Public sitekeys in `DEFAULT_TARGETS` are not secrets. Override targets with `TARGETS_JSON`; disabled targets are never used by the tracker/auto batches and are rejected by `/collect` and `/scrap`.
- Respect hCaptcha’s terms and the target sites’ policies; use proxies (`PROXY_URLS` / `PROXY_FILE`) and conservative pacing if you collect at volume.
- The bundled Playwright browser is required for the HSW solve step and video frame extraction; the Dockerfile installs Chromium with system dependencies.
- Existing dataset tooling (`scraper_v2.py`, `scraper.py`, `hsw.py`, `motion.py`, `server.py`, `prepare_dataset.py`, `labeling_dashboard.html`, `dataset/`) is untouched and independent of the `hctracker` package.
