"""aiohttp health check + operations dashboard (used by Render health checks)."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from aiohttp import web

from .config import Settings
from .terminal import TERMINAL_FILTERS, normalize_filter, terminal_feed

log = logging.getLogger("hctracker.web")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _num(value: Any, default: int | float = 0) -> int | float:
    try:
        if isinstance(value, bool):
            return int(value)
        if value is None:
            return default
        num = float(value)
        return int(num) if num.is_integer() else num
    except (TypeError, ValueError):
        return default


def _fmt_num(value: Any) -> str:
    n = _num(value)
    if isinstance(n, int):
        return f"{n:,}"
    return f"{n:,.1f}"


def _fmt_duration(seconds: Any) -> str:
    try:
        sec = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        sec = 0
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _fmt_utc(epoch: Any, fmt: str = "%Y-%m-%d %H:%M:%S UTC") -> str:
    try:
        ts = float(epoch)
        if ts <= 0:
            return "never"
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(fmt)
    except (TypeError, ValueError, OSError, OverflowError):
        return "never"


def _ago(epoch: Any) -> str:
    try:
        ts = float(epoch or 0)
    except (TypeError, ValueError):
        ts = 0.0
    if ts <= 0:
        return "never"
    delta = max(0, int(time.time() - ts))
    if delta < 5:
        return "just now"
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h {((delta % 3600) // 60)}m ago"
    return f"{delta // 86400}d ago"


def _pct(part: Any, total: Any) -> float:
    try:
        p, t = float(part or 0), float(total or 0)
        return (100.0 * p / t) if t > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _bool_label(value: Any) -> str:
    return "Yes" if bool(value) else "No"


def _proxy_text(config: dict[str, Any], stats: dict[str, Any]) -> str:
    total_raw = stats.get("total")
    if total_raw in (None, ""):
        total_raw = config.get("proxies", 0)
    total = _fmt_num(total_raw)
    cooling = int(_num(stats.get("cooling_down", 0), 0))
    if cooling > 0:
        return f"{total} · {_fmt_num(cooling)} cooling down"
    return total


def _pill(text: str, tone: str = "neutral", dot: bool = False) -> str:
    dot_html = '<span class="dot"></span>' if dot else ""
    return f'<span class="pill pill-{tone}">{dot_html}{_esc(text)}</span>'


def _icon(name: str, size: int = 18) -> str:
    paths = _ICONS.get(name, _ICONS["circle"])
    return (
        f'<svg class="ico" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
        f'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
        f'aria-hidden="true">{paths}</svg>'
    )


_ICONS: dict[str, str] = {
    "circle": '<circle cx="12" cy="12" r="9"/>',
    "cpu": (
        '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/>'
        '<path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/>'
    ),
    "layers": (
        '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 12 12 17 22 12"/>'
        '<polyline points="2 17 12 22 22 17"/>'
    ),
    "activity": '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
    "zap": '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    "inbox": (
        '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/>'
        '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>'
    ),
    "database": (
        '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/>'
        '<path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/>'
    ),
    "server": (
        '<rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/>'
        '<path d="M6 6h.01M6 18h.01"/>'
    ),
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/>',
    "radar": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><path d="M12 12 19 5"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 14"/>',
    "alert": '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
}

_FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='8' fill='%230ea5e9'/%3E"
    "%3Cpath d='M16 6l8 4v6c0 5-4 8.5-8 10-4-1.5-8-5-8-10v-6l8-4z' fill='none' stroke='white' stroke-width='2'/%3E"
    "%3Cpolyline points='12.5 16 15 18.5 19.5 13.5' fill='none' stroke='white' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'/%3E"
    "%3C/svg%3E"
)

_CSS = r"""
:root {
  color-scheme: dark;
  --bg: #060a13;
  --panel: #0d1526;
  --panel-2: #0a1120;
  --glass: rgba(15, 23, 42, 0.72);
  --border: rgba(148, 163, 184, 0.14);
  --border-strong: rgba(148, 163, 184, 0.24);
  --text: #e6edf7;
  --muted: #93a4bc;
  --faint: #64748b;
  --accent: #38bdf8;
  --indigo: #818cf8;
  --violet: #a78bfa;
  --good: #34d399;
  --warn: #fbbf24;
  --bad: #f87171;
  --teal: #2dd4bf;
  --radius: 16px;
  --shadow: 0 18px 40px rgba(0, 0, 0, 0.35);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  min-height: 100vh;
  color: var(--text);
  font: 14px/1.55 "Inter", ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  background:
    radial-gradient(1100px 520px at 8% -8%, rgba(56, 189, 248, 0.12), transparent 60%),
    radial-gradient(900px 480px at 95% -12%, rgba(129, 140, 248, 0.12), transparent 55%),
    var(--bg);
  -webkit-font-smoothing: antialiased;
}
a { color: inherit; }
.shell { max-width: 1440px; margin: 0 auto; padding: 26px 28px 44px; }

