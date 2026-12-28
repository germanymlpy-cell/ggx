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
   | `DISCORD_CHANNEL_ID` | yes | Default alerts + auto-collect channel |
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
   hCaptcha api version: <hash>
   registered N persistent collect button(s)
   synced N slash command(s)       (to guild ... when DISCORD_GUILD_ID is set)
   logged in as <BotName>
   ```

2. **Health check**:

   ```powershell
   curl https://<your-service>.onrender.com/health
   ```

   Returns JSON with `"status": "ok"`, `"bot_ready": true`, tracker state and active job count.

3. **Dashboard**: `https://<your-service>.onrender.com/?key=<ADMIN_API_KEY>` (or `/` if no key) shows tracker, storage, review counts, collector and target cards. `GET /api/status` returns the same snapshot as JSON.

4. **Discord**: run `/status` and `/targets`. Slash commands appear immediately when `DISCORD_GUILD_ID` is set; global sync can take up to an hour.

5. **First cycle**: after `TRACKER_STARTUP_DELAY_SECONDS` (12 s) the tracker samples each enabled target, seeds the baseline catalog (`SEED_BASELINE=true`) and alerts only on new families/variants. When `AUTO_COLLECT_ON_START=true`, the startup batch (default 100 tasks) runs after the first tracker cycle and posts progress + ZIP parts in `DISCORD_CHANNEL_ID`, deleting temp files immediately after upload.

---

## 7. Reviewing solvability with `/setup`

1. In Discord run `/setup` (default 6 cards, max 10). The bot samples live challenges with random rotation across all enabled sitekeys, downloads media to `/tmp/hctracker/setup/<id>`, renders a preview contact sheet, and deletes the temp dir immediately.
2. Each ephemeral card shows the question, type, capture source, variant key/descriptor and a preview, with buttons:
   - **Model can solve** → `variants[<key>].solvable = true` → this exact variant is skipped by future collections under `SOLVABLE_POLICY=skip_solvable`.
   - **Model cannot solve** → `solvable = false` → keeps being collected.
   - **Skip** → no change (variant remains unreviewed/collectable).
3. `/setup` itself always bypasses the collection policy while sampling. New structural variants discovered later stay unreviewed and collectable until reviewed; re-run `/setup` (optionally `include_reviewed:true`).
4. Change policy globally via `SOLVABLE_POLICY` (`skip_solvable` default, `only_solvable`, `off`), or bypass for a single job with `force:true` on `/collect` or `/scrap`.

Previews are never written to the database and are not stored outside the Discord ephemeral message.

---

## 8. Targeted scraping with `/scrap`

```
/scrap question:"Click all cells where two lines overlap" tasks:10 sitekey:<autocomplete> [host:discord.com] [reference:<image>] [force:false]
```

- `question` (required) is fuzzy-matched against all known question families and applied to every format (`image_drag_drop`, `image_label_area_select`, video).
- `tasks` (required) = number of challenge bundles to collect (1–300). A challenge bundle contains up to 16 task images (usually 1–3).
- `sitekey` (optional, recommended): limits to one enabled sitekey; autocomplete lists label · key prefix · host. Disabled sitekeys are rejected.
- `host` (optional): bare host override applied to the selected target(s).
- Extra scraper(s): `/scrap` runs `SCRAP_WORKERS` clients in parallel (default 2 = main client + one dedicated extra scraper) sharing the one persistent Playwright HSW worker. Client-side rotation still spreads attempts across the selected targets (or all enabled targets when no sitekey is given).
- `reference` (optional attachment): compressed to ≤ 512 px JPEG (default quality 78) and fingerprinted. Only tasks whose background — or drag entities for `image_drag_drop` — perceptually match are accepted. Progress shows `reference match: checked X, matched Y`; rejected challenges continue until tasks/time/attempt limits. The compressed reference is saved as `reference.jpg` in the job dir only for the duration of the job and deleted after delivery.
- `force:true` ignores `SOLVABLE_POLICY` for this job.

Default `/scrap` budget: `SCRAP_TIME_LIMIT_SECONDS=240`, `SCRAP_MAX_ATTEMPTS=600`, `SCRAP_WORKERS=2`.

---

