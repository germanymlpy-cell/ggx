# Deploying hcaptcha-tracker on Render

This guide deploys the bot as a **Docker Web Service** on [Render](https://render.com) with:

- `/health` health check (port `8080`)
- the Discord bot attached to your channel
- MongoDB Atlas (or another MongoDB) storage with automatic SQLite fallback
- optional self-ping keepalive using Render's `RENDER_EXTERNAL_URL`

---

## 1. Prerequisites

- A GitHub repository containing this project (`render.yaml` and `Dockerfile` at the root).
- A Discord application + bot token (see section 4).
- Optional but recommended: a free MongoDB Atlas cluster.
- A Render account.

The Docker build installs Python dependencies and Playwright Chromium with system libraries (`~1–2 GB` build, few minutes on first deploy). Nothing else needs to be installed on Render.

---

## 2. Push the code to GitHub

```powershell
git init
git add .
git commit -m "hCaptcha tracker + collector bot"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

`.gitignore` already excludes `.env`, local SQLite data, output folders, caches and the `dataset/` folder.
`.dockerignore` excludes `.env`, `data/`, `dataset/`, local outputs and caches from the image.

> **Never commit `.env`.** Secrets belong in Render's Environment settings.

---

## 3. MongoDB (optional, recommended)

SQLite works as a fallback, but Render's filesystem is ephemeral unless you attach a paid persistent disk. For durable state across deploys use MongoDB Atlas:

1. Create a free M0 cluster at <https://www.mongodb.com/cloud/atlas>.
2. **Database Access** → add a database user (read/write on the database).
3. **Network Access** → allow Render (e.g. `0.0.0.0/0` for simplicity, or the Render static outbound IPs on a paid plan).
4. Copy the connection string (`mongodb+srv://user:pass@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority`).

Set on Render:

| Variable | Value |
| --- | --- |
| `MONGODB_URI` | your Atlas connection string |
| `MONGODB_DB` | `hcaptcha_tracker` (default) |

If Atlas is unreachable at startup, the bot logs `MongoDB unavailable (...); falling back to local SQLite` and writes `data/tracker.sqlite3` (under `/app/data`). If you intentionally run SQLite-only on Render, **attach a Render Disk** mounted at `/app/data` (e.g. 1 GB) so the database survives redeploys; with no disk, SQLite is lost on every deploy.

---

## 4. Create the Discord bot

1. Go to <https://discord.com/developers/applications> → **New Application** (name it e.g. `hCaptcha Tracker`).
2. **Bot** tab → **Reset Token** → copy the token into `DISCORD_BOT_TOKEN`.
   - No privileged intents are required (the bot only uses slash commands, buttons and channel sends).
3. **General Information** → copy the **Application ID**.
4. Invite URL (replace `<APP_ID>`):

   ```
   https://discord.com/oauth2/authorize?client_id=<APP_ID>&scope=bot%20applications.commands&permissions=52224
   ```

   `52224` = View Channels + Send Messages + Embed Links + Attach Files (add Read Message History if you use it). Open the URL and add the bot to your server.
5. In Discord: **User Settings → Advanced → Developer Mode** on, then right-click the target channel → **Copy Channel ID** → `DISCORD_CHANNEL_ID`; right-click your avatar → **Copy User ID** → `DISCORD_OWNER_ID`. For instant slash command sync while testing, also copy the server ID → `DISCORD_GUILD_ID`.

---

## 5. Deploy with the Blueprint (`render.yaml`)

1. Render dashboard → **New → Blueprint** → select your GitHub repo.
2. Render reads `render.yaml`:
   - service type `web`, runtime `docker`, `healthCheckPath: /health`
   - `PORT=8080`, `WEB_HOST=0.0.0.0`, `DATA_DIR=/app/data`, `TMP_DIR=/tmp/hctracker`
   - tracker, collection, upload and policy defaults
3. Fill the **secret** variables marked `sync: false` when prompted (or after creation under **Environment**):

   | Variable | Required | Notes |
   | --- | --- | --- |
   | `DISCORD_BOT_TOKEN` | yes | Bot token from section 4 |
   | `DISCORD_CHANNEL_ID` | yes | Default alerts + collection channel |
   | `DISCORD_OWNER_ID` | recommended | Only this user can run commands (if blank: Manage Server permission) |
   | `DISCORD_GUILD_ID` | optional | Guild ID for instant command sync |
   | `MONGODB_URI` | optional | Atlas URI; blank/unreachable ⇒ SQLite |
   | `MONGODB_DB` | optional | Default `hcaptcha_tracker` |
   | `ADMIN_API_KEY` | optional | Protects `/` and `/api/status` (`?key=...`); `/health` stays open |
   | `PROXY_URLS` | optional | Comma-separated proxy URLs |
   | `TARGETS_JSON` | optional | JSON array overriding default public sitekeys |

4. `render.yaml` requests the **Free** plan (512 MB, matching the bot's design). `SELF_PING_ENABLED=true` pings `RENDER_EXTERNAL_URL/health` every 10 minutes to keep the instance awake; free instances can still be restarted or spun down by Render at any time. For guaranteed always-on operation change `plan: free` to `plan: starter` in `render.yaml` (or in the Render dashboard after creation).
5. Click **Apply** / **Deploy**. The first build installs requirements + Chromium (several minutes).

### Manual Web Service (alternative)

If you prefer not to use `render.yaml`:

- **New → Web Service** → connect repo → Runtime **Docker**
- Dockerfile path `./Dockerfile`, Docker command empty (image `CMD` runs `python -m hctracker run`)
- Health check path `/health`
- Add the environment variables above

---

## 6. Verify the deployment

1. **Logs** should show:

   ```
   storage backend: mongodb        (or sqlite when Mongo is absent/unreachable)
   HSW browser launched (chromium-headless-shell+single-process)
   hCaptcha api version: <hash>
   registered persistent alert buttons (Solvable, Scrap)
   synced N slash command(s)       (to guild ... when DISCORD_GUILD_ID is set)
   logged in as <BotName>
   ```

2. **Health check**:

   ```powershell
   curl https://<your-service>.onrender.com/health
   ```

   Returns JSON with `"status": "ok"`, `"bot_ready": true`, tracker state and active job count.

3. **Dashboard**: `https://<your-service>.onrender.com/?key=<ADMIN_API_KEY>` (or `/` if no key) shows a self-contained operations dashboard (no external CDNs): header with overall status and uptime, KPI strip (bot, new families, tracker cycles, HSW solve health, active jobs, storage), bot/tracker/storage & review/collector/HSW/active-job panels, review-progress bars, highlighted error callouts and a styled targets table. It refreshes every 20 s and is responsive. `GET /api/status` returns the same snapshot as JSON; `GET /health` stays open for Render checks.

4. **Discord**: run `/status` and `/targets`. Slash commands appear immediately when `DISCORD_GUILD_ID` is set; global sync can take up to an hour.

5. **First cycle**: after `TRACKER_STARTUP_DELAY_SECONDS` (12 s) the tracker samples each enabled target, seeds the baseline catalog (`SEED_BASELINE=true`) and alerts only on new families/variants. Each alert is a Discord embed (question, type, captured from, first seen, variant, review state, collection policy, actions, preview image) with **Solvable** and **Scrap** buttons. Collection is manual by default: the bot does **not** scrape until **Scrap** is pressed (or `/collect` is run). Optionally set `AUTO_COLLECT_ON_START=true` to run a startup queue after the first tracker cycle: every **new/unreviewed question** is then collected by its own job (60 tasks normal / 10 tasks video), one after another, posting progress + per-question ZIP parts in `DISCORD_CHANNEL_ID` and deleting temp files immediately after upload. Untouched baseline questions and questions whose variants are all solvable are not queued.

---

## 7. Reviewing solvability with `/setup`

1. In Discord run `/setup` (default 6 cards, max 10). The bot samples live challenges with random rotation across all enabled sitekeys, downloads media to `/tmp/hctracker/setup/<id>`, renders a preview contact sheet, and deletes the temp dir immediately.
2. Each ephemeral card shows the question, type, capture source, variant key/descriptor and a preview, with buttons:
   - **Model can solve** → `variants[<key>].solvable = true` → this exact variant is skipped by future collections under `SOLVABLE_POLICY=skip_solvable`.
   - **Model cannot solve** → `solvable = false` → keeps being collected.
   - **Skip** → no change (variant remains unreviewed/collectable).
3. `/setup` itself always bypasses the collection policy while sampling. New structural variants discovered later stay unreviewed and collectable until reviewed; re-run `/setup` (optionally `include_reviewed:true`).
4. Change policy globally via `SOLVABLE_POLICY` (`skip_solvable` default, `only_solvable`, `off`), or bypass for a single job with `force:true` on `/collect` or `/scrap`.
5. New-challenge alerts carry two persistent buttons:
   - **✅ Solvable** saves `variants[<key>].solvable = true` for that question+variant (the same decision `/setup` stores), adds a “Review saved” field to the embed and disables the button. It **never** scrapes.
   - **📥 Scrap** starts a single-question job immediately with the question's quota (60 tasks normal / 10 tasks video). The solvability policy still applies: if the variant was marked solvable it is skipped and nothing is scraped (use `/collect … force:true` or `/scrap … force:true` to override; change a wrong decision with `/setup`).

Previews are never written to the database and are not stored outside the Discord ephemeral message.

---

## 8. Manual collection, auto queue and `/collect`

- **Manual by default:** `AUTO_COLLECT_ON_START=false`, so a new-challenge alert never starts scraping by itself — press **Scrap** on the alert embed or run `/collect`. Set `AUTO_COLLECT_ON_START=true` only if you want the opt-in startup queue below.
- **Never mixed:** each job handles one question only; its ZIP parts, `info.json` and preview contain only that question's tasks. Mixed batches are rejected by the collector.
- **Quotas:** 60 tasks for a normal question, 10 tasks for a video question. A question is video only when all stored format families for its text are video; otherwise the normal 60-task quota applies (video tasks are still capped at 10). `CollectRequest(total=None)` resolves the quota automatically.
- **`/collect` without `question`** queues new/unreviewed questions sequentially, one job per question, using the same selection rules as the optional startup queue: new non-baseline questions, plus baseline questions that have a review decision; untouched baseline questions and groups whose variants are all solvable (under `skip_solvable`) are skipped. `total`, `drag_drop_cap` and `video_cap` cannot be combined with an empty `question`.
- **`/collect question:"..."`** collects that one question; `total` defaults to its quota and explicit values/caps win; `force:true` bypasses the policy for the job.
- **Alert Scrap button** collects that single question immediately with its quota (60 normal / 10 video) using the stored question family as anchor; the solvability policy applies (solvable variants are skipped; `/collect force:true` or `/scrap force:true` overrides). **Solvable** only saves the decision and does not start a job.

---

## 9. Targeted scraping with `/scrap`

```
/scrap question:"Click all cells where two lines overlap" tasks:10 sitekey:<autocomplete> [host:discord.com] [reference:<image>] [force:false]
```

- `question` (required) is fuzzy-matched against all known question families and applied to every format (`image_drag_drop`, `image_label_area_select`, video).
- `tasks` (required) = number of challenge bundles to collect (1–300). A challenge bundle contains up to 16 task images (usually 1–3).
- `sitekey` (optional, recommended): limits to one enabled sitekey; autocomplete lists label · key prefix · host. Disabled sitekeys are rejected.
- `host` (optional): bare host override applied to the selected target(s).
- Extra scraper(s): `/scrap` runs `SCRAP_WORKERS` clients in parallel (min 2, default 3, max 8: main client + extra `HCaptchaClient.clone()` workers) sharing the `HSW_WORKERS` Playwright pool and runtime state (version cache, per-target cooldowns, proxy rotation, per-target pacing). Client-side rotation still spreads attempts across the selected targets (or all enabled targets when no sitekey is given).
- `reference` (optional attachment): compressed to ≤ 512 px JPEG (default quality 78) and fingerprinted. Only tasks whose background — or drag entities for `image_drag_drop` — perceptually match are accepted. Progress shows `reference match: checked X, matched Y`; rejected challenges continue until tasks/time/attempt limits. The compressed reference is saved as `reference.jpg` in the job dir only for the duration of the job and deleted after delivery.
- `force:true` ignores `SOLVABLE_POLICY` for this job.

Default `/scrap` budget: `SCRAP_TIME_LIMIT_SECONDS=240`, `SCRAP_MAX_ATTEMPTS=600`, `SCRAP_WORKERS=3`.

---

## 10. Resource notes (Render 512 MB)

- **Playwright worker pool:** `HSW_WORKERS=1` background thread (lane) by default on 512 MB Render containers, owning one browser for tracker, HSW solves, video frame extraction and all collection workers. Tuned for 512 MB:
  - prefers the `chromium-headless-shell` channel (falls back to full Chromium automatically if unavailable);
  - runs `--single-process --no-zygote` by default (`HSW_SINGLE_PROCESS=true`) and falls back to multi-process mode after repeated failures;
  - blocks every page network request except a local stub document (`hsw.js` is fetched from Python and injected from memory);
  - pings the page before reuse, force-restarts after a crash, and recycles the browser after `HSW_RECYCLE_SOLVES=20` solves or `HSW_RECYCLE_SECONDS=480` seconds;
  - automatically caps `HSW_WORKERS` to `1` when cgroup RAM ≤ 640 MB unless `HSW_FORCE_MULTI=true` is set;
  - env overrides: `HSW_WORKERS`, `HSW_HEADLESS_CHANNEL`, `HSW_SINGLE_PROCESS`, `HSW_RECYCLE_SOLVES`, `HSW_RECYCLE_SECONDS`.
- **Fetch workers:** `COLLECT_WORKERS=2` in `render.yaml` (`3` default) is used by `/collect`, the alert **Scrap** button, the auto queue and CLI `collect`; `SCRAP_WORKERS=2` in `render.yaml` (`3` default) by `/scrap`. Extra workers are lightweight `HCaptchaClient.clone()` instances, not extra browsers.
- **Memory tuning on 512 MB:** `HSW_WORKERS=1` keeps total container RSS comfortably inside 512 MB. On paid Starter/Standard instances (`HSW_WORKERS=2`–`4`), multiple HSW lanes run concurrently.
- Media is streamed and written to `TMP_DIR` (`/tmp/hctracker`), never held in memory as a whole batch; each task is capped by `MAX_MEDIA_FILE_BYTES` (5 MB) and `MAX_MEDIA_BYTES_PER_TASK` (6 MB), and total job bytes by `COLLECT_MAX_TOTAL_MB` (180 MB) / ZIP capacity.
- Startup and every 30 minutes remove stale temp job/notify/setup directories.
- **Proxies (optional):** `PROXY_URLS` accepts HTTP/SOCKS URLs, comma- or newline-separated (or use `PROXY_FILE`). Both sticky residential sessions (same exit IP across requests in the session) and rotating endpoints (new exit IP per request) pass the full `checksiteconfig → HSW → getcaptcha` flow; validate a proxy with `python -m hctracker probe --samples 1` before enabling it. Workers rotate round-robin across the list; a proxy cooling down after 429/5xx/bad JSON/network errors is skipped (`PROXY_COOLDOWN_SECONDS=60` doubling to `PROXY_MAX_COOLDOWN_SECONDS=600`) and reset on success. Proxy URLs/credentials are never logged; only position numbers (`proxy #3 of 102 cooling down ...`) and secret-free pool stats appear in logs/dashboard/`/status`.

---

## 11. Operations

- **Update env vars**: Render → service → **Environment** → edit → **Save Changes** (service restarts; persistent state stays in MongoDB or the attached disk).
- **Rotate Discord token**: reset in Developer Portal, update `DISCORD_BOT_TOKEN` on Render, redeploy/restart.
- **View collected questions**: `/status` shows active/last job, review counts and policy; the dashboard shows active jobs + last progress. ZIPs delivered to Discord are the only copies (temp files are deleted after upload).
- **Backups**: MongoDB Atlas snapshots, or copy `data/tracker.sqlite3` if using SQLite with a persistent disk.
- **Logs**: Render → service → **Logs**. Useful lines: `HSW browser launched (...)`, `HSW browser recycled after ...`, `accepted N/M [kind] ... via host`, `reference image ... matching enabled`, `setup sample ...`, `job ... delivered`, `rate limited on ... cooling down`, `proxy #N of M cooling down ...`.
- **Rate limits / 429s**: targets enter exponential cooldown (15 s → 180 s) shared by all workers and are skipped by the rotation until ready. Parallel workers space requests to the same target by `HCAPTCHA_MIN_DELAY`..`HCAPTCHA_MAX_DELAY`; different sitekeys still run concurrently. With `PROXY_URLS`, a proxy that hits a 429/5xx/network error is additionally cooled down and skipped (`PROXY_COOLDOWN_SECONDS` → `PROXY_MAX_COOLDOWN_SECONDS`); the dashboard **Proxies configured** row shows how many are cooling down. Raise delays or lower worker counts if needed.

---

## 12. Troubleshooting

| Symptom | Fix |
| --- | --- |
| Deploy fails during build | Check Render build logs; Playwright Chromium install needs ~2 GB ephemeral disk (default is fine). |
| `429 Too Many Requests` / `Cloudflare Error 1015` on Discord login | Render's shared outbound IP was temporarily rate-limited by Cloudflare on `discord.com`. The web server now stays alive (`/health` returns `200`, no `502` crash loop), skips unchanged command syncs on restart (`SYNC_COMMANDS_ON_START=true`), rotates through HTTP proxies from `PROXY_URLS` (`DISCORD_PROXY_FALLBACK=true`) or `DISCORD_PROXY`, and backs off cleanly (`60s` → `600s`). |
| `/health` returns 503 or times out | Service still building/starting. Verify the service exposes `PORT=8080` and `WEB_HOST=0.0.0.0` (defaults in `render.yaml` / Dockerfile). |
| Slash commands missing | Set `DISCORD_GUILD_ID` to your server ID for instant sync and restart; otherwise wait up to 1 h for global sync. Ensure the bot was invited with `applications.commands`. |
| “You are not authorized” | Set `DISCORD_OWNER_ID` to your Discord user ID (or clear it and grant Manage Server). |
| New challenges never alert | Keep `SEED_BASELINE=true` (alerts only for new families/variants) and check `/status` for tracker errors, rate limits or HSW errors. |
| Alert buttons stopped working | Buttons are `DynamicItem` templates registered in `setup_hook`; make sure the bot was restarted on the current version (`registered persistent alert buttons` in logs). Custom IDs are `hct:collect:<family_id>` and `hct:msolve:<family_id>:<variant_key>`. |
| HSW errors / `Target crashed` / memory kills | Each Playwright lane recycles its browser and prefers the headless shell. If errors persist, set `HSW_WORKERS=1` (or `HSW_SINGLE_PROCESS=false`), confirm `chromium-headless-shell` is installed, raise instance memory (Starter plan), or lower `HSW_RECYCLE_SOLVES` (e.g. 10) so the browser restarts more often. Check `/health` and the dashboard HSW panel for `workers`, `launch_mode`, restarts and last error. |
| `/setup` shows no samples | Lower traffic or all sampled variants already reviewed. Try another sitekey, `include_reviewed:true`, raise `SETUP_MAX_ATTEMPTS` / `SETUP_TIME_LIMIT_SECONDS`, or check `/targets` for cooldowns/autopass. |
| `/collect` says “No new/unreviewed questions” | All baseline questions are still untouched or all known variants are model-solvable under the current policy. Pass `question:"..."` to collect a specific question, review with `/setup`, or use `force:true` with a question. |
| `/scrap` returns 0 tasks | Widen `sitekey`/host, raise `SCRAP_TIME_LIMIT_SECONDS` / `SCRAP_MAX_ATTEMPTS`, or check `skipped_policy` (a model-solvable variant is skipped unless `force:true`). For reference matching, confirm the picture actually appears in the challenge backgrounds. |
| `MongoDB unavailable ... falling back to local SQLite` | Check Atlas URI, DB user password, and Network Access allowlist. Without a disk, SQLite data resets on redeploy. |
| Logs show `Playwright browser launch failed` | Look earlier in the logs for missing libraries; the Dockerfile’s `playwright install --with-deps chromium` must run during build (don’t override the Dockerfile CMD). Try `HSW_HEADLESS_CHANNEL=` to allow full Chromium first. |
| ZIP upload rejected by Discord (413) | Lower `DISCORD_UPLOAD_LIMIT_MB` (e.g. 7 on non-boosted servers) or lower `MAX_MEDIA_BYTES_PER_TASK`; packing re-checks actual ZIP sizes against the limit. |
