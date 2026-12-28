"""Tiny aiohttp health + status dashboard server (used by Render health checks)."""

from __future__ import annotations

import html
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from aiohttp import web

from .config import Settings

log = logging.getLogger("hctracker.web")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _render_dashboard(snap: dict[str, Any]) -> str:
    bot = snap.get("bot", {})
    tracker = snap.get("tracker", {})
    storage = snap.get("storage", {})
    coll = snap.get("collector", {})
    hc = snap.get("hcaptcha", {})
    hsw = hc.get("hsw", {})
    last = tracker.get("last_cycle") or {}
    jobs = coll.get("active_jobs") or []
    targets = snap.get("targets") or []
    config = snap.get("config", {})
    subs = snap.get("subscriptions") or []

    def card(title: str, rows: list[tuple[str, Any]]) -> str:
        body = "".join(f"<div class='row'><span>{_esc(k)}</span><b>{_esc(v)}</b></div>" for k, v in rows)
        return f"<section class='card'><h2>{_esc(title)}</h2>{body}</section>"

    tracker_rows = [
        ("running", tracker.get("running")),
        ("cycles", tracker.get("cycles", 0)),
        ("last cycle", f"{last.get('attempts', 0)} attempts · {last.get('challenges', 0)} challenges · {last.get('new', 0)} new" if last else "not run yet"),
        ("last cycle finished", datetime.fromtimestamp(tracker["last_cycle_finished"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC") if tracker.get("last_cycle_finished") else "never"),
        ("new families total", tracker.get("total_new", 0)),
        ("last error", tracker.get("last_error") or "none"),
    ]
    storage_rows = [
        ("backend", storage.get("backend", "n/a")),
        ("families total", storage.get("families_total", 0)),
        ("new families", storage.get("families_new", 0)),
        ("baseline", storage.get("families_baseline", 0)),
        ("by kind", json.dumps(storage.get("new_by_kind", {}), separators=(",", ":"))),
        ("variants reviewed/total", f"{storage.get('variants_reviewed', 0)}/{storage.get('variants_total', 0)}"),
        ("review pending", storage.get("review_pending", 0)),
        ("unreviewed / needs review", f"{storage.get('review_unreviewed', 0)} / {storage.get('review_needs_review', 0)}"),
        ("model-solvable (skipped)", storage.get("review_solvable", 0)),
        ("non-solvable (collected)", storage.get("review_unsolvable", 0)),
        ("mixed variants", storage.get("review_mixed", 0)),
        ("catalog version", storage.get("catalog_version", "?")),
        ("subscriptions", len(subs)),
        ("last error", storage.get("error") or "none"),
    ]
    hsw_rows = [
        ("hCaptcha api version", hc.get("version") or "?"),
        ("HSW solves", hsw.get("solves", 0)),
        ("HSW errors", hsw.get("solve_errors", 0)),
        ("browser restarts", hsw.get("restarts", 0)),
        ("last solve seconds", hsw.get("last_solve_seconds", 0)),
        ("video frames", hsw.get("video_frames", 0)),
        ("last error", hsw.get("last_error") or hsw.get("init_error") or "none"),
    ]
    coll_rows = [
        ("active jobs", len(jobs)),
        ("upload limit MB/part", coll.get("upload_limit_mb")),
        ("max zip parts", coll.get("max_zip_parts")),
        ("collect max attempts", coll.get("collect_max_attempts")),
        ("collect time limit s", coll.get("collect_time_limit_seconds")),
        ("solvable policy", config.get("solvable_policy")),
        ("auto batch on start", bot.get("auto_collect_on_start")),
        ("last job", (coll.get("last_progress") or {}).get("job_id", "none")),
        ("last phase", (coll.get("last_progress") or {}).get("phase", "-")),
    ]
    bot_rows = [
        ("ready", bot.get("ready")),
        ("user", bot.get("user") or "-"),
        ("gateway latency ms", bot.get("latency_ms")),
        ("uptime s", snap.get("uptime_seconds")),
        ("version", snap.get("version")),
        ("proxies", config.get("proxies", 0)),
        ("db", config.get("db")),
    ]

    job_rows = ""
    for j in jobs:
        job_rows += (
            f"<div class='row'><span>{_esc(j.get('job_id'))} · {_esc(j.get('origin'))} · {_esc(j.get('status'))}"
            f" · {_esc(j.get('question') or 'mixed batch')}</span>"
            f"<b>{_esc(j.get('accepted'))}/{_esc(j.get('total'))} · {_esc(j.get('attempts'))} attempts</b></div>"
        )

    target_rows = ""
    for t in targets:
        target_rows += (
            "<tr>"
            f"<td>{_esc(t.get('label') or '-')}</td>"
            f"<td><code>{_esc(t.get('sitekey'))}</code></td>"
            f"<td>{_esc(t.get('host'))}</td>"
            f"<td>{'yes' if t.get('enabled') else 'no'}</td>"
            f"<td>{_esc(t.get('attempts', 0))}</td>"
            f"<td>{_esc(t.get('challenges', 0))}</td>"
            f"<td>{_esc(t.get('rate_limited', 0))}</td>"
            f"<td>{_esc(t.get('errors', 0))}</td>"
            f"<td>{_esc(t.get('cooldown_remaining', 0))}s</td>"
            f"<td>{_esc(t.get('last_error') or '')}</td>"
            "</tr>"
        )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="20">
<title>hCaptcha Tracker</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin:0; padding:24px; background:#0b1220; color:#e2e8f0; font:14px/1.5 system-ui,Segoe UI,Roboto,sans-serif; }}
h1 {{ margin:0 0 4px; font-size:22px; }}
.sub {{ color:#94a3b8; margin-bottom:20px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(320px,1fr)); gap:16px; }}
.card {{ background:#111c31; border:1px solid #1e2d4a; border-radius:12px; padding:16px 18px; }}
.card h2 {{ margin:0 0 10px; font-size:15px; color:#7dd3fc; }}
.row {{ display:flex; justify-content:space-between; gap:14px; padding:4px 0; border-bottom:1px dashed #1e2d4a; }}
.row:last-child {{ border-bottom:0; }}
.row span {{ color:#94a3b8; }}
.row b {{ font-weight:600; text-align:right; word-break:break-word; max-width:65%; }}
table {{ width:100%; border-collapse:collapse; margin-top:18px; background:#111c31; border:1px solid #1e2d4a; border-radius:12px; overflow:hidden; font-size:13px; }}
th,td {{ padding:8px 10px; border-bottom:1px solid #1e2d4a; text-align:left; vertical-align:top; }}
th {{ color:#7dd3fc; font-weight:600; background:#0f1a2e; }}
code {{ color:#fcd34d; font-size:12px; }}
.footer {{ color:#64748b; margin-top:16px; font-size:12px; }}
</style></head>
<body>
<h1>hCaptcha Tracker</h1>
<div class="sub">Auto-refresh every 20s · {_esc(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"))}</div>
<div class="grid">
{card("Bot", bot_rows)}
{card("Tracker", tracker_rows)}
{card("Storage", storage_rows)}
{card("Collector", coll_rows)}
{card("HSW worker", hsw_rows)}
<section class="card"><h2>Active collection jobs</h2>{job_rows or "<div class='row'><span>none</span><b>-</b></div>"}</section>
</div>
<table>
<thead><tr><th>Label</th><th>Sitekey</th><th>Host</th><th>Enabled</th><th>Attempts</th><th>Challenges</th><th>429s</th><th>Errors</th><th>Cooldown</th><th>Last error</th></tr></thead>
<tbody>{target_rows or "<tr><td colspan='10'>no targets</td></tr>"}</tbody>
</table>
<div class="footer">Only image_drag_drop and image_label_area_select (incl. video) are tracked. Temp media and ZIPs are deleted right after Discord delivery.</div>
</body></html>"""


async def start_web_server(
    settings: Settings,
    status_provider: Callable[..., Awaitable[dict[str, Any]]],
) -> web.AppRunner:
    app = web.Application()

    def authorized(request: web.Request) -> bool:
        key = settings.admin_api_key.strip()
        if not key:
            return True
        supplied = request.query.get("key") or request.headers.get("X-API-Key") or ""
        return secrets.compare_digest(str(supplied), key)

    async def health(request: web.Request) -> web.Response:
        snap = await status_provider(quick=True)
        coll = snap.get("collector") or {}
        return web.json_response(
            {
                "status": "ok",
                "service": "hcaptcha-tracker",
                "version": settings.app_version,
                "uptime_seconds": snap.get("uptime_seconds"),
                "bot_ready": bool((snap.get("bot") or {}).get("ready")),
                "tracker_running": bool((snap.get("tracker") or {}).get("running")),
                "active_jobs": len(coll.get("active_jobs") or []),
            }
        )

    async def api_status(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            snap = await status_provider(quick=False)
            return web.Response(
                text=json.dumps(snap, default=str),
                content_type="application/json",
            )
        except Exception as exc:
            log.exception("status provider failed")
            return web.json_response({"error": str(exc)}, status=500)

    async def index(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.Response(status=401, text="Unauthorized: append ?key=ADMIN_API_KEY")
        try:
            snap = await status_provider(quick=False)
            return web.Response(text=_render_dashboard(snap), content_type="text/html")
        except Exception as exc:
            log.exception("dashboard render failed")
            return web.Response(status=500, text=f"dashboard error: {exc}")

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/status", api_status)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.web_host, settings.port)
    await site.start()
    log.info("web status server listening on http://%s:%s (health: /health, dashboard: /)", settings.web_host, settings.port)
    return runner