/* top bar */
.topbar { display: flex; align-items: center; justify-content: space-between; gap: 18px; flex-wrap: wrap; margin-bottom: 22px; }
.brand { display: flex; align-items: center; gap: 14px; min-width: 0; }
.logo {
  width: 46px; height: 46px; border-radius: 13px; flex: 0 0 auto;
  display: grid; place-items: center; color: #fff;
  background: linear-gradient(140deg, #0ea5e9 0%, #6366f1 100%);
  box-shadow: 0 10px 24px rgba(56, 120, 248, 0.35), inset 0 1px 0 rgba(255, 255, 255, 0.25);
}
.brand h1 { margin: 0; font-size: 21px; font-weight: 700; letter-spacing: -0.02em; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.brand .sub { margin: 2px 0 0; color: var(--muted); font-size: 13px; }
.ver { font-size: 11px; font-weight: 600; color: #bae6fd; background: rgba(56, 189, 248, 0.12); border: 1px solid rgba(56, 189, 248, 0.28); padding: 2px 8px; border-radius: 999px; letter-spacing: 0.02em; }
.topbar-right { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.clock { color: var(--muted); font-size: 12.5px; text-align: right; line-height: 1.45; }
.clock b { color: var(--text); font-weight: 600; font-variant-numeric: tabular-nums; }
.btn {
  display: inline-flex; align-items: center; gap: 7px; padding: 8px 12px; border-radius: 10px;
  border: 1px solid var(--border-strong); background: rgba(15, 23, 42, 0.6); color: var(--text);
  font-size: 12.5px; font-weight: 600; text-decoration: none; transition: background .15s ease, border-color .15s ease;
}
.btn:hover { background: rgba(30, 41, 59, 0.8); border-color: rgba(125, 211, 252, 0.45); }

/* status pills */
.pill { display: inline-flex; align-items: center; gap: 7px; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid transparent; white-space: nowrap; }
.pill .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; box-shadow: 0 0 0 3px color-mix(in srgb, currentColor 22%, transparent); }
.pill-good { color: #6ee7b7; background: rgba(16, 185, 129, 0.12); border-color: rgba(16, 185, 129, 0.3); }
.pill-warn { color: #fcd34d; background: rgba(245, 158, 11, 0.12); border-color: rgba(245, 158, 11, 0.32); }
.pill-bad { color: #fca5a5; background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.32); }
.pill-info { color: #7dd3fc; background: rgba(14, 165, 233, 0.12); border-color: rgba(14, 165, 233, 0.3); }
.pill-violet { color: #c4b5fd; background: rgba(139, 92, 246, 0.14); border-color: rgba(139, 92, 246, 0.32); }
.pill-neutral { color: #cbd5e1; background: rgba(148, 163, 184, 0.1); border-color: rgba(148, 163, 184, 0.22); }
.pill-lg { padding: 7px 14px; font-size: 13px; }

/* refresh bar */
.refresh-track { height: 2px; width: 100%; background: rgba(148, 163, 184, 0.1); border-radius: 999px; overflow: hidden; margin: -6px 0 22px; }
.refresh-track span { display: block; height: 100%; width: 100%; transform-origin: left center; background: linear-gradient(90deg, var(--accent), var(--indigo)); animation: refreshbar 20s linear infinite; opacity: .7; }
@keyframes refreshbar { from { transform: scaleX(0); } to { transform: scaleX(1); } }

/* KPI strip */
.kpis { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }
.kpi {
  position: relative; display: flex; flex-direction: column; gap: 8px; padding: 16px 16px 14px;
  border-radius: var(--radius); border: 1px solid var(--border); background: linear-gradient(180deg, rgba(17, 27, 48, 0.9), rgba(11, 18, 33, 0.9));
  box-shadow: var(--shadow); text-decoration: none; overflow: hidden; transition: border-color .15s ease, transform .15s ease;
}
.kpi::after { content: ""; position: absolute; inset: 0 0 auto 0; height: 2px; background: var(--kpi-accent, var(--accent)); opacity: .8; }
.kpi:hover { border-color: var(--border-strong); transform: translateY(-1px); }
.kpi-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.kpi-label { color: var(--muted); font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; }
.kpi-ico { width: 30px; height: 30px; border-radius: 9px; display: grid; place-items: center; color: var(--kpi-accent, var(--accent)); background: color-mix(in srgb, var(--kpi-accent, var(--accent)) 13%, transparent); border: 1px solid color-mix(in srgb, var(--kpi-accent, var(--accent)) 25%, transparent); }
.kpi-value { font-size: 26px; font-weight: 700; letter-spacing: -0.02em; line-height: 1.1; font-variant-numeric: tabular-nums; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.kpi-sub { color: var(--muted); font-size: 12px; line-height: 1.4; }
.accent-sky { --kpi-accent: #38bdf8; }
.accent-indigo { --kpi-accent: #818cf8; }
.accent-violet { --kpi-accent: #a78bfa; }
.accent-good { --kpi-accent: #34d399; }
.accent-teal { --kpi-accent: #2dd4bf; }
.accent-warn { --kpi-accent: #fbbf24; }
.accent-bad { --kpi-accent: #f87171; }

/* panels */
.grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; align-items: start; }
.panel {
  background: linear-gradient(180deg, rgba(16, 25, 45, 0.92), rgba(10, 17, 32, 0.92));
  border: 1px solid var(--border); border-radius: var(--radius); padding: 18px 18px 16px; box-shadow: var(--shadow);
  min-width: 0;
}
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
.panel-title { display: flex; align-items: center; gap: 9px; margin: 0; font-size: 14.5px; font-weight: 700; letter-spacing: -0.01em; }
.panel-title .ico { color: var(--accent); flex: 0 0 auto; }
.panel-title.t-indigo .ico { color: var(--indigo); }
.panel-title.t-violet .ico { color: var(--violet); }
.panel-title.t-good .ico { color: var(--good); }
.panel-title.t-teal .ico { color: var(--teal); }
.panel-title.t-warn .ico { color: var(--warn); }
.panel-note { color: var(--faint); font-size: 11.5px; margin: -4px 0 10px; }
.kv { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; padding: 7px 0; border-bottom: 1px solid rgba(148, 163, 184, 0.08); }
.kv:last-child { border-bottom: 0; }
.kv .k { color: var(--muted); font-size: 12.5px; flex: 0 0 auto; }
.kv .v { font-weight: 600; font-size: 12.5px; text-align: right; word-break: break-word; font-variant-numeric: tabular-nums; min-width: 0; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; font-size: 11.5px; }
.v-good { color: #6ee7b7; }
.v-warn { color: #fcd34d; }
.v-bad { color: #fca5a5; }
.v-muted { color: var(--muted); font-weight: 500; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 4px 0 10px; }
.chip { display: inline-flex; align-items: baseline; gap: 5px; padding: 4px 9px; border-radius: 8px; background: rgba(148, 163, 184, 0.08); border: 1px solid rgba(148, 163, 184, 0.14); font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; }
.chip b { color: var(--text); font-weight: 700; }
.chip-good b { color: #6ee7b7; }
.chip-warn b { color: #fcd34d; }
.chip-bad b { color: #fca5a5; }
.alert { margin-top: 10px; padding: 10px 12px; border-radius: 10px; border: 1px solid rgba(248, 113, 113, 0.28); background: rgba(127, 29, 29, 0.16); }
.alert-warn { border-color: rgba(251, 191, 36, 0.28); background: rgba(120, 53, 15, 0.16); }
.alert-label { display: flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.07em; color: #fca5a5; margin-bottom: 4px; }
.alert-warn .alert-label { color: #fcd34d; }
.alert code { display: block; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; line-height: 1.5; color: #fecaca; white-space: pre-wrap; overflow-wrap: anywhere; }
.alert-warn code { color: #fde68a; }
.empty-ok { display: flex; align-items: center; gap: 8px; color: var(--muted); font-size: 12.5px; padding: 6px 0 2px; }
.empty-ok .ico { color: var(--good); }

/* progress */
.bar { height: 8px; border-radius: 999px; background: rgba(148, 163, 184, 0.12); overflow: hidden; margin: 8px 0 4px; }
.bar > span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, #38bdf8, #818cf8); transition: width .3s ease; }
.bar.bar-good > span { background: linear-gradient(90deg, #10b981, #34d399); }
.bar-cap { display: flex; justify-content: space-between; gap: 8px; color: var(--muted); font-size: 11.5px; font-variant-numeric: tabular-nums; }

/* review breakdown mini-grid */
.mini-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 10px 0 4px; }
.mini { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 10px; border-radius: 10px; background: rgba(148, 163, 184, 0.06); border: 1px solid rgba(148, 163, 184, 0.1); font-size: 11.5px; color: var(--muted); }
.mini b { color: var(--text); font-size: 14px; font-weight: 700; font-variant-numeric: tabular-nums; }
.mini-good b { color: #6ee7b7; } .mini-bad b { color: #fca5a5; } .mini-warn b { color: #fcd34d; } .mini-indigo b { color: #c7d2fe; } .mini-violet b { color: #ddd6fe; }

/* active jobs */
.section { margin-top: 18px; }
.jobs { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
.job { padding: 12px 14px; border-radius: 12px; background: rgba(148, 163, 184, 0.06); border: 1px solid rgba(148, 163, 184, 0.12); }
.job-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 6px; }
.job-q { font-weight: 600; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.job-meta { color: var(--muted); font-size: 11.5px; display: flex; flex-wrap: wrap; gap: 10px; margin-top: 6px; }

/* targets table */
.table-wrap { overflow-x: auto; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.12); }
table { width: 100%; border-collapse: collapse; font-size: 12px; min-width: 780px; }
thead th { text-align: left; padding: 9px 10px; color: var(--muted); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; background: rgba(15, 23, 42, 0.85); border-bottom: 1px solid rgba(148, 163, 184, 0.14); white-space: nowrap; }
thead th:first-child, tbody td:first-child { min-width: 170px; }
tbody td { padding: 9px 10px; border-bottom: 1px solid rgba(148, 163, 184, 0.07); vertical-align: middle; }
tbody tr:last-child td { border-bottom: 0; }
tbody tr:hover { background: rgba(56, 189, 248, 0.04); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
.t-name { font-weight: 600; white-space: nowrap; }
.t-note { color: var(--faint); font-size: 11px; margin-top: 2px; max-width: 240px; line-height: 1.35; }
.t-err { max-width: 210px; color: #fca5a5; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.t-err-none { color: var(--faint); }
.sitekey { color: #fde68a; background: rgba(251, 191, 36, 0.08); border: 1px solid rgba(251, 191, 36, 0.16); padding: 2px 6px; border-radius: 6px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; white-space: nowrap; }

/* live terminal */
.term-box { margin: 0; padding: 12px 14px; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.14); background: rgba(6, 10, 20, 0.88); color: #cbd5e1; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; font-size: 11.5px; line-height: 1.55; max-height: 310px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }

/* footer */
.footer { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-top: 22px; padding-top: 16px; border-top: 1px solid rgba(148, 163, 184, 0.1); color: var(--faint); font-size: 12px; }
.footer .dot-sep { margin: 0 6px; opacity: .5; }

/* responsive */
@media (max-width: 1180px) {
  .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .shell { padding: 18px 14px 30px; }
  .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .grid { grid-template-columns: 1fr; }
  .brand h1 { font-size: 18px; }
  .clock { text-align: left; }
}
@media (prefers-reduced-motion: reduce) {
  .refresh-track span { animation: none; }
  .kpi { transition: none; }
}
"""

_JS = r"""
(function () {
  var el = document.getElementById('refresh-in');
  if (!el) return;
  var left = 20;
  el.textContent = left + 's';
  setInterval(function () {
    left -= 1;
    if (left <= 0) { left = 20; }
    el.textContent = left + 's';
  }, 1000);
})();
"""


def _kv_rows(rows: list[tuple[str, str]]) -> str:
    out = []
    for label, value_html in rows:
        out.append(f'<div class="kv"><span class="k">{_esc(label)}</span><span class="v">{value_html}</span></div>')
    return "".join(out)


def _kpi(label: str, value: str, sub: str, icon: str, accent: str, href: str = "") -> str:
    tag_open = f'<a class="kpi {accent}" href="{_esc(href)}">' if href else f'<div class="kpi {accent}">'
    tag_close = "</a>" if href else "</div>"
    return (
        f'{tag_open}'
        f'<div class="kpi-top"><span class="kpi-label">{_esc(label)}</span><span class="kpi-ico">{_icon(icon, 16)}</span></div>'
        f'<div class="kpi-value">{value}</div>'
        f'<div class="kpi-sub">{sub}</div>'
        f'{tag_close}'
    )


def _error_alert(text: Any, label: str = "Last error") -> str:
    if not text:
        return ""
    return (
        f'<div class="alert"><div class="alert-label">{_icon("alert", 13)}{_esc(label)}</div>'
        f'<code>{_esc(text)}</code></div>'
    )


def _render_dashboard(snap: dict[str, Any]) -> str:
    bot = snap.get("bot") or {}
    tracker = snap.get("tracker") or {}
    storage = snap.get("storage") or {}
    coll = snap.get("collector") or {}
    hc = snap.get("hcaptcha") or {}
    hsw = hc.get("hsw") or {}
    config = snap.get("config") or {}
    last_cycle = tracker.get("last_cycle") or {}
    jobs = coll.get("active_jobs") or []
    targets = snap.get("targets") or []
    subs = snap.get("subscriptions") or []
    last_progress = coll.get("last_progress") or {}

    bot_ready = bool(bot.get("ready"))
    bot_conn = str(bot.get("connection_status") or ("ready" if bot_ready else "starting"))
    bot_err = bot.get("last_error")
    tracker_enabled = bool(tracker.get("enabled", True))
    tracker_running = bool(tracker.get("running"))
    tracker_paused = bool(tracker.get("paused"))
    tracker_cycles = int(tracker.get("cycles") or 0)
    hsw_init_error = hsw.get("init_error")
    hsw_last_error = hsw.get("last_error")
    hsw_solves_n = int(hsw.get("solves") or 0)
    hsw_errors_n = int(hsw.get("solve_errors") or 0)
    hsw_degraded = bool(hsw_init_error) or (hsw_errors_n >= 5 and hsw_errors_n > hsw_solves_n)

    if not bot_ready:
        if bot_conn == "rate_limited":
            overall_label, overall_tone = "Discord rate-limited", "warn"
        elif bot_err:
            overall_label, overall_tone = "Reconnecting Discord", "warn"
        else:
            overall_label, overall_tone = "Starting up", "warn"
    elif (tracker_enabled and not tracker_running) or hsw_degraded:
        overall_label, overall_tone = "Degraded", "warn"
    else:
        overall_label, overall_tone = "All systems operational", "good"

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    uptime = _fmt_duration(snap.get("uptime_seconds"))

    # ── KPI strip ────────────────────────────────────────────────────────
    bot_latency = bot.get("latency_ms")
    bot_sub = f"{_esc(bot.get('user') or 'not logged in')}"
    if bot_latency is not None:
        bot_sub += f" · {_esc(bot_latency)} ms gateway"
    bot_sub += f" · up {_esc(uptime)}"

    families_new = int(storage.get("families_new") or 0)
    families_total = int(storage.get("families_total") or 0)
    families_baseline = int(storage.get("families_baseline") or 0)

    if tracker_cycles:
        tracker_sub = f"last cycle {_esc(_ago(tracker.get('last_cycle_finished')))}"
        if last_cycle:
            tracker_sub += f" · {_esc(last_cycle.get('challenges', 0))} challenge(s)"
    else:
        tracker_sub = "waiting for first cycle"

    solves = hsw_solves_n
    solve_errors = hsw_errors_n
    attempts_hsw = solves + solve_errors
    hsw_rate = _pct(solves, attempts_hsw)
    hsw_rate_txt = "—" if attempts_hsw == 0 else (f"{hsw_rate:.0f}%" if hsw_rate >= 99.95 or hsw_rate == 0 else f"{hsw_rate:.1f}%")
    hsw_sub = f"{hsw_rate_txt} success · {_fmt_num(solve_errors)} errors · {_fmt_num(hsw.get('restarts', 0))} restarts"

    jobs_sub = "collection channel idle" if not jobs else (
        f"{len(jobs)} collection{'s' if len(jobs) != 1 else ''} in progress"
    )
    if last_progress and not jobs:
        jobs_sub = f"last job {_esc(last_progress.get('job_id', '?'))} · {_esc(last_progress.get('phase', '?'))}"

    backend = str(storage.get("backend") or config.get("db") or "n/a")
    backend_name = {"mongodb": "MongoDB", "sqlite": "SQLite"}.get(backend.lower(), backend)
    backend_tone = "good" if backend.lower() in ("mongodb", "sqlite") else "warn"

    kpis = "".join(
        [
            _kpi(
                "Bot",
                f'<span class="v-{"good" if bot_ready else "warn"}">{"Online" if bot_ready else "Offline"}</span>',
                bot_sub,
                "cpu",
                "accent-sky" if bot_ready else "accent-warn",
            ),
            _kpi("New families", _fmt_num(families_new), f"{_fmt_num(families_total)} total · {_fmt_num(families_baseline)} baseline", "layers", "accent-indigo"),
            _kpi("Tracker cycles", _fmt_num(tracker_cycles), tracker_sub, "activity", "accent-sky" if tracker_running else "accent-warn"),
            _kpi("HSW solves", _fmt_num(solves), hsw_sub, "zap", "accent-violet" if not hsw_last_error else "accent-warn"),
            _kpi("Active jobs", _fmt_num(len(jobs)), jobs_sub, "inbox", "accent-good" if not jobs else "accent-warn"),
            _kpi("Storage", _esc(backend_name), f"catalog v{_esc(storage.get('catalog_version', '?'))} · {len(subs)} subscription(s)", "database", "accent-teal" if backend_tone == "good" else "accent-warn"),
        ]
    )

    # ── Bot panel ────────────────────────────────────────────────────────
    if bot_ready:
        bot_pill = _pill("Ready", "good", dot=True)
    elif bot_conn == "rate_limited":
        bot_pill = _pill("Rate-limited (429)", "warn", dot=True)
    elif bot_err:
        bot_pill = _pill("Retrying", "warn", dot=True)
    else:
        bot_pill = _pill("Starting", "warn", dot=True)

    next_retry = bot.get("next_retry_at")
    retry_txt = "—"
    if next_retry and not bot_ready:
        rem = max(0, int(float(next_retry) - time.time()))
        retry_txt = f"in {rem}s"

    bot_rows = _kv_rows(
        [
            ("Status", bot_pill),
            ("Account", f'<span class="mono">{_esc(bot.get("user") or "—")}</span>'),
            ("Transport", f'<span class="mono">{_esc(bot.get("proxy_mode") or "direct")}</span>'),
            ("Gateway latency", f'{_esc(bot.get("latency_ms"))} ms' if bot.get("latency_ms") is not None else (f'<span class="v-muted">retry {_esc(retry_txt)}</span>' if next_retry and not bot_ready else '<span class="v-muted">—</span>')),
            ("Uptime", _esc(uptime)),
            ("Bot ready since", _esc(_fmt_utc(bot.get("ready_at"), "%Y-%m-%d %H:%M UTC"))),
            ("Version", _esc(snap.get("version") or "—")),
            ("Storage backend", f'{_pill(backend_name, "good" if backend_tone == "good" else "warn", dot=True)}'),
            ("Proxies configured", _proxy_text(config, (snap.get("hcaptcha") or {}).get("proxy_stats") or {})),
            ("Startup temp cleanup", f'{_fmt_num(bot.get("startup_temp_cleanup_removed", 0))} stale dir(s) removed'),
        ]
    )
    bot_panel = (
        f'<section class="panel" id="bot"><div class="panel-head">'
        f'<h2 class="panel-title">{_icon("cpu")}Bot</h2>{_pill("Discord gateway", "info")}</div>'
        f'{bot_rows}{_error_alert(bot_err if not bot_ready else None)}</section>'
    )

    # ── Tracker panel ────────────────────────────────────────────────────
    cycle_chips = ""
    if last_cycle:
        attempts = int(last_cycle.get("attempts") or 0)
        challenges = int(last_cycle.get("challenges") or 0)
        new_n = int(last_cycle.get("new") or 0)
        new_var = int(last_cycle.get("new_variants") or 0)
        alerts = int(last_cycle.get("alerts_sent") or 0)
        rate_limited = int(last_cycle.get("rate_limited") or 0)
        errs = int(last_cycle.get("errors") or 0)
        cycle_chips = (
            '<div class="chips">'
            f'<span class="chip">attempts <b>{_fmt_num(attempts)}</b></span>'
            f'<span class="chip">challenges <b>{_fmt_num(challenges)}</b></span>'
            f'<span class="chip{" chip-good" if new_n else ""}">new <b>{_fmt_num(new_n)}</b></span>'
            f'<span class="chip{" chip-good" if new_var else ""}">new variants <b>{_fmt_num(new_var)}</b></span>'
            f'<span class="chip">alerts <b>{_fmt_num(alerts)}</b></span>'
            f'<span class="chip{" chip-warn" if rate_limited else ""}">rate-limited <b>{_fmt_num(rate_limited)}</b></span>'
            f'<span class="chip{" chip-bad" if errs else ""}">errors <b>{_fmt_num(errs)}</b></span>'
            '</div>'
        )
    else:
        cycle_chips = '<div class="empty-ok">No tracker cycle has finished yet.</div>'
    tracker_rows = _kv_rows(
        [
            ("Status", _pill("Paused (review)" if tracker_paused else ("Running" if tracker_running else ("Stopped" if tracker_enabled else "Disabled")), "info" if tracker_paused else ("good" if tracker_running else "warn"), dot=True)),
            ("Cycles completed", _fmt_num(tracker_cycles)),
            ("Last cycle finished", f'<span title="{_esc(_fmt_utc(tracker.get("last_cycle_finished")))}">{_esc(_ago(tracker.get("last_cycle_finished")))}</span>'),
            ("Last cycle duration", f'{_esc(last_cycle.get("duration_seconds", "—"))} s' if last_cycle.get("duration_seconds") is not None else '<span class="v-muted">—</span>'),
            ("New families this process", _fmt_num(tracker.get("total_new", 0))),
            ("Observations this process", _fmt_num(tracker.get("total_observations", 0))),
            ("Interval", f'{_fmt_num(config.get("tracker_interval_seconds", 240))} s · {_fmt_num(config.get("tracker_samples_per_target", 3))} samples/target'),
        ]
    )
    tracker_panel = (
        f'<section class="panel" id="tracker"><div class="panel-head">'
        f'<h2 class="panel-title">{_icon("activity")}Tracker</h2>'
        f'{_pill("Polling enabled targets", "info")}</div>'
        f'{cycle_chips}{tracker_rows}'
        f'{_error_alert(tracker.get("last_error"))}</section>'
    )

    # ── Storage / review panel ───────────────────────────────────────────
    variants_total = int(storage.get("variants_total") or 0)
    variants_reviewed = int(storage.get("variants_reviewed") or 0)
    reviewed_pct = _pct(variants_reviewed, variants_total)
    review_bar = (
        '<div class="bar bar-good" style="margin-top:12px"><span style="width:'
        f'{reviewed_pct:.1f}%"></span></div>'
        '<div class="bar-cap">'
        f'<span>Variant review progress</span><span>{_fmt_num(variants_reviewed)} / {_fmt_num(variants_total)} reviewed</span>'
        '</div>'
    )
    kind_counts = storage.get("new_by_kind") or {}
    kind_chips = ""
    if isinstance(kind_counts, dict) and kind_counts:
        kind_chips = '<div class="chips" style="margin-top:10px">' + "".join(
            f'<span class="chip">{_esc(str(k).replace("_", " "))} <b>{_fmt_num(v)}</b></span>'
            for k, v in sorted(kind_counts.items(), key=lambda kv: (-_num(kv[1]), str(kv[0])))
        ) + "</div>"
    elif families_new == 0:
        kind_chips = '<div class="empty-ok">No new non-baseline families yet.</div>'

    review_grid = (
        '<div class="mini-grid">'
        f'<div class="mini mini-good"><span>Model-solvable (skipped)</span><b>{_fmt_num(storage.get("review_solvable", 0))}</b></div>'
        f'<div class="mini mini-bad"><span>Non-solvable (collected)</span><b>{_fmt_num(storage.get("review_unsolvable", 0))}</b></div>'
        f'<div class="mini mini-violet"><span>Mixed variants</span><b>{_fmt_num(storage.get("review_mixed", 0))}</b></div>'
        f'<div class="mini mini-warn"><span>Pending review</span><b>{_fmt_num(storage.get("review_pending", 0))}</b></div>'
        f'<div class="mini"><span>Unreviewed families</span><b>{_fmt_num(storage.get("review_unreviewed", 0))}</b></div>'
        f'<div class="mini"><span>Needs review</span><b>{_fmt_num(storage.get("review_needs_review", 0))}</b></div>'
        '</div>'
    )
    storage_rows = _kv_rows(
        [
            ("Families", f'{_fmt_num(families_total)} total · <b class="v-good">{_fmt_num(families_new)} new</b> · {_fmt_num(families_baseline)} baseline'),
            ("Catalog version", _esc(storage.get("catalog_version", "?"))),
            ("Observations stored", _fmt_num(storage.get("observations", 0))),
            ("Delivered batches", _fmt_num(storage.get("batches", 0))),
            ("Subscriptions", _fmt_num(len(subs) or storage.get("subscriptions", 0))),
        ]
    )
    storage_panel = (
        f'<section class="panel" id="storage"><div class="panel-head">'
        f'<h2 class="panel-title t-teal">{_icon("database")}Storage &amp; review</h2>'
        f'{_pill(backend_name, "good" if backend_tone == "good" else "warn", dot=True)}</div>'
        f'{storage_rows}{review_bar}{review_grid}{kind_chips}'
        f'{_error_alert(storage.get("error"))}</section>'
    )

    # ── Collector panel ──────────────────────────────────────────────────
    policy = str(config.get("solvable_policy") or "—")
    policy_tone = "warn" if policy == "skip_solvable" else "neutral"
    last_progress_html = '<span class="v-muted">no job yet</span>'
    if last_progress:
        lp_total = int(last_progress.get("total") or 0)
        lp_acc = int(last_progress.get("accepted") or 0)
        lp_pct = _pct(lp_acc, lp_total)
        last_progress_html = (
            f'<b class="mono">{_esc(last_progress.get("job_id", "?"))}</b> · '
            f'{_pill(str(last_progress.get("phase", "?")), "info" if last_progress.get("phase") == "ready" else "neutral")}'
            f'<div class="bar" style="margin:8px 0 2px"><span style="width:{lp_pct:.1f}%"></span></div>'
            f'<div class="bar-cap"><span>{_esc(str(last_progress.get("question") or "no question")[:60])}</span>'
            f'<span>{lp_acc}/{lp_total} tasks</span></div>'
        )
    coll_rows = _kv_rows(
        [
            ("Active jobs", f'{_fmt_num(len(jobs))} · {_pill("idle" if not jobs else "collecting", "good" if not jobs else "warn", dot=True)}'),
            ("Solvable policy", _pill(policy, policy_tone)),
            ("Quota per question", "60 tasks normal · 10 tasks video"),
            ("Auto queue on start", _pill(_bool_label(bot.get("auto_collect_on_start")), "good" if bot.get("auto_collect_on_start") else "neutral", dot=True)),
            ("Upload limit / part", f'{_esc(coll.get("upload_limit_mb", "?"))} MB · max {_fmt_num(coll.get("max_zip_parts", 0))} parts'),
            ("Collection limits", f'{_fmt_num(coll.get("collect_max_attempts", 0))} attempts · {_fmt_num(coll.get("collect_time_limit_seconds", 0))} s'),
        ]
    )
    collector_panel = (
        f'<section class="panel" id="collector"><div class="panel-head">'
        f'<h2 class="panel-title t-good">{_icon("inbox")}Collector</h2>'
        f'{_pill("per-question ZIPs", "violet")}</div>'
        f'{coll_rows}<div class="kv" style="display:block"><div class="k" style="margin-bottom:6px">Last job</div>'
        f'<div class="v" style="text-align:left">{last_progress_html}</div></div>'
        '</section>'
    )

    # ── HSW worker panel ─────────────────────────────────────────────────
    launch_mode = str(hsw.get("launch_mode") or "—")
    rss_mb = hsw.get("rss_mb")
    mem_lim = hsw.get("memory_limit_mb")
    mem_txt = (
        f"{_esc(rss_mb)} MB" + (f" / {_esc(mem_lim)} MB limit" if mem_lim else "")
        if rss_mb is not None
        else (f"limit {_esc(mem_lim)} MB" if mem_lim else "—")
    )
    hsw_rows = _kv_rows(
        [
            ("hCaptcha API version", f'<span class="mono" title="{_esc(hc.get("version") or "")}">{_esc(str(hc.get("version") or "?")[:26])}{"…" if len(str(hc.get("version") or "")) > 26 else ""}</span>'),
            ("Browser mode", _pill(launch_mode, "info") if launch_mode != "—" else '<span class="v-muted">—</span>'),
            ("Solves", f'<b class="v-good">{_fmt_num(solves)}</b> · {_fmt_num(solve_errors)} error(s) · {hsw_rate_txt} success'),
            ("Browser restarts", f'{_fmt_num(hsw.get("restarts", 0))} · {_fmt_num(hsw.get("recycles", 0))} planned recycle(s)'),
            ("Last solve", f'{_esc(hsw.get("last_solve_seconds", 0))} s'),
            ("Video frames extracted", _fmt_num(hsw.get("video_frames", 0))),
            ("Worker threads", _pill(f'{_fmt_num(hsw.get("workers", 1))} × Playwright · shared pool', "violet")),
            ("Process memory", _esc(mem_txt)),
        ]
    )
    hsw_panel = (
        f'<section class="panel" id="hsw"><div class="panel-head">'
        f'<h2 class="panel-title t-violet">{_icon("zap")}HSW worker</h2>'
        f'{
            _pill("Init error", "bad", dot=True) if hsw_init_error
            else _pill("Degraded", "warn", dot=True) if (hsw_last_error or hsw_degraded)
            else _pill("Ready", "good", dot=True)
        }</div>'
        f'{hsw_rows}{_error_alert(hsw_init_error or hsw_last_error)}</section>'
    )

    # ── Active jobs panel ────────────────────────────────────────────────
    if jobs:
        job_cards = []
        for j in jobs:
            total = int(j.get("total") or 0)
            accepted = int(j.get("accepted") or 0)
            pct = _pct(accepted, total)
            started = j.get("started_at")
            elapsed = _fmt_duration(j.get("elapsed") or 0)
            job_cards.append(
                '<div class="job">'
                f'<div class="job-head"><span class="job-q" title="{_esc(j.get("question") or "")}">{_esc(j.get("question") or "(question pending)")}</span>'
                f'{_pill(str(j.get("status") or "?"), "info")}</div>'
                f'<div class="bar"><span style="width:{pct:.1f}%"></span></div>'
                f'<div class="bar-cap"><span>{_esc(j.get("origin") or "job")} · <span class="mono">{_esc(j.get("job_id"))}</span></span>'
                f'<span>{accepted}/{total} tasks</span></div>'
                '<div class="job-meta">'
                f'<span>attempts {_fmt_num(j.get("attempts", 0))}</span>'
                f'<span>workers {_fmt_num(j.get("workers", 1))}</span>'
                f'<span>policy {_esc(j.get("policy") or "—")}</span>'
                f'<span>started {_esc(_ago(started))}</span>'
                f'<span>elapsed {_esc(elapsed)}</span>'
                '</div></div>'
            )
        jobs_body = f'<div class="jobs">{"".join(job_cards)}</div>'
    else:
        jobs_body = (
            '<div class="empty-ok">'
            f'{_icon("check", 16)}No active collections. New/unreviewed questions are queued automatically at startup — '
            'one question per job, 60 tasks normal / 10 tasks video.'
            '</div>'
        )
    jobs_panel = (
        f'<section class="panel section" id="jobs"><div class="panel-head">'
        f'<h2 class="panel-title">{_icon("radar")}Active collection jobs</h2>'
        f'{_pill(f"{len(jobs)} running" if jobs else "queue idle", "warn" if jobs else "good", dot=True)}</div>'
        f'{jobs_body}</section>'
    )

    # ── Targets table ────────────────────────────────────────────────────
    enabled_targets = sum(1 for t in targets if t.get("enabled"))
    total_attempts = sum(int(t.get("attempts") or 0) for t in targets)
    total_challenges = sum(int(t.get("challenges") or 0) for t in targets)
    total_429 = sum(int(t.get("rate_limited") or 0) for t in targets)
    total_errors = sum(int(t.get("errors") or 0) for t in targets)

    target_rows_html = []
    for t in targets:
        enabled = bool(t.get("enabled"))
        cooldown = float(t.get("cooldown_remaining") or 0)
        cooldown_html = (
            _pill(f"{cooldown:.0f}s", "warn") if cooldown > 0 else '<span class="v-muted">—</span>'
        )
        last_err = t.get("last_error") or ""
        err_html = (
            f'<div class="t-err" title="{_esc(last_err)}">{_esc(last_err)}</div>'
            if last_err
            else '<span class="t-err-none">—</span>'
        )
        rate_lim = int(t.get("rate_limited") or 0)
        errs = int(t.get("errors") or 0)
        note = str(t.get("note") or "").strip()
        note_html = f'<div class="t-note">{_esc(note)}</div>' if note else ""
        target_rows_html.append(
            "<tr>"
            f'<td><div class="t-name">{_esc(t.get("label") or "Unnamed target")}</div>{note_html}</td>'
            f'<td><span class="sitekey">{_esc(t.get("sitekey"))}</span></td>'
            f'<td class="mono">{_esc(t.get("host"))}</td>'
            f'<td>{_pill("Enabled" if enabled else "Disabled", "good" if enabled else "neutral", dot=True)}</td>'
            f'<td class="num">{_fmt_num(t.get("attempts", 0))}</td>'
            f'<td class="num">{_fmt_num(t.get("challenges", 0))}</td>'
            f'<td class="num">{f"<b class=v-warn>{_fmt_num(rate_lim)}</b>" if rate_lim else "0"}</td>'
            f'<td class="num">{f"<b class=v-bad>{_fmt_num(errs)}</b>" if errs else "0"}</td>'
            f'<td>{cooldown_html}</td>'
            f'<td>{err_html}</td>'
            "</tr>"
        )
    if not target_rows_html:
        target_rows_html.append('<tr><td colspan="10" class="v-muted">No targets configured.</td></tr>')

    targets_panel = (
        f'<section class="panel section" id="targets"><div class="panel-head">'
        f'<h2 class="panel-title t-indigo">{_icon("server")}Targets</h2>'
        f'<div class="chips" style="margin:0">'
        f'<span class="chip">enabled <b>{enabled_targets}/{len(targets)}</b></span>'
        f'<span class="chip">attempts <b>{_fmt_num(total_attempts)}</b></span>'
        f'<span class="chip">challenges <b>{_fmt_num(total_challenges)}</b></span>'
        f'<span class="chip{" chip-warn" if total_429 else ""}">429s <b>{_fmt_num(total_429)}</b></span>'
        f'<span class="chip{" chip-bad" if total_errors else ""}">errors <b>{_fmt_num(total_errors)}</b></span>'
        '</div></div>'
        '<div class="panel-note">Configured sitekeys and live runtime stats. Requests rotate randomly across all enabled targets.</div>'
        '<div class="table-wrap"><table><thead><tr>'
        '<th>Target</th><th>Sitekey</th><th>Host</th><th>Status</th>'
        '<th class="num">Attempts</th><th class="num">Challenges</th><th class="num">429s</th>'
        '<th class="num">Errors</th><th>Cooldown</th><th>Last error</th>'
        '</tr></thead><tbody>'
        + "".join(target_rows_html)
        + "</tbody></table></div></section>"
    )

    term_snap = terminal_feed.snapshot(filter_name="all", limit=24)
    term_text = terminal_feed.format_entries(term_snap["entries"], max_chars=4800)
    if not term_text:
        term_text = "Waiting for tracker, collection, or review events..."
    terminal_panel = (
        f'<section class="panel section" id="terminal"><div class="panel-head">'
        f'<h2 class="panel-title">{_icon("activity")}Live terminal feed</h2>'
        f'<div class="chips" style="margin:0">'
        f'<span class="chip">lines <b>{_fmt_num(term_snap["matched"])}</b></span>'
        f'<span class="chip">questions <b>{_fmt_num(term_snap["questions"])}</b></span>'
        f'<span class="chip{" chip-bad" if term_snap["errors"] else ""}">errors <b>{_fmt_num(term_snap["errors"])}</b></span>'
        f'<a class="btn" href="/api/terminal" target="_blank" rel="noopener">Terminal API</a>'
        '</div></div>'
        '<div class="panel-note">Secret-free console stream (questions seen, tracker polls, jobs &amp; proxy events). Also available in Discord via <span class="mono">/terminal</span>.</div>'
        f'<pre class="term-box">{_esc(term_text)}</pre></section>'
    )

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="20">
<meta name="color-scheme" content="dark">
<title>hCaptcha Tracker · Operations dashboard</title>
<link rel="icon" href="{_FAVICON}">
<style>{_CSS}</style>
</head>
<body>
<div class="shell">
  <header class="topbar">
    <div class="brand">
      <div class="logo">{_icon("shield", 24)}</div>
      <div>
        <h1>hCaptcha Tracker <span class="ver">v{_esc(snap.get("version") or "?")}</span></h1>
        <p class="sub">New-challenge tracking, solvability review and per-question dataset collection</p>
      </div>
    </div>
    <div class="topbar-right">
      <div class="clock">Service status<br><b>{_esc(_fmt_utc(time.time(), "%Y-%m-%d %H:%M:%S UTC"))}</b></div>
      {_pill(overall_label, overall_tone, dot=True).replace('class="pill ', 'class="pill pill-lg ')}
      <a class="btn" href="/health" target="_blank" rel="noopener">{_icon("activity", 14)}Health JSON</a>
      <a class="btn" href="/api/status" target="_blank" rel="noopener">{_icon("database", 14)}Status API</a>
    </div>
  </header>
  <div class="refresh-track" title="Auto-refreshes every 20 seconds"><span></span></div>

  <section class="kpis">{kpis}</section>

  <section class="grid">
    {bot_panel}
    {tracker_panel}
    {storage_panel}
    {collector_panel}
    {hsw_panel}
    {jobs_panel}
  </section>

  {targets_panel}

  {terminal_panel}

  <footer class="footer">
    <div>Only <span class="mono">image_drag_drop</span> and <span class="mono">image_label_area_select</span> (incl. video) are tracked.
      <span class="dot-sep">·</span> Each question is collected separately (60 normal / 10 video) and temp media &amp; ZIPs are deleted right after Discord delivery.</div>
    <div>Auto-refresh in <b id="refresh-in">20s</b> <span class="dot-sep">·</span> rendered {_esc(now_utc)} UTC</div>
  </footer>
</div>
<script>{_JS}</script>
</body>
</html>"""
    return html_doc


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
        snap = await asyncio.wait_for(status_provider(quick=True), timeout=4.0)
        coll = snap.get("collector") or {}
        hsw_s = (snap.get("hcaptcha") or {}).get("hsw") or {}
        return web.json_response(
            {
                "status": "ok",
                "service": "hcaptcha-tracker",
                "version": settings.app_version,
                "uptime_seconds": snap.get("uptime_seconds"),
                "bot_ready": bool((snap.get("bot") or {}).get("ready")),
                "tracker_running": bool((snap.get("tracker") or {}).get("running")),
                "active_jobs": len(coll.get("active_jobs") or []),
                "rss_mb": hsw_s.get("rss_mb"),
                "memory_limit_mb": hsw_s.get("memory_limit_mb"),
            }
        )

    async def api_status(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            snap = await asyncio.wait_for(status_provider(quick=False), timeout=10.0)
            return web.Response(
                text=json.dumps(snap, default=str),
                content_type="application/json",
            )
        except Exception as exc:
            log.exception("status provider failed")
            return web.json_response({"error": str(exc)}, status=500)

    async def api_terminal(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        fname = normalize_filter(request.query.get("filter"))
        try:
            limit = int(request.query.get("limit") or 50)
        except ValueError:
            limit = 50
        snap = terminal_feed.snapshot(filter_name=fname, limit=max(1, min(100, limit)))
        return web.json_response(
            {
                "ok": True,
                "seq": snap["seq"],
                "filter": snap["filter"],
                "available_filters": list(TERMINAL_FILTERS),
                "total": snap["total"],
                "matched": snap["matched"],
                "questions": snap["questions"],
                "errors": snap["errors"],
                "entries": [e.as_dict() for e in snap["entries"]],
            }
        )

    async def index(request: web.Request) -> web.Response:
        if not authorized(request):
            return web.Response(status=401, text="Unauthorized: append ?key=ADMIN_API_KEY")
        try:
            snap = await asyncio.wait_for(status_provider(quick=False), timeout=10.0)
            return web.Response(text=_render_dashboard(snap), content_type="text/html")
        except Exception as exc:
            log.exception("dashboard render failed")
            return web.Response(status=500, text=f"dashboard error: {exc}")

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/healthz", health)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/terminal", api_terminal)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.web_host, settings.port)
    await site.start()
    log.info("web status server listening on http://%s:%s (health: /health, dashboard: /)", settings.web_host, settings.port)
    return runner