## 9. Resource notes (Render 512 MB)

- **One** Playwright Chromium instance is shared by the tracker, HSW solves, video frame extraction and all `/scrap` workers (`HswWorker` restarts the browser on failure).
- Each extra scraper is only a lightweight `HCaptchaClient` (requests/stats), not a browser.
- Keep `SCRAP_WORKERS=2` on 512 MB; 3–4 is possible on larger instances. `/collect` runs one worker by default (the CLI accepts `--workers` up to 4).
- Media is streamed and written to `TMP_DIR` (`/tmp/hctracker`), never held in memory as a whole batch; each task is capped by `MAX_MEDIA_FILE_BYTES` (5 MB) and `MAX_MEDIA_BYTES_PER_TASK` (6 MB), and total job bytes by `COLLECT_MAX_TOTAL_MB` (180 MB) / ZIP capacity.
- Startup and every 30 minutes remove stale temp job/notify/setup directories.

---

## 10. Operations

- **Update env vars**: Render → service → **Environment** → edit → **Save Changes** (service restarts; persistent state stays in MongoDB or the attached disk).
- **Rotate Discord token**: reset in Developer Portal, update `DISCORD_BOT_TOKEN` on Render, redeploy/restart.
- **View collected batches**: `/status` shows active/last job, review counts and policy; ZIPs delivered to Discord are the only copies (temp files are deleted after upload).
- **Backups**: MongoDB Atlas snapshots, or copy `data/tracker.sqlite3` if using SQLite with a persistent disk.
- **Logs**: Render → service → **Logs**. Useful lines: `accepted N/M [kind] ... via host`, `reference image ... matching enabled`, `setup sample ...`, `job ... delivered`, `rate limited on ... cooling down`.
- **Rate limits / 429s**: targets enter exponential cooldown (15 s → 180 s) and are skipped by the rotation until ready. Add `PROXY_URLS` and raise delays (`HCAPTCHA_MIN_DELAY`, `HCAPTCHA_MAX_DELAY`) if needed.

---

## 11. Troubleshooting

| Symptom | Fix |
| --- | --- |
| Deploy fails during build | Check Render build logs; Playwright Chromium install needs ~2 GB ephemeral disk (default is fine). |
| `/health` returns 503 or times out | Service still building/starting. Verify the service exposes `PORT=8080` and `WEB_HOST=0.0.0.0` (defaults in `render.yaml` / Dockerfile). |
| Slash commands missing | Set `DISCORD_GUILD_ID` to your server ID for instant sync and restart; otherwise wait up to 1 h for global sync. Ensure the bot was invited with `applications.commands`. |
| “You are not authorized” | Set `DISCORD_OWNER_ID` to your Discord user ID (or clear it and grant Manage Server). |
| New challenges never alert | Keep `SEED_BASELINE=true` (alerts only for new families/variants) and check `/status` for tracker errors, rate limits or HSW errors. |
| `/setup` shows no samples | Lower traffic or all sampled variants already reviewed. Try another sitekey, `include_reviewed:true`, raise `SETUP_MAX_ATTEMPTS` / `SETUP_TIME_LIMIT_SECONDS`, or check `/targets` for cooldowns/autopass. |
| `/scrap` returns 0 tasks | Widen `sitekey`/host, raise `SCRAP_TIME_LIMIT_SECONDS` / `SCRAP_MAX_ATTEMPTS`, or check `skipped_policy` (a model-solvable variant is skipped unless `force:true`). For reference matching, confirm the picture actually appears in the challenge backgrounds. |
| `MongoDB unavailable ... falling back to local SQLite` | Check Atlas URI, DB user password, and Network Access allowlist. Without a disk, SQLite data resets on redeploy. |
| Logs show `Playwright browser launch failed` | Look earlier in the logs for missing libraries; the Dockerfile’s `playwright install --with-deps chromium` must run during build (don’t override the Dockerfile CMD). |
| ZIP upload rejected by Discord (413) | Lower `DISCORD_UPLOAD_LIMIT_MB` (e.g. 7 on non-boosted servers) or lower `MAX_MEDIA_BYTES_PER_TASK`; packing re-checks actual ZIP sizes against the limit. |
