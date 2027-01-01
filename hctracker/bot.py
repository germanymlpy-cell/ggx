"""Discord bot: slash commands, persistent alert buttons (Solvable / Scrap), tracker loop, web status."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import time
from urllib.parse import unquote, urlsplit
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from .batch import (
    BatchItem,
    batch_item_request,
    build_batch_items,
    describe_batch_item,
    question_quota,
)
from .collector import (
    BatchArtifacts,
    CollectRequest,
    Collector,
    JobProgress,
    cleanup_stale_temp,
    counts_line,
    progress_bar,
    quota_for_question,
)
from .config import Settings, TargetSpec, public_config_summary
from .hcaptcha import HCaptchaClient
from .hsw_worker import HswWorker
from .imghash import compress_reference
from .normalize import kind_label, type_display, type_short
from .notifier import Notifier
from .review import ReviewSample, decision_label, scrape_review_samples
from .storage import (
    BaseStorage,
    family_review_state,
    family_variants,
    variant_review_states,
    variant_solvable_state,
    create_storage,
)
from .tracker import Tracker
from .terminal import emit_terminal, normalize_filter, terminal_feed
from .views import (
    AlertActionsView,
    CollectDynamicButton,
    FastReviewView,
    ModelSolveDynamicButton,
    SetupReviewView,
    TerminalView,
)

log = logging.getLogger("hctracker.bot")


def _clip(text: Any, limit: int = 1000) -> str:
    s = str(text if text is not None else "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _ts(epoch: float | None, style: str = "R") -> str:
    if not epoch:
        return "never"
    return f"<t:{int(epoch)}:{style}>"


def progress_text(p: JobProgress) -> str:
    elapsed = int(p.elapsed or max(0.0, time.time() - p.started_at))
    m, s = divmod(elapsed, 60)
    if p.phase in ("starting", "collecting"):
        lines = [
            f"⏳ Collecting {p.accepted}/{p.total} tasks — attempts {p.attempts}/{p.max_attempts} — {m}:{s:02d}",
            counts_line(p.counts),
        ]
        if p.question:
            lines.append(f"question: {_clip(p.question, 150)}")
        if p.current_target:
            lines.append(f"target: {p.current_target}")
        mode_bits = [f"policy {p.policy}"]
        if p.workers > 1:
            mode_bits.append(f"{p.workers} parallel scrapers")
        if p.reference_used:
            mode_bits.append(
                f"reference match: checked {p.reference_checked}, matched {p.reference_matches}"
            )
        lines.append(" · ".join(mode_bits))
        extras = []
        if p.skipped_policy:
            extras.append(f"skipped model-solvable {p.skipped_policy}")
        if p.skipped_question:
            extras.append(f"other question {p.skipped_question}")
        if p.autopass:
            extras.append(f"autopass {p.autopass}")
        if p.rate_limited:
            extras.append(f"rate-limited {p.rate_limited}")
        if p.errors:
            extras.append(f"errors {p.errors}")
        if p.ignored_type:
            extras.append(f"ignored type {p.ignored_type}")
        if extras:
            lines.append(" · ".join(extras))
        return _clip("\n".join(lines), 1900)
    if p.phase == "packing":
        return f"📦 Packing {p.accepted} task(s) into ZIP parts and rendering preview…"
    if p.phase == "ready":
        return f"📦 Packed {p.accepted} task(s) into {p.parts} ZIP part(s) ({p.zip_bytes / 1_048_576:.1f} MB)…"
    if p.phase == "cancelled":
        return "🛑 Collection cancelled; temp files deleted."
    if p.phase == "failed":
        return f"❌ Collection failed: {_clip(p.message, 300)}"
    return f"Status: {p.phase} {p.message}"


def _notice_embed(title: str, description: str = "", *, color: int = 0x0EA5E9) -> discord.Embed:
    return discord.Embed(
        title=_clip(title, 256),
        description=_clip(description, 4096) if description else None,
        color=color,
    )


def collection_progress_embed(
    p: JobProgress,
    request: CollectRequest | None = None,
    *,
    queue_pos: tuple[int, int] | None = None,
    parts_count: int | None = None,
    messages_count: int | None = None,
) -> discord.Embed:
    """Rich live embed for collection progress, packing, uploading, cancellation and failure."""
    elapsed = int(p.elapsed or max(0.0, time.time() - p.started_at))
    m, s = divmod(elapsed, 60)
    total = max(1, int(p.total or 0))
    accepted = int(p.accepted or 0)
    pct = int(round(100.0 * accepted / total))
    q_prefix = f"Question {queue_pos[0]}/{queue_pos[1]} · " if queue_pos else ""
    question = _clip(p.question or (request.question if request else None) or "Question collection", 256)
    origin = request.origin if request else "job"

    if p.phase == "cancelled":
        embed = discord.Embed(
            title=question,
            description=f"`{progress_bar(accepted, total)}` **{pct}%** · **{accepted}/{total} tasks** · `{m}:{s:02d}`\n"
                        "Collection stopped by user. Temporary media and archives deleted.",
            color=0xF59E0B,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name=f"🛑 {q_prefix}Collection Cancelled")
        embed.set_footer(text=f"Job {p.job_id} · {origin}")
        return embed

    if p.phase == "failed":
        embed = discord.Embed(
            title=question,
            description=_clip(f"Collection stopped due to an error.\n```{_clip(p.message, 800)}```", 2048),
            color=0xEF4444,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name=f"❌ {q_prefix}Collection Failed")
        embed.set_footer(text=f"Job {p.job_id} · {origin} · Temp files cleaned")
        return embed

    if p.phase == "uploading":
        author = f"📤 {q_prefix}Uploading Archives"
        status_line = (
            f"Sending **{accepted}** task(s) in **{parts_count or p.parts}** ZIP part(s) "
            f"({messages_count or 1} message(s))…"
        )
    elif p.phase == "ready":
        author = f"📦 {q_prefix}Archives Ready"
        status_line = f"Packed **{accepted}** task(s) into **{p.parts}** ZIP part(s) ({p.zip_bytes / 1_048_576:.1f} MB)"
    elif p.phase == "packing":
        author = f"📦 {q_prefix}Packing Archives"
        status_line = f"Building ZIP parts and preview for **{accepted}** task(s)…"
    else:
        author = f"⏳ {q_prefix}Collecting Dataset"
        status_line = counts_line(p.counts) if accepted else "Sampling targets for matching challenges…"

    embed = discord.Embed(
        title=question,
        description=_clip(
            f"`{progress_bar(accepted, total)}` **{pct}%** · **{accepted}/{total} tasks** · `{m}:{s:02d}`\n"
            f"{status_line}",
            2048,
        ),
        color=0x0EA5E9,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=author)
    embed.add_field(
        name="Attempts & Target",
        value=_clip(
            f"Attempts: **{p.attempts:,} / {p.max_attempts:,}**\n"
            f"Target: {p.current_target or 'Rotating targets…'}",
            1024,
        ),
        inline=True,
    )
    cfg_lines = [f"Policy: `{p.policy}` · Workers: **{p.workers}**"]
    if p.reference_used:
        cfg_lines.append(f"Ref match: **{p.reference_matches}** / {p.reference_checked} checked")
    embed.add_field(name="Configuration", value=_clip("\n".join(cfg_lines), 1024), inline=True)

    filters = []
    if p.skipped_policy:
        filters.append(f"Solvable skipped: **{p.skipped_policy}**")
    if p.skipped_question:
        filters.append(f"Other question: **{p.skipped_question}**")
    if p.ignored_type:
        filters.append(f"Ignored type: **{p.ignored_type}**")
    if p.autopass:
        filters.append(f"Autopass: **{p.autopass}**")
    if p.rate_limited:
        filters.append(f"429s: **{p.rate_limited}**")
    if p.errors:
        filters.append(f"Errors: **{p.errors}**")
    if filters:
        embed.add_field(name="Filters & Network", value=_clip(" · ".join(filters), 1024), inline=False)

    embed.set_footer(text=f"Job {p.job_id} · {origin} · Temp files cleaned after upload")
    return embed


@dataclass
class JobHandle:
    request: CollectRequest
    channel_id: int
    progress_message: Any = None
    queue_pos: tuple[int, int] | None = None
    task: asyncio.Task | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: str = "starting"
    progress: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "job_id": self.request.job_id,
            "origin": self.request.origin,
            "channel_id": self.channel_id,
            "status": self.status,
            "question": self.request.question,
            "total": self.request.effective_total(),
            "accepted": self.progress.get("accepted", 0),
            "attempts": self.progress.get("attempts", 0),
            "policy": self.progress.get("policy"),
            "workers": self.progress.get("workers", 1),
            "reference": bool(self.request.reference_bytes),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1),
        }


def collection_summary_embed(handle: JobHandle, artifacts: BatchArtifacts) -> discord.Embed:
    """Final status embed that replaces the live progress embed."""
    req = handle.request
    total = req.effective_total()
    n = len(artifacts.tasks)
    pct = int(round(100.0 * n / max(1, total)))
    counts_txt = counts_line(artifacts.progress.get("counts") or {}) if n else "no tasks"
    zip_mb = sum(p.size_bytes for p in artifacts.parts) / (1024 * 1024)
    partial = n < total
    q_prefix = f"Question {handle.queue_pos[0]}/{handle.queue_pos[1]} · " if handle.queue_pos else ""
    embed = discord.Embed(
        title=_clip(req.question, 256),
        description=_clip(
            f"`{progress_bar(n, total)}` **{pct}%** · **{n}/{total} tasks**\n{counts_txt}",
            2048,
        ),
        color=0xF59E0B if partial else 0x22C55E,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=f"⚠️ {q_prefix}Stopped Early" if partial else f"✅ {q_prefix}Question Collected")
    embed.add_field(
        name="Archives Delivered",
        value=_clip(
            f"**{len(artifacts.parts)}** ZIP part(s) · **{zip_mb:.1f} MB**\n{len(artifacts.messages)} message(s) posted",
            1024,
        ),
        inline=True,
    )
    embed.add_field(
        name="Run Stats",
        value=_clip(
            f"**{artifacts.progress.get('attempts', 0):,}** attempts · **{artifacts.progress.get('elapsed', 0)}s**\n"
            f"Cleanup: Temp files deleted",
            1024,
        ),
        inline=True,
    )
    embed.set_footer(text=f"Job {artifacts.job_id} · Preview & ZIP parts posted below")
    return embed


@dataclass
class SetupSession:
    id: str
    user_id: str
    channel_id: str
    samples: list[ReviewSample]
    scrape_summary: str
    index: int = 0
    decisions: list[bool | None] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


@dataclass
class FastReviewSession:
    id: str
    user_id: str
    channel_id: str
    message: Any = None
    samples: list[ReviewSample] = field(default_factory=list)
    decisions: list[tuple[ReviewSample, bool]] = field(default_factory=list)
    index: int = 0
    stopped: bool = False
    scrape_done: bool = False
    scrape_summary: str = ""
    scrape_error: str | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    producer_task: asyncio.Task | None = None
    created_at: float = field(default_factory=time.time)


@dataclass
class TerminalSession:
    id: str
    user_id: str
    channel_id: str
    filter_name: str = "all"
    live: bool = True
    stopped: bool = False
    since_seq: int = 0
    message: Any = None
    live_task: asyncio.Task | None = None
    live_until: float = 0.0
    created_at: float = field(default_factory=time.time)


def _split_proxy_url(proxy_url: str | None) -> tuple[str | None, aiohttp.BasicAuth | None]:
    """Split `http://user:pass@host:port` into `(clean_url, aiohttp.BasicAuth)` safely."""
    raw = str(proxy_url or "").strip()
    if not raw:
        return None, None
    parsed = urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None, None
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    clean_url = f"{parsed.scheme.lower()}://{netloc}"
    auth = None
    if parsed.username is not None:
        auth = aiohttp.BasicAuth(unquote(parsed.username), unquote(parsed.password or ""))
    return clean_url, auth


class HCTrackerBot(commands.Bot):
    def __init__(
        self,
        settings: Settings,
        *,
        discord_proxy: str | None = None,
        discord_proxy_label: str = "direct",
    ) -> None:
        intents = discord.Intents.default()
        proxy_clean, proxy_auth = _split_proxy_url(discord_proxy)
        kwargs: dict[str, Any] = {}
        if proxy_clean is not None:
            kwargs["proxy"] = proxy_clean
            if proxy_auth is not None:
                kwargs["proxy_auth"] = proxy_auth
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None, **kwargs)
        self.settings = settings
        self.discord_proxy_label = discord_proxy_label if proxy_clean is not None else "direct"
        self.started_at = time.time()
        self.ready_at: float | None = None
        self.storage: BaseStorage | None = None
        self.hsw = HswWorker(settings.hsw_workers)
        self.client: HCaptchaClient | None = None
        self.collector: Collector | None = None
        self.notifier: Notifier | None = None
        self.tracker: Tracker | None = None
        self.tracker_stop = asyncio.Event()
        self.active_jobs: dict[int, JobHandle] = {}
        self.setup_sessions: dict[str, SetupSession] = {}
        self.review_sessions: dict[str, FastReviewSession] = {}
        self.terminal_sessions: dict[str, TerminalSession] = {}
        self._queue_tasks: set[asyncio.Task] = set()
        self._bg_started = False
        self._closing = False
        self._tracker_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._self_ping_task: asyncio.Task | None = None
        self._auto_collect_task: asyncio.Task | None = None
        self._startup_cleanup_removed = 0

    # ── lifecycle ────────────────────────────────────────────────────────
    async def setup_hook(self) -> None:
        s = self.settings
        s.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._startup_cleanup_removed = cleanup_stale_temp(s.tmp_dir, None)
        log.info("temp cleanup: removed %d stale job/notify dir(s)", self._startup_cleanup_removed)

        self.storage = await create_storage(s)
        log.info("storage backend: %s", self.storage.kind)

        await asyncio.to_thread(self.hsw.start, True, 45.0)
        hsw_stats = self.hsw.stats()
        if hsw_stats.get("init_error"):
            log.error("HSW browser initialisation error: %s", hsw_stats["init_error"])

        self.client = HCaptchaClient(s, self.hsw)
        version = await self.client.ensure_version()
        log.info("hCaptcha api version: %s", version)

        self.collector = Collector(s, self.client, self.storage, self.hsw)
        self.notifier = Notifier(s, self.storage, self.hsw)
        self.tracker = Tracker(s, self.storage, self.client, on_new=self._on_new_challenge)

        # Persistent alert buttons are dispatched by custom_id templates, so
        # they work on every alert message without per-family view registration.
        self.add_dynamic_items(CollectDynamicButton, ModelSolveDynamicButton)
        log.info("registered persistent alert buttons (Solvable, Scrap)")

        for cmd in (
            start_cmd, stop_cmd, collect_cmd, scrap_cmd, setup_cmd,
            review_cmd, stop_review_cmd, terminal_cmd,
            status_cmd, newest_cmd, targets_cmd, subscribe_cmd, unsub_cmd, cancel_cmd,
        ):
            self.tree.add_command(cmd)
        self.tree.on_error = self._on_tree_error

        if not s.sync_commands_on_start:
            log.info("skipping slash command sync (SYNC_COMMANDS_ON_START=false)")
        else:
            try:
                cmd_payload = json.dumps(
                    [c.to_dict(self.tree) for c in sorted(self.tree.get_commands(), key=lambda x: x.name)],
                    sort_keys=True,
                    separators=(",", ":"),
                )
                cmd_hash = hashlib.sha1(cmd_payload.encode("utf-8")).hexdigest()[:16]
                scope_key = (
                    f"command_sync_hash:guild_{s.discord_guild_id}"
                    if s.discord_guild_id
                    else "command_sync_hash:global"
                )
                prev_hash = None
                try:
                    prev_hash = await self.storage.kv_get(scope_key)
                except Exception:
                    prev_hash = None
                if prev_hash == cmd_hash and not s.force_command_sync:
                    log.info("slash command signatures unchanged (%s); skipping redundant sync", cmd_hash)
                elif s.discord_guild_id:
                    guild = discord.Object(id=int(s.discord_guild_id))
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    log.info("synced %d slash command(s) to guild %s", len(synced), s.discord_guild_id)
                    await self.storage.kv_set(scope_key, cmd_hash)
                else:
                    synced = await self.tree.sync()
                    log.info("synced %d global slash command(s)", len(synced))
                    await self.storage.kv_set(scope_key, cmd_hash)
            except Exception as exc:
                log.exception("slash command sync failed: %s", exc)

    async def on_ready(self) -> None:
        log.info("logged in as %s (id=%s)", self.user, getattr(self.user, "id", None))
        db_kind = self.storage.kind if self.storage is not None else "n/a"
        emit_terminal("system", "BOT", f"Logged in as {self.user} · DB {db_kind}")
        if self._bg_started:
            return
        self._bg_started = True
        self.ready_at = time.time()
        if self.tracker is not None and self.settings.tracker_enabled:
            self._tracker_task = asyncio.create_task(self.tracker.run(self.tracker_stop), name="tracker")
        elif self.tracker is not None:
            self.tracker.state.enabled = False
            self.tracker.state.running = False
            log.info("tracker disabled by TRACKER_ENABLED=false")
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="temp-cleanup")
        if self.settings.self_ping_enabled and self.settings.render_external_url:
            self._self_ping_task = asyncio.create_task(self._self_ping_loop(), name="self-ping")
        if self.settings.auto_collect_on_start:
            self._auto_collect_task = asyncio.create_task(self._auto_collect(), name="auto-collect")

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        log.info("shutting down…")
        self.tracker_stop.set()
        for sess in list(self.review_sessions.values()):
            self._stop_review_session(sess, resume_tracker=False)
        for tsess in list(self.terminal_sessions.values()):
            self._stop_terminal_session(tsess)
        for handle in list(self.active_jobs.values()):
            if handle.task is not None and not handle.task.done():
                handle.task.cancel()
        bg_tasks = [
            t
            for t in (self._tracker_task, self._cleanup_task, self._self_ping_task, self._auto_collect_task)
            if t is not None
        ] + list(self._queue_tasks)
        for t in bg_tasks:
            if not t.done():
                t.cancel()
        pending = list(self.active_jobs.values())
        if bg_tasks or pending:
            await asyncio.gather(
                *bg_tasks,
                *[h.task for h in pending if h.task is not None],
                return_exceptions=True,
            )
        try:
            if self.storage is not None:
                await self.storage.close()
        except Exception:
            pass
        try:
            await asyncio.to_thread(self.hsw.close, 8.0)
        except Exception:
            pass
        try:
            await super().close()
        except Exception:
            pass

    # ── 24/7 tracker start / stop ────────────────────────────────────────
    def is_tracker_alive(self) -> bool:
        return self._tracker_task is not None and not self._tracker_task.done()

    async def start_tracker_loop(self, *, immediate: bool = True) -> str:
        """Start (or wake) the 24/7 new-challenge tracker loop."""
        if self.tracker is None:
            return "no_tracker"
        if self.review_sessions:
            return "paused_review"
        self.tracker.resume(run_now=False)
        self.tracker.state.enabled = True
        if self.is_tracker_alive():
            if immediate:
                self.tracker.trigger_now()
                emit_terminal("tracker", "STRT", "Triggered immediate tracker poll via /start")
            return "triggered"
        self.tracker_stop.clear()
        self._tracker_task = asyncio.create_task(
            self.tracker.run(self.tracker_stop, immediate=immediate),
            name="tracker",
        )
        emit_terminal("tracker", "STRT", "Started 24/7 new-challenge tracker via /start")
        return "started"

    async def stop_tracker_loop(self) -> str:
        """Stop the 24/7 background tracker loop without stopping the bot."""
        if self.tracker is None:
            return "no_tracker"
        task = self._tracker_task
        was_running = (task is not None and not task.done()) or self.tracker.state.running
        if not was_running:
            self.tracker._paused = False
            self.tracker.state.paused = False
            self.tracker.state.running = False
            self._tracker_task = None
            return "already_stopped"
        self.tracker_stop.set()
        self._tracker_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait([task], timeout=5.0)
            except Exception:
                pass
        self.tracker._paused = False
        self.tracker.state.paused = False
        self.tracker.state.running = False
        emit_terminal("tracker", "STOP", "Stopped 24/7 tracker via /stop")
        return "stopped"

    # ── background loops ─────────────────────────────────────────────────
    async def _cleanup_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1800)
                try:
                    removed = await asyncio.to_thread(cleanup_stale_temp, self.settings.tmp_dir, 3600)
                    if removed:
                        log.info("periodic temp cleanup removed %d dir(s)", removed)
                except Exception as exc:
                    log.debug("periodic temp cleanup failed: %s", exc)
        except asyncio.CancelledError:
            pass

    async def _self_ping_loop(self) -> None:
        url = self.settings.render_external_url.rstrip("/") + "/health"
        interval = max(60, int(self.settings.self_ping_interval_seconds))
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                await asyncio.sleep(min(60, interval))
                while True:
                    try:
                        async with session.get(url) as resp:
                            log.debug("self-ping %s -> HTTP %s", url, resp.status)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.debug("self-ping failed: %s", exc)
                    await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass

    async def _auto_collect(self) -> None:
        """Startup queue: collect every new/unreviewed question separately (60 / 10 tasks)."""
        s = self.settings
        try:
            # Let the first tracker cycle run first so new-challenge alerts are not delayed.
            waited = 0.0
            while waited < 90.0 and self.tracker is not None and self.tracker.state.cycles == 0 and not self.tracker_stop.is_set():
                await asyncio.sleep(2.0)
                waited += 2.0
            if waited < 10.0:
                await asyncio.sleep(10.0 - waited)
            if self.tracker_stop.is_set():
                return
            if not s.discord_channel_id:
                log.warning("AUTO_COLLECT_ON_START is on but DISCORD_CHANNEL_ID is not set; skipping startup batch")
                return
            channel = self.get_channel(int(s.discord_channel_id))
            if channel is None:
                try:
                    channel = await self.fetch_channel(int(s.discord_channel_id))
                except Exception as exc:
                    log.warning("auto batch: cannot access DISCORD_CHANNEL_ID %s: %s", s.discord_channel_id, exc)
                    return
            if channel.id in self.active_jobs:
                log.info("auto batch skipped: a collection is already running in channel %s", channel.id)
                return
            if self.collector is None or self.storage is None:
                return
            families = await self.storage.list_families(limit=1000, include_baseline=True)
            items = build_batch_items(
                families,
                include_baseline=False,
                policy=s.solvable_policy,
                default=s.auto_collect_total,
                video_default=s.collect_video_default,
            )
            if not items:
                log.info("auto batch: no new/unreviewed questions to collect")
                return
            log.info(
                "auto batch queued %d question(s): %s",
                len(items),
                " | ".join(describe_batch_item(it) for it in items[:12]),
            )
            results = await self._run_question_queue(
                channel,
                items,
                origin="auto",
                requested_by=str(getattr(self.user, "id", "auto")),
                drag_drop_cap=s.auto_collect_drag_drop_cap,
                video_cap=s.auto_collect_video_cap,
            )
            log.info("auto batch finished: %d question(s) processed", len(results))
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("auto collect failed to start")

    # ── per-question queue runner ────────────────────────────────────────
    def _track_queue_task(self, task: asyncio.Task) -> None:
        self._queue_tasks.add(task)
        task.add_done_callback(self._queue_tasks.discard)

    async def _wait_channel_free(self, channel_id: int, timeout: float = 300.0) -> bool:
        waited = 0.0
        while channel_id in self.active_jobs:
            if self._closing or self.tracker_stop.is_set() or waited >= timeout:
                return False
            await asyncio.sleep(1.0)
            waited += 1.0
        return True

    async def _run_question_queue(
        self,
        channel: Any,
        items: list[BatchItem],
        *,
        origin: str,
        requested_by: str | None,
        force: bool | None = None,
        sitekey: str | None = None,
        drag_drop_cap: int | None = None,
        video_cap: int | None = None,
    ) -> list[dict[str, Any]]:
        """Run one job per question sequentially; never mixes questions in a ZIP."""
        results: list[dict[str, Any]] = []
        total_items = len(items)
        for idx, item in enumerate(items, 1):
            if self.tracker_stop.is_set() or self._closing:
                break
            if not await self._wait_channel_free(int(channel.id)):
                log.info("question queue stopped: channel %s stayed busy", channel.id)
                break
            req = batch_item_request(
                item,
                origin=origin,
                requested_by=requested_by,
                channel_id=str(channel.id),
                force=force,
                sitekey=sitekey,
                drag_drop_cap=drag_drop_cap,
                video_cap=video_cap,
                parallel_workers=self.settings.collect_workers,
            )
            try:
                init_p = JobProgress(
                    job_id=req.job_id,
                    phase="starting",
                    total=item.total,
                    max_attempts=int(req.max_attempts or self.settings.collect_max_attempts),
                    question=item.question,
                    workers=req.parallel_workers,
                )
                msg = await channel.send(
                    embed=collection_progress_embed(init_p, req, queue_pos=(idx, total_items))
                )
            except Exception as exc:
                log.warning("queue: could not post progress message for %r: %s", item.question[:60], exc)
                results.append({"question": item.question, "status": "failed", "tasks": 0, "total": item.total})
                continue
            handle = JobHandle(
                request=req,
                channel_id=channel.id,
                progress_message=msg,
                queue_pos=(idx, total_items),
            )
            self.active_jobs[channel.id] = handle
            handle.task = asyncio.create_task(
                self._run_job(handle, channel, msg), name=f"{origin}-collect-{req.job_id}"
            )
            handle.task.add_done_callback(self._job_done_callback)
            try:
                await handle.task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    # The queue task itself was cancelled (shutdown): cancel the child too.
                    if handle.task is not None and not handle.task.done():
                        handle.task.cancel()
                    raise
                # `/cancel` cancelled the active question: stop the queue.
                results.append(
                    {
                        "question": item.question,
                        "status": "cancelled",
                        "tasks": int(handle.progress.get("accepted") or 0),
                        "total": item.total,
                    }
                )
                break
            results.append(
                {
                    "question": item.question,
                    "status": handle.status,
                    "tasks": int(handle.progress.get("accepted") or 0),
                    "total": item.total,
                    "job_id": req.job_id,
                }
            )
            if idx < total_items:
                await asyncio.sleep(1.5)
        return results

    async def _run_manual_queue(
        self,
        channel: Any,
        items: list[BatchItem],
        overview_message: Any,
        *,
        requested_by: str | None,
        force: bool = False,
        sitekey: str | None = None,
    ) -> None:
        try:
            results = await self._run_question_queue(
                channel,
                items,
                origin="command",
                requested_by=requested_by,
                force=bool(force),
                sitekey=sitekey,
            )
            done = sum(1 for r in results if r.get("status") == "done")
            cancelled = sum(1 for r in results if r.get("status") == "cancelled")
            failed = sum(1 for r in results if r.get("status") not in ("done", "cancelled"))
            rows = []
            for r in results[:15]:
                mark = {"done": "✅", "cancelled": "🛑"}.get(r.get("status"), "❌")
                rows.append(
                    f"{mark} **{_clip(r.get('question'), 100)}** — `{r.get('tasks', 0)}/{r.get('total', 0)}`"
                )
            if len(results) > 15:
                rows.append(f"… +{len(results) - 15} more")
            summary = discord.Embed(
                title=f"Question Queue Finished ({len(items)} total)",
                description=_clip("\n".join(rows) if rows else "No questions processed.", 4096),
                color=0x22C55E if not failed and not cancelled else 0xF59E0B,
                timestamp=datetime.now(timezone.utc),
            )
            summary.set_author(name="📋 Batch Queue Summary")
            summary.add_field(
                name="Outcome",
                value=f"✅ Delivered: **{done}** · ❌ Failed: **{failed}** · 🛑 Cancelled: **{cancelled}**",
                inline=False,
            )
            await self._safe_edit(overview_message, embed=summary)
        except asyncio.CancelledError:
            await self._safe_edit(
                overview_message,
                embed=_notice_embed(
                    "🛑 Question Queue Cancelled",
                    "Remaining queued collections stopped and temp files deleted.",
                    color=0xF59E0B,
                ),
            )

    # ── notifier / views ─────────────────────────────────────────────────
    async def _on_new_challenge(self, family: dict[str, Any], challenge: Any, result: Any = None) -> int:
        if self.notifier is None:
            return 0
        sent = await self.notifier.notify_new(self, family, challenge, result)
        if sent:
            q_txt = str(family.get("display_text") or getattr(challenge, "question", "") or "")[:75]
            emit_terminal("tracker", "ALRT", f"Sent new-drop alert ({sent} ch): {q_txt}")
        return sent

    # ── job plumbing ─────────────────────────────────────────────────────
    def _job_done_callback(self, task: asyncio.Task) -> None:
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass

    async def _safe_edit(self, message: Any, content: str | None = None, *, embed: Any = None) -> None:
        if message is None:
            return
        try:
            if embed is not None:
                await message.edit(content=None, embed=embed)
            else:
                await message.edit(content=_clip(content or "", 1950))
        except discord.NotFound:
            pass
        except Exception as exc:
            log.debug("message edit failed: %s", exc)

    # ── interaction acknowledgement helpers ──────────────────────────────
    # Discord only gives a bot 3 seconds to acknowledge an interaction.
    # Slow DB queries / Mongo reconnects / CPU-heavy work must never happen
    # before the ACK, otherwise the user sees
    # "The application didn't respond in time".

    async def _defer_thinking(self, interaction: discord.Interaction) -> bool:
        """Acknowledge with a 'thinking…' message (new message people can see)."""
        if interaction.response.is_done():
            return True
        try:
            await interaction.response.defer(thinking=True)
            return True
        except discord.InteractionResponded:
            return True
        except Exception as exc:
            log.warning("could not acknowledge interaction: %s", exc)
            return False

    async def _defer_update(self, interaction: discord.Interaction) -> bool:
        """Acknowledge a component click in place (used when editing the clicked message)."""
        if interaction.response.is_done():
            return True
        try:
            await interaction.response.defer(thinking=False)
            return True
        except discord.InteractionResponded:
            return True
        except Exception as exc:
            log.warning("could not acknowledge interaction update: %s", exc)
            return False

    async def _defer_ephemeral(self, interaction: discord.Interaction) -> bool:
        """Acknowledge with an ephemeral 'thinking…' message (slash commands)."""
        if interaction.response.is_done():
            return True
        try:
            await interaction.response.defer(thinking=True, ephemeral=True)
            return True
        except discord.InteractionResponded:
            return True
        except Exception as exc:
            log.warning("could not acknowledge interaction: %s", exc)
            return False

    async def _ephemeral(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        title: str | None = None,
        color: int = 0x0EA5E9,
    ) -> None:
        """Send an ephemeral embed whether or not the interaction was acknowledged."""
        embed = _notice_embed(title or "Notice", text, color=color)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception:
            log.debug("ephemeral reply failed", exc_info=True)

    async def _fail_thinking(self, interaction: discord.Interaction, text: str) -> None:
        """Ephemeral error embed after a 'thinking…' defer; removes the placeholder first."""
        if not interaction.response.is_done():
            await self._ephemeral(interaction, text, title="Action Failed", color=0xEF4444)
            return
        try:
            await interaction.delete_original_response()
        except Exception:
            pass
        try:
            await interaction.followup.send(
                embed=_notice_embed("Action Failed", text, color=0xEF4444),
                ephemeral=True,
            )
        except Exception:
            log.debug("ephemeral followup failed", exc_info=True)

    def _is_action_authorized(self, interaction: discord.Interaction) -> bool:
        raw = self.settings.discord_owner_id.strip()
        owners = {part.strip() for part in raw.replace(";", ",").split(",") if part.strip()}
        if owners:
            return str(interaction.user.id) in owners
        if interaction.guild is None:
            return True
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_guild))

    async def _deny(self, interaction: discord.Interaction) -> None:
        msg = (
            "You are not authorized to use this bot.\n"
            "Set `DISCORD_OWNER_ID` to your Discord user ID (or, if unset, grant Manage Server permission)."
        )
        await self._ephemeral(interaction, msg, title="⛔ Unauthorized", color=0xEF4444)

    async def start_interaction_job(self, interaction: discord.Interaction, request: CollectRequest) -> JobHandle | None:
        channel = interaction.channel
        if channel is None or self.collector is None:
            if interaction.response.is_done():
                await self._fail_thinking(interaction, "This channel is not available.")
            else:
                await self._ephemeral(interaction, "This channel is not available.")
            return None
        existing = self.active_jobs.get(channel.id)
        if existing is not None:
            text = f"A collection is already running in this channel (job `{existing.request.job_id}`). Use `/cancel` first."
            if interaction.response.is_done():
                await self._fail_thinking(interaction, text)
            else:
                await self._ephemeral(interaction, text)
            return None
        # Acknowledge BEFORE any slow work so Discord never shows
        # "The application didn't respond in time".
        if not await self._defer_thinking(interaction):
            return None
        # Re-check after deferring to close the race between two quick clicks.
        existing = self.active_jobs.get(channel.id)
        if existing is not None:
            await self._fail_thinking(
                interaction,
                f"A collection is already running in this channel (job `{existing.request.job_id}`).",
            )
            return None
        try:
            progress_msg = await interaction.original_response()
        except Exception as exc:
            log.warning("could not fetch interaction original response: %s", exc)
            return None
        request.channel_id = str(channel.id)
        request.requested_by = str(interaction.user.id)
        handle = JobHandle(request=request, channel_id=channel.id, progress_message=progress_msg)
        self.active_jobs[channel.id] = handle
        handle.task = asyncio.create_task(self._run_job(handle, channel, progress_msg), name=f"collect-{request.job_id}")
        handle.task.add_done_callback(self._job_done_callback)
        return handle

    async def _run_job(self, handle: JobHandle, channel: Any, progress_msg: Any) -> None:
        assert self.collector is not None and self.storage is not None
        loop = asyncio.get_running_loop()
        last_edit = 0.0
        artifacts: BatchArtifacts | None = None

        async def on_progress(p: JobProgress) -> None:
            nonlocal last_edit
            handle.progress = p.as_dict()
            handle.status = p.phase
            now = loop.time()
            if last_edit == 0.0 or now - last_edit >= 6.0 or p.phase not in ("starting", "collecting"):
                last_edit = now
                await self._safe_edit(
                    progress_msg,
                    embed=collection_progress_embed(p, handle.request, queue_pos=handle.queue_pos),
                )

        try:
            handle.status = "collecting"
            artifacts = await self.collector.collect(handle.request, progress_cb=on_progress)
            handle.progress = artifacts.progress
            handle.status = "uploading"
            up_progress = JobProgress(
                job_id=handle.request.job_id,
                phase="uploading",
                total=handle.request.effective_total(),
                accepted=len(artifacts.tasks),
                counts=artifacts.progress.get("counts") or {},
                attempts=int(artifacts.progress.get("attempts") or 0),
                max_attempts=int(artifacts.progress.get("max_attempts") or 0),
                policy=str(artifacts.progress.get("policy") or "skip_solvable"),
                workers=int(artifacts.progress.get("workers") or 1),
                question=handle.request.question,
                started_at=handle.started_at,
                elapsed=round(time.time() - handle.started_at, 1),
                parts=len(artifacts.parts),
            )
            await self._safe_edit(
                progress_msg,
                embed=collection_progress_embed(
                    up_progress,
                    handle.request,
                    queue_pos=handle.queue_pos,
                    parts_count=len(artifacts.parts),
                    messages_count=len(artifacts.messages),
                ),
            )
            try:
                await self.collector.deliver(artifacts, channel)
            finally:
                # deliver() cleans up in its own finally; make sure here as well.
                artifacts.cleanup()
            artifacts.cleanup()  # idempotent; ensure temp files are gone even if deliver was cancelled
            handle.status = "done"
            summary_embed = collection_summary_embed(handle, artifacts)
            await self._safe_edit(progress_msg, embed=summary_embed)
            try:
                await self.storage.add_batch_record(artifacts.summary_record("delivered", str(channel.id)))
            except Exception as exc:
                log.debug("could not save batch record: %s", exc)
            log.info(
                "job %s delivered: tasks=%d parts=%d messages=%d attempts=%s",
                artifacts.job_id, len(artifacts.tasks), len(artifacts.parts), len(artifacts.messages),
                artifacts.progress.get("attempts"),
            )
        except asyncio.CancelledError:
            handle.status = "cancelled"
            if artifacts is not None:
                artifacts.cleanup()
            try:
                await self.storage.add_batch_record(
                    {
                        "id": handle.request.job_id,
                        "created_at": handle.started_at,
                        "finished_at": time.time(),
                        "status": "cancelled",
                        "question": handle.request.question,
                        "collected": handle.progress.get("accepted", 0),
                    }
                )
            except Exception:
                pass
            cancel_p = JobProgress(
                job_id=handle.request.job_id,
                phase="cancelled",
                total=handle.request.effective_total(),
                accepted=int(handle.progress.get("accepted") or 0),
                question=handle.request.question,
                started_at=handle.started_at,
            )
            await self._safe_edit(
                progress_msg,
                embed=collection_progress_embed(cancel_p, handle.request, queue_pos=handle.queue_pos),
            )
            raise
        except Exception as exc:
            handle.status = "failed"
            log.exception("collection job %s failed", handle.request.job_id)
            if artifacts is not None:
                artifacts.cleanup()
            fail_p = JobProgress(
                job_id=handle.request.job_id,
                phase="failed",
                total=handle.request.effective_total(),
                accepted=int(handle.progress.get("accepted") or 0),
                question=handle.request.question,
                started_at=handle.started_at,
                message=f"{type(exc).__name__}: {exc}",
            )
            await self._safe_edit(
                progress_msg,
                embed=collection_progress_embed(fail_p, handle.request, queue_pos=handle.queue_pos),
            )
        finally:
            handle.finished_at = time.time()
            if self.active_jobs.get(handle.channel_id) is handle:
                self.active_jobs.pop(handle.channel_id, None)

    async def handle_family_button(self, interaction: discord.Interaction, family_id: str) -> None:
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        # Acknowledge FIRST (Discord's 3-second deadline), THEN hit the database.
        if not await self._defer_thinking(interaction):
            return
        if self.storage is None:
            await self._fail_thinking(interaction, "Bot is still starting; try again shortly.")
            return
        try:
            family = await self.storage.get_family(family_id)
        except Exception as exc:
            log.exception("could not load family %s for the Scrap button", family_id)
            await self._fail_thinking(interaction, f"Could not load that challenge: {type(exc).__name__}: {_clip(exc, 200)}")
            return
        if family is None:
            await self._fail_thinking(interaction, "That challenge is not in the database anymore.")
            return
        channel = interaction.channel
        if channel is not None and channel.id in self.active_jobs:
            await self._fail_thinking(
                interaction, "A collection is already running in this channel. Use `/cancel` first."
            )
            return
        question = str(family.get("display_text") or "").strip()
        if not question:
            raws = family.get("raw_questions") or []
            question = str(raws[0]).strip() if raws else ""
        if not question:
            await self._fail_thinking(interaction, "That challenge has no question text stored.")
            return
        quota = question_quota(family)  # 60 tasks normal questions, 10 tasks video questions
        # Explicit Scrap click: collect this one question with its quota. Policy
        # still applies, so variants marked Solvable are skipped (never scraped).
        req = CollectRequest(
            total=quota,
            question=question,
            family_id=family_id,
            origin="button",
            parallel_workers=self.settings.collect_workers,
        )
        await self.start_interaction_job(interaction, req)

    async def handle_model_solvable_button(
        self, interaction: discord.Interaction, family_id: str, variant_key: str
    ) -> None:
        """Mark one question+variant as solvable from a new-challenge alert (does not scrape)."""
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        if self.storage is None:
            await self._ephemeral(interaction, "Bot is still starting; try again shortly.")
            return
        # Acknowledge the click in place immediately (deferred update); the alert
        # embed is edited once the DB write finishes, so a slow DB/Mongo reconnect
        # can never exceed Discord's 3-second interaction deadline.
        if not await self._defer_update(interaction):
            return
        try:
            family = await self.storage.set_variant_solvable(
                family_id, variant_key, True, str(interaction.user.id)
            )
        except Exception as exc:
            log.exception("saving solvable decision failed: %s", exc)
            await self._ephemeral(
                interaction, f"Could not save the decision: {type(exc).__name__}: {_clip(exc, 200)}"
            )
            return
        if family is None:
            await self._ephemeral(interaction, "That challenge is not in the database anymore.")
            return
        state = family_review_state(family)
        q_txt = str(family.get("display_text") or "")[:70]
        emit_terminal("review", "SAVE", f"✅ Solvable (alert) · {q_txt} [{variant_key[:10]}]")
        embed = None
        message = interaction.message
        if message is not None and getattr(message, "embeds", None):
            try:
                embed = message.embeds[0].copy()
                embed.color = 0x22C55E
                embed.add_field(
                    name="Review saved",
                    value=_clip(
                        f"**Solvable** — <@{interaction.user.id}>\n"
                        f"Variant `{variant_key}` is marked model-solvable and will be skipped "
                        f"(question state: **{state}**). Nothing was scraped. Prefer changing it? "
                        "Use `/setup` (or `/collect … force:true`).",
                        1024,
                    ),
                    inline=False,
                )
            except Exception:
                log.debug("could not copy alert embed", exc_info=True)
                embed = None
        view = AlertActionsView(family_id, variant_key, model_solved=True)
        try:
            if embed is not None:
                await interaction.edit_original_response(embed=embed, view=view)
            else:
                await interaction.edit_original_response(view=view)
        except Exception as exc:
            log.debug("alert message edit failed: %s", exc)
            await self._ephemeral(
                interaction,
                f"Saved: solvable — variant `{variant_key}` (question state: {state}). Nothing scraped.",
            )

    # ── /setup review flow ───────────────────────────────────────────────
    def _setup_summary_embed(self, session: SetupSession) -> discord.Embed:
        lines = []
        for i, (sample, dec) in enumerate(zip(session.samples, session.decisions), 1):
            lines.append(
                f"{i}. {decision_label(dec)}\n   **{_clip(sample.question, 90)}** · `{sample.variant_key}`"
            )
        embed = discord.Embed(
            title="Review Session Complete",
            description=_clip("\n".join(lines) if lines else "No cards reviewed.", 4096),
            color=0x22C55E,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="🧪 Solvability Review Summary")
        embed.add_field(
            name=f"Policy (`{self.settings.solvable_policy}`)",
            value=(
                "Variants marked **solvable** are skipped by default (`force:true` overrides).\n"
                "Variants marked **cannot solve** and unreviewed / new structural variants remain collectable."
            ),
            inline=False,
        )
        embed.set_footer(text=_clip(session.scrape_summary, 2048))
        return embed

    async def _send_setup_card(self, session: SetupSession, send: Any) -> None:
        if session.index >= len(session.samples):
            summary_embed = self._setup_summary_embed(session)
            self.setup_sessions.pop(session.id, None)
            await send(embed=summary_embed, ephemeral=True)
            return
        sample = session.samples[session.index]
        filename = f"setup_{session.index + 1}_{sample.variant_key}.jpg"
        file = discord.File(io.BytesIO(sample.preview), filename=filename)
        embed = sample.card_embed(session.index, len(session.samples), attachment_name=filename)
        await send(
            embed=embed,
            file=file,
            view=SetupReviewView(self, session.id, session.index),
            ephemeral=True,
        )

    async def handle_setup_decision(
        self, interaction: discord.Interaction, session_id: str, index: int, decision: bool | None
    ) -> None:
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        if self.storage is None:
            await self._ephemeral(interaction, "Storage is still starting; try again shortly.", title="Please Wait")
            return
        session = self.setup_sessions.get(session_id)
        if session is None:
            await self._ephemeral(
                interaction,
                "This review session expired. Run `/setup` again to get fresh cards.",
                title="Session Expired",
                color=0xF59E0B,
            )
            return
        if index != session.index or index >= len(session.samples):
            await self._ephemeral(interaction, "This review card was already answered.", title="Already Answered")
            return
        sample = session.samples[index]
        if decision is not None:
            try:
                family = await self.storage.set_variant_solvable(
                    sample.family_id, sample.variant_key, decision, str(interaction.user.id)
                )
            except Exception as exc:
                log.exception("saving setup decision failed: %s", exc)
                await self._ephemeral(
                    interaction,
                    f"Could not save the decision: {type(exc).__name__}: {_clip(exc, 200)}",
                    title="Save Failed",
                    color=0xEF4444,
                )
                return
            if family is None:
                await self._ephemeral(
                    interaction,
                    "That challenge family is no longer in the database.",
                    title="Not Found",
                    color=0xEF4444,
                )
                return
            sample.variant_solvable = decision
            sample.family_state = family_review_state(family)
            sample.reviewed_count = sum(1 for st in variant_review_states(family).values() if st is not None)
            sample.variant_count = len(family_variants(family))
        session.decisions.append(decision)
        if decision is not None:
            mark = "✅ Solvable" if decision else "❌ Unsolvable"
            emit_terminal("review", "SAVE", f"{mark} (/setup) · {sample.question[:65]} [{sample.variant_key[:10]}]")
        # Advance before awaiting anything so a double-click on the same card cannot
        # record a second decision while the edit is in flight.
        session.index += 1
        filename = f"setup_{index + 1}_{sample.variant_key}.jpg"
        saved_color = 0x22C55E if decision is True else (0xEF4444 if decision is False else 0x64748B)
        updated_embed = sample.card_embed(
            index,
            len(session.samples),
            attachment_name=filename,
            saved_text=f"{decision_label(decision)} — <@{interaction.user.id}>",
            color=saved_color,
        )
        try:
            await interaction.response.edit_message(
                content=None,
                embed=updated_embed,
                view=SetupReviewView(self, session.id, index, disabled=True),
            )
        except Exception as exc:
            log.debug("setup card edit failed: %s", exc)
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except Exception:
                    pass
        try:
            await self._send_setup_card(session, interaction.followup.send)
        except Exception:
            log.exception("sending next setup review card failed")

    # ── /review continuous fast-register flow ────────────────────────────
    def _stop_review_session(self, session: FastReviewSession, *, resume_tracker: bool = True) -> None:
        session.stopped = True
        session.stop_event.set()
        session.wake.set()
        if session.producer_task is not None and not session.producer_task.done():
            session.producer_task.cancel()
        self.review_sessions.pop(session.id, None)
        if resume_tracker and self.tracker is not None and not self.review_sessions:
            if self.is_tracker_alive():
                self.tracker.resume(run_now=True)
            else:
                self.tracker._paused = False
                self.tracker.state.paused = False

    async def _edit_review_message(
        self,
        interaction: discord.Interaction | None,
        session: FastReviewSession,
        **kwargs: Any,
    ) -> None:
        if session.message is not None:
            try:
                await session.message.edit(**kwargs)
                return
            except discord.NotFound:
                return
            except Exception:
                pass
        if interaction is not None:
            await interaction.edit_original_response(**kwargs)

    def _fast_review_summary_embed(
        self, session: FastReviewSession, *, reason: str = "Stopped by user"
    ) -> discord.Embed:
        solvable_n = sum(1 for _, dec in session.decisions if dec is True)
        scrap_n = sum(1 for _, dec in session.decisions if dec is False)
        lines = []
        for i, (sample, dec) in enumerate(session.decisions[-15:], max(1, len(session.decisions) - 14)):
            badge = "✅ Solvable" if dec else "📥 Scrap"
            lines.append(f"`{i}.` {badge} · **{_clip(sample.question, 90)}** (`{sample.variant_key}`)")
        if len(session.decisions) > 15:
            lines.insert(0, f"*…showing latest 15 of {len(session.decisions)} registered…*")
        embed = discord.Embed(
            title=f"Registered {len(session.decisions)} Variant(s) to Database",
            description=_clip("\n".join(lines) if lines else "No decisions were recorded in this session.", 4096),
            color=0x22C55E if session.decisions else 0x0EA5E9,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="⏹️ Review Stopped · Tracker Resumed")
        embed.add_field(
            name="Session Summary",
            value=(
                f"✅ **Solvable:** {solvable_n} (skipped under `{self.settings.solvable_policy}`)\n"
                f"📥 **Scrap:** {scrap_n} (marked collectable)"
            ),
            inline=True,
        )
        tracker_msg = (
            "🟢 Resumed polling all enabled sitekeys for new challenges."
            if (self.is_tracker_alive() and self.tracker is not None and not self.tracker.state.paused)
            else "⏹️ Tracker stopped — run `/start` to resume 24/7 new-challenge tracking."
        )
        embed.add_field(
            name="Background Tracker",
            value=f"{tracker_msg}\nReason: {reason}",
            inline=True,
        )
        if session.scrape_summary:
            embed.set_footer(text=_clip(session.scrape_summary, 2048))
        return embed

    async def start_fast_review(self, interaction: discord.Interaction) -> None:
        if self.client is None or self.storage is None:
            await self._fail_thinking(interaction, "Bot is still starting; try again shortly.")
            return

        # Stop any prior review session cleanly before starting a fresh one.
        for old in list(self.review_sessions.values()):
            self._stop_review_session(old, resume_tracker=False)
            if old.message is not None:
                try:
                    await old.message.edit(
                        content=None,
                        embed=self._fast_review_summary_embed(old, reason="Replaced by new /review session"),
                        attachments=[],
                        view=None,
                    )
                except Exception:
                    pass

        if self.tracker is not None:
            self.tracker.pause()

        session = FastReviewSession(
            id=uuid.uuid4().hex[:8],
            user_id=str(interaction.user.id),
            channel_id=str(interaction.channel_id or ""),
        )
        self.review_sessions[session.id] = session

        async def _on_sample(sample: ReviewSample) -> None:
            session.samples.append(sample)
            session.wake.set()

        async def _wait_for_slot() -> None:
            while not session.stop_event.is_set() and (len(session.samples) - session.index) >= 3:
                session.wake.clear()
                if session.stop_event.is_set() or (len(session.samples) - session.index) < 3:
                    break
                try:
                    await asyncio.wait_for(session.wake.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

        async def _produce() -> None:
            try:
                res = await scrape_review_samples(
                    self.settings,
                    self.client,  # type: ignore[arg-type]
                    self.storage,  # type: ignore[arg-type]
                    self.hsw,
                    include_reviewed=False,
                    on_sample=_on_sample,
                    continuous=True,
                    stop_event=session.stop_event,
                    wait_for_slot=_wait_for_slot,
                    max_idle_attempts=60,
                )
                session.scrape_summary = res.summary_text()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("continuous review sampling failed")
                session.scrape_error = f"{type(exc).__name__}: {exc}"
            finally:
                session.scrape_done = True
                session.wake.set()

        session.producer_task = asyncio.create_task(_produce(), name=f"fast-review-{session.id}")
        self._track_queue_task(session.producer_task)

        # Wait until Card #1 arrives (or stream exits).
        while not session.samples and not session.scrape_done and not session.stopped:
            session.wake.clear()
            if session.samples or session.scrape_done or session.stopped:
                break
            await session.wake.wait()

        if session.stopped:
            return

        if not session.samples:
            self._stop_review_session(session, resume_tracker=True)
            if session.scrape_error:
                await self._fail_thinking(
                    interaction,
                    f"Review sampling failed: {session.scrape_error}",
                )
            else:
                await interaction.edit_original_response(
                    content=None,
                    embed=_notice_embed(
                        "No Unreviewed Challenges Found",
                        "All sampled live challenges across enabled sitekeys already have review decisions.\n"
                        "Background tracker has resumed finding new challenges.\n\n"
                        + (f"`{session.scrape_summary}`" if session.scrape_summary else ""),
                        color=0x0EA5E9,
                    ),
                )
            return

        try:
            session.message = await interaction.original_response()
        except Exception:
            session.message = None

        first = session.samples[0]
        filename = f"review_1_{first.variant_key}.jpg"
        file = discord.File(io.BytesIO(first.preview), filename=filename)
        embed = first.review_embed(
            0,
            solvable_count=0,
            scrap_count=0,
            buffered_ahead=max(0, len(session.samples) - 1),
            attachment_name=filename,
        )
        await self._edit_review_message(
            interaction,
            session,
            content=None,
            embed=embed,
            attachments=[file],
            view=FastReviewView(self, session.id, 0),
        )

    async def handle_fast_review_decision(
        self, interaction: discord.Interaction, session_id: str, index: int, solvable: bool
    ) -> None:
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        if self.storage is None:
            await self._ephemeral(interaction, "Storage is still starting; try again shortly.", title="Please Wait")
            return
        session = self.review_sessions.get(session_id)
        if session is None or session.stopped:
            await self._ephemeral(
                interaction,
                "This review session has already ended. Run `/review` to start a new one.",
                title="Session Ended",
                color=0xF59E0B,
            )
            return
        if index != session.index or index >= len(session.samples):
            await self._ephemeral(interaction, "This card was already registered.", title="Already Answered")
            return
        if not await self._defer_update(interaction):
            return
        if session.message is None and getattr(interaction, "message", None) is not None:
            session.message = interaction.message

        sample = session.samples[index]
        try:
            family = await self.storage.set_variant_solvable(
                sample.family_id, sample.variant_key, solvable, str(interaction.user.id)
            )
        except Exception as exc:
            log.exception("saving review decision failed: %s", exc)
            await self._ephemeral(
                interaction,
                f"Could not save decision: {type(exc).__name__}: {_clip(exc, 200)}",
                title="Save Failed",
                color=0xEF4444,
            )
            return
        if family is None:
            await self._ephemeral(
                interaction,
                "That challenge family is no longer in the database.",
                title="Not Found",
                color=0xEF4444,
            )
            return

        session.decisions.append((sample, solvable))
        session.index += 1
        session.wake.set()
        emit_terminal(
            "review",
            "SAVE",
            f"{'✅ Solvable' if solvable else '📥 Scrap'} (/review) · {sample.question[:65]} [{sample.variant_key[:10]}]",
        )

        if session.index >= len(session.samples) and not session.scrape_done and not session.stopped:
            wait_embed = _notice_embed(
                "⏳ Fetching Next Challenge…",
                f"Saved **{'✅ Solvable' if solvable else '📥 Scrap'}** for `{sample.variant_key}`.\n"
                "Sampling next unreviewed challenge across enabled sitekeys…",
                color=0x0EA5E9,
            )
            try:
                await self._edit_review_message(
                    interaction,
                    session,
                    content=None,
                    embed=wait_embed,
                    attachments=[],
                    view=FastReviewView(self, session.id, index, waiting=True),
                )
            except Exception:
                pass
            while session.index >= len(session.samples) and not session.scrape_done and not session.stopped:
                session.wake.clear()
                if session.index < len(session.samples) or session.scrape_done or session.stopped:
                    break
                await session.wake.wait()

        if session.stopped:
            return

        if session.index < len(session.samples):
            nxt = session.samples[session.index]
            solvable_n = sum(1 for _, dec in session.decisions if dec is True)
            scrap_n = sum(1 for _, dec in session.decisions if dec is False)
            filename = f"review_{session.index + 1}_{nxt.variant_key}.jpg"
            file = discord.File(io.BytesIO(nxt.preview), filename=filename)
            nxt_embed = nxt.review_embed(
                session.index,
                solvable_count=solvable_n,
                scrap_count=scrap_n,
                buffered_ahead=max(0, len(session.samples) - session.index - 1),
                attachment_name=filename,
            )
            await self._edit_review_message(
                interaction,
                session,
                content=None,
                embed=nxt_embed,
                attachments=[file],
                view=FastReviewView(self, session.id, session.index),
            )
            return

        self._stop_review_session(session, resume_tracker=True)
        reason = session.scrape_error or "All sampled live challenges are now reviewed"
        await self._edit_review_message(
            interaction,
            session,
            content=None,
            embed=self._fast_review_summary_embed(session, reason=reason),
            attachments=[],
            view=None,
        )

    async def handle_fast_review_stop(self, interaction: discord.Interaction, session_id: str) -> None:
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        if not await self._defer_update(interaction):
            return
        session = self.review_sessions.get(session_id)
        if session is None:
            if self.tracker is not None and self.tracker.state.paused:
                self.tracker.resume(run_now=True)
            await self._ephemeral(
                interaction,
                "Review session is already stopped. Tracker is polling for new challenges.",
                title="Review Already Stopped",
            )
            return
        if session.message is None and getattr(interaction, "message", None) is not None:
            session.message = interaction.message
        self._stop_review_session(session, resume_tracker=True)
        await self._edit_review_message(
            interaction,
            session,
            content=None,
            embed=self._fast_review_summary_embed(session, reason="Stopped via Stop Review button"),
            attachments=[],
            view=None,
        )

    async def _on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        log.exception("slash command error: %s", error)
        await self._ephemeral(
            interaction,
            f"```{type(error).__name__}: {_clip(error, 350)}```",
            title="❌ Command Error",
            color=0xEF4444,
        )

    # ── /terminal live activity console ──────────────────────────────────
    def _stop_terminal_session(self, session: TerminalSession) -> None:
        session.live = False
        session.stopped = True
        if session.live_task is not None and not session.live_task.done():
            session.live_task.cancel()
        session.live_task = None
        self.terminal_sessions.pop(session.id, None)

    def _terminal_state_sig(self) -> tuple[Any, ...]:
        t = self.tracker.state if self.tracker is not None else None
        return (
            terminal_feed.latest_seq(),
            bool(t and t.running),
            bool(t and t.paused),
            int(t.cycles) if t else 0,
            len(self.active_jobs),
            len(self.review_sessions),
        )

    def build_terminal_embed(
        self,
        session: TerminalSession,
        *,
        note: str | None = None,
    ) -> discord.Embed:
        snap = terminal_feed.snapshot(
            filter_name=session.filter_name,
            since_seq=session.since_seq,
            limit=22,
        )
        entries = snap["entries"]
        body = terminal_feed.format_entries(entries, max_chars=3250)
        if not body:
            body = f"Waiting for events matching filter '{session.filter_name}'..."

        t = self.tracker.state if self.tracker is not None else None
        if t is None:
            t_txt = "🟡 Tracker init"
        elif t.paused:
            t_txt = f"⏸️ Paused (/review · cycle #{t.cycles})"
        elif t.running:
            t_txt = f"🟢 Tracking (cycle #{t.cycles})"
        elif t.enabled:
            t_txt = "🟡 Tracker stopped"
        else:
            t_txt = "⚪ Tracker off"

        proxy_s = self.client.proxy_snapshot() if self.client is not None else {}
        p_tot = int(proxy_s.get("total") or 0)
        p_cool = int(proxy_s.get("cooling_down") or 0)
        header_bits = [t_txt]
        if self.active_jobs:
            header_bits.append(f"📦 {len(self.active_jobs)} job(s)")
        if self.review_sessions:
            header_bits.append("⚡ Review active")
        if p_tot:
            header_bits.append(f"🌐 {p_tot} proxies" + (f" ({p_cool} cooling)" if p_cool else ""))

        filter_titles = {
            "all": "All Activity",
            "questions": "Questions Seen",
            "tracker": "Tracker Polls & Drops",
            "collect": "Collect / Scrap Jobs",
            "review": "Review / Setup",
            "errors": "Errors, 429s & Proxies",
        }
        flabel = filter_titles.get(session.filter_name, session.filter_name)
        desc = f"{' · '.join(header_bits)}\n```txt\n{body}\n```"
        if note:
            desc += f"\n*{_clip(note, 180)}*"

        if session.stopped:
            color = 0x64748B
            live_txt = "⏹️ Static snapshot"
        elif session.live:
            color = 0x22C55E
            rem = max(0, int(session.live_until - time.time()))
            live_txt = f"🔴 LIVE auto-refresh ({rem // 60}m {rem % 60:02d}s left)"
        else:
            color = 0x0EA5E9
            live_txt = "⏸️ Live paused — click ▶️ Start Live or 🔄 Refresh"

        embed = discord.Embed(
            title=f"{flabel} · {snap['matched']} line(s)",
            description=_clip(desc, 4096),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="🖥️ Live Operations Terminal")
        embed.set_footer(
            text=_clip(
                f"{live_txt} · Qs {snap['questions']} · Errors {snap['errors']} · Seq #{snap['seq']}",
                2048,
            )
        )
        return embed

    async def _terminal_live_loop(self, session: TerminalSession) -> None:
        last_key = self._terminal_state_sig()
        last_edit = time.monotonic()
        try:
            while session.live and not session.stopped and not self._closing and session.message is not None:
                rem = session.live_until - time.time()
                if rem <= 0:
                    session.live = False
                    try:
                        await session.message.edit(
                            content=None,
                            embed=self.build_terminal_embed(
                                session,
                                note="Live tail auto-paused after 5m. Click ▶️ Start Live to resume.",
                            ),
                            view=TerminalView(self, session.id, filter_name=session.filter_name, live=False),
                        )
                    except Exception:
                        pass
                    break

                await terminal_feed.wait_for_update(last_key[0], timeout=min(4.0, max(0.5, rem)))
                if not session.live or session.stopped or self._closing:
                    break
                cur_key = self._terminal_state_sig()
                if cur_key == last_key:
                    continue
                now_m = time.monotonic()
                wait_edit = 5.0 - (now_m - last_edit)
                if wait_edit > 0:
                    await asyncio.sleep(wait_edit)
                if not session.live or session.stopped or self._closing:
                    break
                last_key = self._terminal_state_sig()
                last_edit = time.monotonic()
                try:
                    await session.message.edit(
                        content=None,
                        embed=self.build_terminal_embed(session),
                        view=TerminalView(
                            self,
                            session.id,
                            filter_name=session.filter_name,
                            live=session.live,
                        ),
                    )
                except discord.NotFound:
                    self._stop_terminal_session(session)
                    break
                except Exception as exc:
                    log.debug("terminal live edit failed: %s", exc)
        except asyncio.CancelledError:
            pass

    def _start_terminal_live_task(self, session: TerminalSession) -> None:
        if session.live_task is not None and not session.live_task.done():
            session.live_task.cancel()
        session.live_until = time.time() + 300.0
        session.live = True
        session.live_task = asyncio.create_task(
            self._terminal_live_loop(session), name=f"terminal-{session.id}"
        )
        self._track_queue_task(session.live_task)

    async def start_terminal(
        self,
        interaction: discord.Interaction,
        *,
        filter_name: str = "all",
        live: bool = True,
    ) -> None:
        now = time.time()
        chan_id = str(interaction.channel_id or "")
        # Stop older terminal live loops in this channel (or expired > 1h) cleanly.
        for sid, old in list(self.terminal_sessions.items()):
            if (old.channel_id == chan_id and old.live) or (now - old.created_at > 3600):
                was_live = old.live
                self._stop_terminal_session(old)
                if was_live and old.message is not None:
                    try:
                        await old.message.edit(
                            content=None,
                            embed=self.build_terminal_embed(old, note="Replaced by newer /terminal session"),
                            view=None,
                        )
                    except Exception:
                        pass

        session = TerminalSession(
            id=uuid.uuid4().hex[:8],
            user_id=str(interaction.user.id),
            channel_id=chan_id,
            filter_name=normalize_filter(filter_name),
            live=bool(live),
            live_until=(now + 300.0) if live else 0.0,
        )
        self.terminal_sessions[session.id] = session
        view = TerminalView(self, session.id, filter_name=session.filter_name, live=session.live)
        embed = self.build_terminal_embed(session)
        try:
            await interaction.edit_original_response(content=None, embed=embed, view=view)
            session.message = await interaction.original_response()
        except Exception as exc:
            self._stop_terminal_session(session)
            await self._fail_thinking(interaction, f"Could not open terminal: {exc}")
            return
        if session.live and session.message is not None:
            self._start_terminal_live_task(session)

    async def handle_terminal_action(
        self,
        interaction: discord.Interaction,
        session_id: str,
        action: str,
    ) -> None:
        if not self._is_action_authorized(interaction):
            await self._deny(interaction)
            return
        if not await self._defer_update(interaction):
            return
        session = self.terminal_sessions.get(session_id)
        if session is None or session.stopped:
            await self._ephemeral(
                interaction,
                "This terminal session has been closed. Run `/terminal` again.",
                title="Terminal Closed",
            )
            return
        if session.message is None and getattr(interaction, "message", None) is not None:
            session.message = interaction.message

        note: str | None = None
        if action == "close":
            self._stop_terminal_session(session)
            if session.message is not None:
                await session.message.edit(
                    content=None,
                    embed=self.build_terminal_embed(session, note="Terminal closed"),
                    view=None,
                )
            else:
                await interaction.edit_original_response(
                    content=None,
                    embed=self.build_terminal_embed(session, note="Terminal closed"),
                    view=None,
                )
            return

        if action == "toggle_live":
            if session.live:
                session.live = False
                if session.live_task is not None and not session.live_task.done():
                    session.live_task.cancel()
                session.live_task = None
                note = "Live auto-refresh paused"
            else:
                self._start_terminal_live_task(session)
                note = "Live auto-refresh resumed (5m window)"
        elif action == "clear":
            session.since_seq = terminal_feed.latest_seq()
            note = "Screen cleared — showing new events from here"
        elif action.startswith("filter:"):
            session.filter_name = normalize_filter(action.split(":", 1)[1])

        view = TerminalView(self, session.id, filter_name=session.filter_name, live=session.live)
        embed = self.build_terminal_embed(session, note=note)
        if session.message is not None:
            try:
                await session.message.edit(content=None, embed=embed, view=view)
                return
            except Exception:
                pass
        await interaction.edit_original_response(content=None, embed=embed, view=view)

    # ── status snapshots / embeds ────────────────────────────────────────
    async def get_status_snapshot(self, quick: bool = False) -> dict[str, Any]:
        s = self.settings
        snap: dict[str, Any] = {
            "ok": True,
            "version": s.app_version,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "config": public_config_summary(s),
            "bot": {
                "ready": self.is_ready(),
                "user": str(self.user) if self.user else None,
                "latency_ms": round(self.latency * 1000, 1) if self.is_ready() else None,
                "ready_at": self.ready_at,
                "proxy_mode": self.discord_proxy_label,
                "auto_collect_on_start": s.auto_collect_on_start,
                "startup_temp_cleanup_removed": self._startup_cleanup_removed,
            },
            "hcaptcha": {
                "version": self.client.cached_version() if self.client else "",
                "hsw": self.hsw.stats(),
                "proxy_stats": (
                    self.client.proxy_snapshot()
                    if self.client
                    else {"total": len(s.proxy_urls), "cooling_down": 0, "failures": 0, "successes": 0}
                ),
            },
            "tracker": self.tracker.state.as_dict() if self.tracker else {"enabled": s.tracker_enabled, "running": False},
            "collector": {
                "active_jobs": [h.summary() for h in self.active_jobs.values()],
                "last_progress": self.collector.last_progress() if self.collector else None,
                "upload_limit_mb": s.discord_upload_limit_mb,
                "max_zip_parts": s.discord_max_zip_parts,
                "collect_max_attempts": s.collect_max_attempts,
                "collect_time_limit_seconds": s.collect_time_limit_seconds,
            },
            "targets": [],
        }
        runtime = self.client.runtime_snapshot() if self.client else {}
        for t in s.targets:
            rt = runtime.get(t.sitekey, {})
            snap["targets"].append(
                {
                    "sitekey": t.sitekey,
                    "host": t.host,
                    "label": t.label,
                    "enabled": t.enabled,
                    "note": t.note,
                    "attempts": rt.get("attempts", 0),
                    "challenges": rt.get("challenges", 0),
                    "autopass": rt.get("autopass", 0),
                    "rate_limited": rt.get("rate_limited", 0),
                    "errors": rt.get("errors", 0),
                    "cooldown_remaining": rt.get("cooldown_remaining", 0.0),
                    "last_error": rt.get("last_error"),
                    "last_success_at": rt.get("last_success_at"),
                }
            )
        if not quick:
            if self.storage is not None:
                try:
                    snap["storage"] = await asyncio.wait_for(self.storage.stats(), timeout=5.0)
                except Exception as exc:
                    snap["storage"] = {"error": str(exc)}
            else:
                snap["storage"] = {"backend": "not ready"}
            snap["subscriptions"] = []
            if self.storage is not None:
                try:
                    snap["subscriptions"] = await asyncio.wait_for(
                        self.storage.list_subscriptions(), timeout=4.0
                    )
                except Exception:
                    pass
        return snap

    async def build_status_embed(self) -> discord.Embed:
        snap = await self.get_status_snapshot()
        s = self.settings
        tracker = snap["tracker"]
        st = snap.get("storage", {})
        coll = snap["collector"]
        hsw = snap["hcaptcha"]["hsw"]
        proxy_stats = snap["hcaptcha"].get("proxy_stats") or {}
        last = tracker.get("last_cycle") or {}
        last_cycle_txt = (
            f"**{last.get('challenges', 0)}/{last.get('attempts', 0)}** ok · "
            f"**{last.get('new', 0)}** new · **{last.get('new_variants', 0)}** var · "
            f"429s **{last.get('rate_limited', 0)}** · err **{last.get('errors', 0)}**"
            if last
            else "waiting for first cycle"
        )
        t_badge = (
            "⏸️ Paused (review)" if tracker.get("paused")
            else ("🟢 Running" if tracker.get("running") else ("🟡 Stopped" if tracker.get("enabled") else "⚪ Disabled"))
        )
        tracker_val = (
            f"{t_badge} · **{tracker.get('cycles', 0)}** cycles ({s.tracker_interval_seconds}s × {s.tracker_samples_per_target})\n"
            f"Last ({_ts(tracker.get('last_cycle_finished'))}): {last_cycle_txt}\n"
            f"Totals: **{tracker.get('total_new', 0)}** new · **{tracker.get('total_observations', 0)}** obs"
        )
        if tracker.get("last_error"):
            tracker_val += f"\n⚠️ `{_clip(tracker['last_error'], 140)}`"

        storage_val = (
            f"Backend: **{st.get('backend', 'n/a')}** · v{st.get('catalog_version', '?')}\n"
            f"Families: **{st.get('families_new', 0)}** new · {st.get('families_baseline', 0)} base ({st.get('families_total', 0)} total)\n"
            f"Subscribers: **{st.get('subscriptions', 0)}**"
        )
        review_val = (
            f"Variants: **{st.get('variants_reviewed', 0)}/{st.get('variants_total', 0)}** reviewed\n"
            f"✅ Solvable: **{st.get('review_solvable', 0)}** · ❌ Collect: **{st.get('review_unsolvable', 0)}**\n"
            f"🆕 Pending: **{st.get('review_pending', 0)}** · 🔀 Mixed: **{st.get('review_mixed', 0)}**"
        )

        active = coll.get("active_jobs") or []
        if active:
            job_lines = [
                f"`{j['job_id']}` {j['accepted']}/{j['total']} ({_fmt_duration(j['elapsed'])})"
                for j in active[:3]
            ]
            coll_val = "Active:\n" + "\n".join(job_lines)
        elif coll.get("last_progress"):
            lp = coll["last_progress"]
            coll_val = f"Idle · Last `{lp.get('job_id')}`: {lp.get('accepted', 0)}/{lp.get('total', 0)} ({lp.get('phase')})"
        else:
            coll_val = "Idle · No collections yet"
        coll_val += (
            f"\nPolicy: `{s.solvable_policy}` · Auto start: **{s.auto_collect_on_start}**\n"
            f"ZIP cap: {s.discord_upload_limit_mb:g} MB × {s.discord_max_zip_parts} parts"
        )

        solves = int(hsw.get("solves") or 0)
        serr = int(hsw.get("solve_errors") or 0)
        mem_bits = f" · {hsw['rss_mb']} MB" if hsw.get("rss_mb") is not None else ""
        hsw_val = (
            f"Workers: **{hsw.get('workers', 1)}** (`{hsw.get('launch_mode') or '?'}`){mem_bits}\n"
            f"Solves: **{solves}** · Errors: **{serr}** · Restarts: **{hsw.get('restarts', 0)}**\n"
            f"Last: {hsw.get('last_solve_seconds', 0)}s · Video frames: {hsw.get('video_frames', 0)}"
        )
        if hsw.get("init_error") or hsw.get("last_error"):
            hsw_val += f"\n⚠️ `{_clip(hsw.get('last_error') or hsw.get('init_error'), 120)}`"

        enabled = sum(1 for t in snap["targets"] if t["enabled"])
        p_tot = int(proxy_stats.get("total") or 0)
        p_cool = int(proxy_stats.get("cooling_down") or 0)
        targets_val = (
            f"Enabled: **{enabled}/{len(snap['targets'])}** (see `/targets`)\n"
            f"Proxies: **{p_tot}**" + (f" ({p_cool} cooling)" if p_cool else " active")
        )

        ready_dot = "🟢 Online" if snap["bot"].get("ready") else "🟡 Starting"
        embed = discord.Embed(
            title=f"hCaptcha Tracker v{snap.get('version')}",
            description=(
                f"{ready_dot} · Up **{_fmt_duration(snap['uptime_seconds'])}** · "
                f"Gateway **{snap['bot'].get('latency_ms')} ms** · "
                f"API `{str(snap['hcaptcha'].get('version') or '?')[:12]}`"
            ),
            color=0x0EA5E9 if snap["bot"].get("ready") else 0xF59E0B,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="📊 System Operations Status")
        embed.add_field(name="Tracker", value=_clip(tracker_val, 1024), inline=True)
        embed.add_field(name="Storage", value=_clip(storage_val, 1024), inline=True)
        embed.add_field(name="Review Progress", value=_clip(review_val, 1024), inline=True)
        embed.add_field(name="Collector", value=_clip(coll_val, 1024), inline=True)
        embed.add_field(name="HSW Pool", value=_clip(hsw_val, 1024), inline=True)
        embed.add_field(name="Targets & Proxies", value=_clip(targets_val, 1024), inline=True)
        return embed

    async def build_targets_embed(self) -> discord.Embed:
        s = self.settings
        snap = await self.get_status_snapshot(quick=True)
        enabled_n = sum(1 for t in snap["targets"] if t["enabled"])
        embed = discord.Embed(
            title="Configured hCaptcha Targets",
            description=(
                f"**{enabled_n}/{len(snap['targets'])}** enabled · "
                f"Polling {s.tracker_samples_per_target} samples/target every {s.tracker_interval_seconds}s"
            ),
            color=0x0EA5E9,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="🎯 Target Sitekeys")
        for t in snap["targets"][:20]:
            cd = float(t.get("cooldown_remaining") or 0)
            if not t["enabled"]:
                badge = "🔴 Disabled"
            elif cd > 0:
                badge = f"⏳ Cooldown {cd:.0f}s"
            else:
                badge = "🟢 Active"
            value = (
                f"{badge} · `{t['host']}`\n"
                f"`{t['sitekey']}`\n"
                f"Attempts **{t['attempts']}** · Challenges **{t['challenges']}** · "
                f"Autopass **{t['autopass']}** · 429s **{t['rate_limited']}** · Errors **{t['errors']}**"
            )
            if t.get("last_error"):
                value += f"\n⚠️ `{_clip(t['last_error'], 120)}`"
            embed.add_field(name=_clip(t["label"] or t["sitekey"], 250), value=_clip(value, 1024), inline=False)
        if len(snap["targets"]) > 20:
            embed.set_footer(text=f"+{len(snap['targets']) - 20} more target(s) configured via TARGETS_JSON")
        return embed

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "hcaptcha-tracker",
            "version": self.settings.app_version,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "bot_ready": self.is_ready(),
            "tracker_running": bool(self.tracker and self.tracker.state.running),
            "active_jobs": len(self.active_jobs),
        }


# ── slash commands ───────────────────────────────────────────────────────


def _bot(interaction: discord.Interaction) -> HCTrackerBot:
    return interaction.client  # type: ignore[return-value]


@app_commands.command(
    name="start",
    description="Start the 24/7 background tracker to alert on new challenge drops",
)
async def start_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if not await bot._defer_thinking(interaction):
        return
    if bot.tracker is None:
        await bot._fail_thinking(interaction, "Bot is still initializing; try again in a few seconds.")
        return

    outcome = await bot.start_tracker_loop(immediate=True)
    if outcome == "paused_review":
        await interaction.edit_original_response(
            content=None,
            embed=_notice_embed(
                "⏸️ Review Mode Active",
                "`/review` currently has background tracking paused.\n"
                "Click **⏹️ Stop Review** or run `/stop_review` to resume 24/7 new-challenge alerts.",
                color=0xF59E0B,
            ),
        )
        return

    s = bot.settings
    enabled_n = sum(1 for t in s.targets if t.enabled)
    subs = 0
    if bot.storage is not None:
        try:
            subs = len(await asyncio.wait_for(bot.storage.list_subscriptions(), timeout=3.0))
        except Exception:
            pass
    alert_dest = (
        f"<#{s.discord_channel_id}>" if s.discord_channel_id else (f"{subs} subscribed channel(s)" if subs else "⚠️ None — run `/subscribe` in your alert channel")
    )
    if subs and s.discord_channel_id:
        alert_dest += f" + {subs} subscriber(s)"

    st = bot.tracker.state
    title = (
        "🟢 24/7 Tracker Started"
        if outcome == "started"
        else "🟢 24/7 Tracker Already Running · Polling Now"
    )
    embed = discord.Embed(
        title="Continuous New-Challenge Monitoring Active",
        description=(
            f"Watching **{enabled_n}** enabled target(s) every **{s.tracker_interval_seconds}s** "
            f"(**{s.tracker_samples_per_target}** samples/target) and alerting immediately on new drops."
        ),
        color=0x22C55E,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=title)
    embed.add_field(name="Alert Destination", value=_clip(alert_dest, 1024), inline=True)
    embed.add_field(
        name="Catalog Mode",
        value=(
            "Baseline v2 (`SEED_BASELINE=true`)\nAlerts on new families & new variants"
            if s.seed_baseline
            else "Alert all (`SEED_BASELINE=false`)\nAlerts on every unseen prompt"
        ),
        inline=True,
    )
    embed.add_field(
        name="Progress So Far",
        value=f"Cycles: **{st.cycles}** · New: **{st.total_new}** · Observations: **{st.total_observations}**",
        inline=False,
    )
    embed.set_footer(text="Use /terminal to watch live activity · /stop to pause 24/7 tracking")
    await interaction.edit_original_response(content=None, embed=embed)


@app_commands.command(
    name="stop",
    description="Stop the 24/7 background new-challenge tracker",
)
async def stop_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if not await bot._defer_thinking(interaction):
        return
    if bot.tracker is None:
        await bot._fail_thinking(interaction, "Tracker is not initialized yet.")
        return

    outcome = await bot.stop_tracker_loop()
    st = bot.tracker.state
    if outcome == "already_stopped":
        embed = discord.Embed(
            title="Tracker Is Already Stopped",
            description="No background new-challenge polling is currently running.\nRun `/start` to turn 24/7 tracking back on.",
            color=0x64748B,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="⏹️ 24/7 Tracker Stopped")
    else:
        embed = discord.Embed(
            title="Background New-Challenge Tracking Stopped",
            description="Stopped the 24/7 polling loop cleanly. Bot commands, `/review`, `/collect`, and `/scrap` remain available.",
            color=0xEF4444,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name="🛑 24/7 Tracker Stopped")
    embed.add_field(
        name="Session Totals",
        value=f"Cycles: **{st.cycles}** · New: **{st.total_new}** · Observations: **{st.total_observations}**",
        inline=False,
    )
    embed.set_footer(text="Run /start anytime to resume 24/7 new-drop alerts")
    await interaction.edit_original_response(content=None, embed=embed)


@app_commands.command(
    name="collect",
    description="Collect one question as per-question ZIPs, or queue new/unreviewed questions",
)
@app_commands.describe(
    question="Question to collect. Empty = queue only new/unreviewed questions (one ZIP set per question)",
    total="Tasks for this question (default 60 normal / 10 video; max 300; only with question)",
    drag_drop_cap="Optional non-video task cap for this question (default 60)",
    video_cap="Optional video task cap for this question (default 10)",
    sitekey="Restrict collection to one configured sitekey (optional)",
    force="Collect even variants marked model-solvable (bypasses SOLVABLE_POLICY for this job)",
)
async def collect_cmd(
    interaction: discord.Interaction,
    question: Optional[str] = None,
    total: Optional[int] = None,
    drag_drop_cap: Optional[int] = None,
    video_cap: Optional[int] = None,
    sitekey: Optional[str] = None,
    force: bool = False,
) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    # Acknowledge immediately; validation, DB lookups and queue building happen
    # after the ACK so slow queries can never exceed Discord's 3-second deadline.
    if not await bot._defer_thinking(interaction):
        return
    if bot.storage is None or bot.collector is None:
        await bot._fail_thinking(interaction, "Bot is still starting; try again shortly.")
        return
    if total is not None and (total < 1 or total > 300):
        await bot._fail_thinking(interaction, "total must be between 1 and 300.")
        return
    if drag_drop_cap is not None and (drag_drop_cap < 0 or drag_drop_cap > 300):
        await bot._fail_thinking(interaction, "drag_drop_cap must be between 0 and 300.")
        return
    if video_cap is not None and (video_cap < 0 or video_cap > 300):
        await bot._fail_thinking(interaction, "video_cap must be between 0 and 300.")
        return
    q = (question or "").strip() or None
    if q and len(q) > 300:
        await bot._fail_thinking(interaction, "question is too long (max 300 chars).")
        return
    sk = (sitekey or "").strip() or None
    if sk:
        target = next((t for t in bot.settings.targets if t.sitekey == sk), None)
        if target is None:
            await bot._fail_thinking(interaction, "Unknown sitekey. See `/targets`.")
            return
        if not target.enabled:
            await bot._fail_thinking(
                interaction, "That sitekey is disabled in TARGETS. Enable it first or omit `sitekey`."
            )
            return
    channel = interaction.channel
    if channel is None:
        await bot._fail_thinking(interaction, "This channel is not available.")
        return

    if q is None:
        # No question = auto queue of new/unreviewed questions, never a mixed ZIP.
        if total is not None or drag_drop_cap is not None or video_cap is not None:
            await bot._fail_thinking(
                interaction,
                "`total`, `drag_drop_cap` and `video_cap` apply only when `question` is given. "
                "The auto queue collects each new/unreviewed question separately with 60 tasks "
                "(normal) or 10 tasks (video).",
            )
            return
        if channel.id in bot.active_jobs:
            await bot._fail_thinking(
                interaction, "A collection is already running in this channel. Use `/cancel` first."
            )
            return
        try:
            families = await bot.storage.list_families(limit=1000, include_baseline=True)
        except Exception as exc:
            log.exception("queue: could not list families")
            await bot._fail_thinking(interaction, f"Could not load questions: {type(exc).__name__}: {_clip(exc, 200)}")
            return
        items = build_batch_items(
            families,
            include_baseline=False,
            policy=bot.settings.solvable_policy,
            default=bot.settings.collect_total_default,
            video_default=bot.settings.collect_video_default,
        )
        if not items:
            await bot._fail_thinking(
                interaction,
                "No new/unreviewed questions are queued right now. Pass `question` to collect a specific question.",
            )
            return
        overview = await interaction.original_response()
        q_lines = []
        for i, it in enumerate(items[:15], 1):
            q_kind = "Video" if it.is_video else "Normal"
            q_lines.append(f"`{i}.` **{_clip(it.question, 110)}**\n　{it.total} tasks · {q_kind} · `{it.state}`")
        if len(items) > 15:
            q_lines.append(f"… +{len(items) - 15} more question(s)")
        q_embed = discord.Embed(
            title=f"Queued {len(items)} Question(s)",
            description=_clip("\n".join(q_lines), 4096),
            color=0x0EA5E9,
            timestamp=datetime.now(timezone.utc),
        )
        q_embed.set_author(name="📋 Sequential Per-Question Batch")
        q_embed.set_footer(text="Each question gets its own progress card and ZIP set below")
        try:
            await interaction.edit_original_response(content=None, embed=q_embed)
        except Exception as exc:
            log.debug("queue overview edit failed: %s", exc)
        task = asyncio.create_task(
            bot._run_manual_queue(
                channel,
                items,
                overview,
                requested_by=str(interaction.user.id),
                force=bool(force),
                sitekey=sk,
            ),
            name="collect-question-queue",
        )
        bot._track_queue_task(task)
        return

    try:
        families = await bot.storage.list_families(limit=1000, include_baseline=True)
    except Exception as exc:
        log.exception("collect: could not list families")
        await bot._fail_thinking(interaction, f"Could not load questions: {type(exc).__name__}: {_clip(exc, 200)}")
        return
    quota, family = quota_for_question(
        q,
        families,
        default=bot.settings.collect_total_default,
        video_default=bot.settings.collect_video_default,
    )
    total_v = quota if total is None else int(total)
    req = CollectRequest(
        total=total_v,
        question=q,
        family_id=(family or {}).get("id"),
        sitekey=sk,
        drag_drop_cap=drag_drop_cap,
        video_cap=video_cap,
        origin="command",
        force=bool(force),
        parallel_workers=bot.settings.collect_workers,
    )
    await bot.start_interaction_job(interaction, req)


_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?(:\d{1,5})?$")


@app_commands.command(
    name="scrap",
    description="Targeted scrape: one question, extra parallel scraper, optional reference-image match",
)
@app_commands.describe(
    question="Exact/fuzzy question text to hunt for (e.g. 'Click all cells where two lines overlap')",
    tasks="How many challenge bundles to collect (1–300)",
    sitekey="Recommended: scrape only this sitekey (autocomplete)",
    host="Optional host override, e.g. discord.com (bare domain, no https://)",
    reference="Optional reference image: it is compressed and only tasks showing the same picture are kept",
    force="Collect even variants marked model-solvable (bypasses SOLVABLE_POLICY for this job)",
)
async def scrap_cmd(
    interaction: discord.Interaction,
    question: str,
    tasks: int,
    sitekey: Optional[str] = None,
    host: Optional[str] = None,
    reference: Optional[discord.Attachment] = None,
    force: bool = False,
) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    # Acknowledge immediately; validating inputs, reading/compressing the
    # reference image and starting the job all happen after the ACK.
    if not await bot._defer_thinking(interaction):
        return
    s = bot.settings
    if bot.collector is None or bot.storage is None or bot.client is None:
        await bot._fail_thinking(interaction, "Bot is still starting; try again shortly.")
        return
    q = (question or "").strip()
    if not q or len(q) > 300:
        await bot._fail_thinking(interaction, "question is required and must be at most 300 characters.")
        return
    if tasks < 1 or tasks > 300:
        await bot._fail_thinking(interaction, "tasks must be between 1 and 300.")
        return

    sk = (sitekey or "").strip() or None
    host_v = (host or "").strip().lower().rstrip("/") or None
    if host_v and ("://" in host_v or "/" in host_v or not _HOST_RE.match(host_v)):
        await bot._fail_thinking(
            interaction, "host must be a bare domain like `discord.com` (no scheme, no path)."
        )
        return
    base_target: TargetSpec | None = None
    if sk:
        found = next((t for t in s.targets if t.sitekey == sk), None)
        if found is None:
            await bot._fail_thinking(interaction, "Unknown sitekey. Pick one from autocomplete or see `/targets`.")
            return
        if not found.enabled:
            await bot._fail_thinking(
                interaction,
                "That sitekey is disabled in TARGETS. Enable it first (or omit `sitekey` to use all enabled targets).",
            )
            return
        base_target = found
    enabled_targets = [t for t in s.targets if t.enabled]
    if not base_target and not enabled_targets:
        await bot._fail_thinking(interaction, "No enabled targets configured.")
        return
    explicit_targets: list[TargetSpec] | None
    if base_target is not None:
        explicit_targets = [replace(base_target, host=host_v) if host_v else base_target]
    elif host_v:
        explicit_targets = [replace(t, host=host_v) for t in enabled_targets]
    else:
        explicit_targets = None  # collector uses all enabled targets with random rotation

    ref_bytes: bytes | None = None
    ref_name: str | None = None
    if reference is not None:
        if reference.size and reference.size > 12_000_000:
            await bot._fail_thinking(interaction, "Reference image is too large (max 12 MB).")
            return
        try:
            raw = await reference.read()
            compressed = await asyncio.to_thread(
                compress_reference, raw, max_side=s.reference_max_side, quality=s.reference_jpeg_quality
            )
        except ValueError as exc:
            await bot._fail_thinking(interaction, f"Reference image is not usable: {_clip(exc, 250)}")
            return
        except Exception as exc:
            await bot._fail_thinking(interaction, f"Could not read reference image: {_clip(exc, 200)}")
            return
        ref_bytes = compressed.data
        ref_name = reference.filename or "reference"

    workers = min(8, max(2, int(s.scrap_workers)))
    extra_clients = [bot.client.clone() for _ in range(workers - 1)]
    req = CollectRequest(
        total=int(tasks),
        question=q,
        sitekey=sk,
        targets=explicit_targets,
        origin="scrap",
        force=bool(force),
        reference_bytes=ref_bytes,
        reference_name=ref_name,
        parallel_workers=workers,
        extra_clients=extra_clients,
        max_attempts=s.scrap_max_attempts,
        time_limit=s.scrap_time_limit_seconds,
    )
    await bot.start_interaction_job(interaction, req)


@app_commands.command(
    name="setup",
    description="Scrape fresh challenges and record whether the model can solve each question+variant",
)
@app_commands.describe(
    samples="How many distinct question+variant cards to review (default 6, max 10)",
    question="Only sample challenges matching this question (optional)",
    sitekey="Only scrape this sitekey (default: all enabled sitekeys in random rotation)",
    include_reviewed="Also show variants that already have a saved decision (re-review)",
)
async def setup_cmd(
    interaction: discord.Interaction,
    samples: Optional[int] = None,
    question: Optional[str] = None,
    sitekey: Optional[str] = None,
    include_reviewed: bool = False,
) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if bot.client is None or bot.storage is None:
        await bot._ephemeral(interaction, "Bot is still starting; try again shortly.", title="Please Wait")
        return
    want = 6 if samples is None else int(samples)
    if want < 1 or want > 10:
        await bot._ephemeral(interaction, "`samples` must be between 1 and 10.", title="Invalid Parameter", color=0xEF4444)
        return
    q = (question or "").strip() or None
    if q and len(q) > 300:
        await bot._ephemeral(interaction, "`question` is too long (max 300 chars).", title="Invalid Parameter", color=0xEF4444)
        return
    sk = (sitekey or "").strip() or None
    if sk:
        target = next((t for t in bot.settings.targets if t.sitekey == sk), None)
        if target is None:
            await bot._ephemeral(interaction, "Unknown sitekey. See `/targets`.", title="Unknown Sitekey", color=0xEF4444)
            return
        if not target.enabled:
            await bot._ephemeral(
                interaction,
                "That sitekey is disabled in `TARGETS`. Enable it first or omit `sitekey`.",
                title="Sitekey Disabled",
                color=0xF59E0B,
            )
            return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await scrape_review_samples(
            bot.settings,
            bot.client,
            bot.storage,
            bot.hsw,
            samples=want,
            question=q,
            sitekey=sk,
            include_reviewed=bool(include_reviewed),
        )
    except Exception as exc:
        log.exception("setup sampling failed")
        await interaction.followup.send(
            embed=_notice_embed(
                "❌ Setup Sampling Failed",
                f"```{type(exc).__name__}: {_clip(exc, 350)}```",
                color=0xEF4444,
            ),
            ephemeral=True,
        )
        return
    if not result.samples:
        await interaction.followup.send(
            embed=_notice_embed(
                "No Review Samples Found",
                f"No unreviewed challenges matched (or all sampled variants already have decisions).\n\n"
                f"`{result.summary_text()}`\n\n"
                "Try `include_reviewed:true`, another `sitekey`, or check `/targets`.",
                color=0xF59E0B,
            ),
            ephemeral=True,
        )
        return
    now = time.time()
    # prune expired sessions so ephemeral state cannot grow forever
    for sid in [sid for sid, sess in bot.setup_sessions.items() if now - sess.created_at > 3600]:
        bot.setup_sessions.pop(sid, None)
    session = SetupSession(
        id=uuid.uuid4().hex[:8],
        user_id=str(interaction.user.id),
        channel_id=str(interaction.channel_id or ""),
        samples=result.samples,
        scrape_summary=result.summary_text(),
    )
    bot.setup_sessions[session.id] = session
    log.info("setup review session %s: %d card(s) — %s", session.id, len(session.samples), result.summary_text())
    await bot._send_setup_card(session, interaction.followup.send)


@app_commands.command(
    name="review",
    description="Continuous review mode: cycle all sitekeys with Solvable / Scrap / Stop Review buttons",
)
async def review_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if not await bot._defer_thinking(interaction):
        return
    await bot.start_fast_review(interaction)


@app_commands.command(
    name="stop_review",
    description="Stop active review mode and resume finding new challenges",
)
async def stop_review_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    await bot._defer_ephemeral(interaction)
    sessions = list(bot.review_sessions.values())
    if not sessions:
        if bot.tracker is not None and bot.tracker.state.paused:
            if bot.is_tracker_alive():
                bot.tracker.resume(run_now=True)
            else:
                bot.tracker._paused = False
                bot.tracker.state.paused = False
        msg = (
            "No active `/review` session. Background tracker is polling for new challenges."
            if bot.is_tracker_alive()
            else "No active `/review` session. Tracker is stopped — run `/start` to begin 24/7 tracking."
        )
        await bot._ephemeral(
            interaction,
            msg,
            title="Tracker Active" if bot.is_tracker_alive() else "Tracker Stopped",
        )
        return
    total_saved = 0
    for sess in sessions:
        total_saved += len(sess.decisions)
        bot._stop_review_session(sess, resume_tracker=True)
        if sess.message is not None:
            try:
                await sess.message.edit(
                    content=None,
                    embed=bot._fast_review_summary_embed(sess, reason="Stopped via /stop_review"),
                    attachments=[],
                    view=None,
                )
            except Exception:
                pass
    tail_msg = (
        f"Stopped review mode (**{total_saved}** variant(s) registered) and resumed finding new challenges."
        if bot.is_tracker_alive()
        else f"Stopped review mode (**{total_saved}** variant(s) registered). Run `/start` to resume 24/7 tracking."
    )
    await bot._ephemeral(
        interaction,
        tail_msg,
        title="⏹️ Review Stopped · Tracker Resumed" if bot.is_tracker_alive() else "⏹️ Review Stopped",
        color=0x22C55E,
    )


@app_commands.command(
    name="terminal",
    description="Open a live operations terminal showing clean logs, questions seen, tracker polls & errors",
)
@app_commands.describe(
    filter="Filter console entries (default: All activity)",
    live="Auto-refresh in place when new activity arrives (default: True)",
)
@app_commands.choices(
    filter=[
        app_commands.Choice(name="All activity", value="all"),
        app_commands.Choice(name="Questions & challenges seen", value="questions"),
        app_commands.Choice(name="Tracker polls & new drops", value="tracker"),
        app_commands.Choice(name="Collect & /scrap jobs", value="collect"),
        app_commands.Choice(name="Review & /setup decisions", value="review"),
        app_commands.Choice(name="Errors, 429s & proxy drops", value="errors"),
    ]
)
async def terminal_cmd(
    interaction: discord.Interaction,
    filter: Optional[str] = None,
    live: bool = True,
) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if not await bot._defer_thinking(interaction):
        return
    await bot.start_terminal(interaction, filter_name=filter or "all", live=bool(live))


@scrap_cmd.autocomplete("sitekey")
@collect_cmd.autocomplete("sitekey")
@setup_cmd.autocomplete("sitekey")
async def sitekey_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Shared sitekey autocomplete for /scrap, /collect and /setup."""
    bot = interaction.client
    settings = getattr(bot, "settings", None)
    if settings is None:
        return []
    cur = (current or "").strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for t in settings.targets:
        hay = f"{t.sitekey} {t.host} {t.label} {t.note}".lower()
        if cur and cur not in hay:
            continue
        name = f"{t.label or t.sitekey[:8]} · {t.sitekey[:8]}… · {t.host}"
        if not t.enabled:
            name += " (disabled)"
        choices.append(app_commands.Choice(name=name[:100], value=t.sitekey))
        if len(choices) >= 25:
            break
    return choices


@app_commands.command(name="status", description="Show tracker, bot, collector and storage status")
async def status_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    embed = await bot.build_status_embed()
    await interaction.followup.send(embed=embed, ephemeral=True)


@app_commands.command(name="newest", description="List the newest challenge families discovered by the tracker")
@app_commands.describe(count="How many families to show (default 10)", include_baseline="Also include the seeded baseline catalog")
async def newest_cmd(interaction: discord.Interaction, count: Optional[int] = None, include_baseline: bool = False) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if bot.storage is None:
        await bot._ephemeral(interaction, "Storage is still starting.", title="Please Wait")
        return
    limit = 10 if count is None else max(1, min(int(count), 25))
    await interaction.response.defer(ephemeral=True, thinking=True)
    families = await bot.storage.list_families(limit=limit, include_baseline=include_baseline, order="first_seen")
    stats = await bot.storage.stats()
    if not families:
        msg = (
            f"No new challenge families discovered yet since the baseline "
            f"({stats.get('families_baseline', 0)} known prompts seeded)."
        )
        if not include_baseline:
            msg += "\nPass `include_baseline:True` to list the seeded catalog."
        await interaction.followup.send(
            embed=_notice_embed("No New Families Yet", msg, color=0x0EA5E9),
            ephemeral=True,
        )
        return
    lines = []
    for i, fam in enumerate(families, 1):
        sources = fam.get("sources") or []
        src_bits = [f"`{src.get('sitekey')}`" for src in sources[:2] if src.get("sitekey") != "baseline"]
        src_txt = ", ".join(src_bits) if src_bits else "baseline"
        flag = " · baseline" if fam.get("is_baseline") else ""
        state = family_review_state(fam)
        state_icon = {
            "unreviewed": "🆕 Unreviewed",
            "needs_review": "⚠️ Needs review",
            "solvable": "✅ Solvable",
            "unsolvable": "❌ Non-solvable",
            "mixed": "🔀 Mixed",
        }.get(state, state)
        variants = family_variants(fam)
        reviewed = sum(1 for st in variant_review_states(fam).values() if st is not None)
        v_txt = f" ({reviewed}/{len(variants)} var)" if variants else ""
        lines.append(
            f"**{i}. {_clip(fam.get('display_text'), 130)}**\n"
            f"　{type_display(fam.get('request_type'), bool(fam.get('is_video')))} · {src_txt} · "
            f"{_ts(fam.get('first_seen_at'))} · **{fam.get('seen_count', 1)}×**{flag} · {state_icon}{v_txt}"
        )
    embed = discord.Embed(
        title="Newest Challenge Families" + (" (incl. baseline)" if include_baseline else ""),
        description=_clip("\n\n".join(lines), 4096),
        color=0x0EA5E9,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name="🗂️ Challenge Catalog")
    embed.set_footer(
        text=f"New: {stats.get('families_new', 0)} · Baseline: {stats.get('families_baseline', 0)} · Total: {stats.get('families_total', 0)}"
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@app_commands.command(name="targets", description="Show configured sitekeys and their live runtime stats")
async def targets_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    embed = await bot.build_targets_embed()
    await interaction.followup.send(embed=embed, ephemeral=True)


@app_commands.command(name="subscribe", description="Subscribe this channel to new-challenge alerts")
async def subscribe_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if bot.storage is None or interaction.channel is None:
        await bot._ephemeral(interaction, "Storage is still starting.", title="Please Wait")
        return
    await bot._defer_ephemeral(interaction)
    cid = str(interaction.channel.id)
    gid = str(interaction.guild.id) if interaction.guild else None
    try:
        await bot.storage.add_subscription(cid, gid, str(interaction.user.id))
    except Exception as exc:
        log.exception("subscribe failed")
        await bot._ephemeral(
            interaction,
            f"Could not subscribe: {type(exc).__name__}: {_clip(exc, 200)}",
            title="Subscribe Failed",
            color=0xEF4444,
        )
        return
    already = cid == str(bot.settings.discord_channel_id or "")
    msg = f"Channel `{cid}` is now subscribed to new-challenge alerts."
    if already:
        msg += "\n*(It is also the default `DISCORD_CHANNEL_ID`.)*"
    msg += (
        "\n\nAlerts include a preview image and persistent **Solvable** / **Scrap** buttons."
    )
    await bot._ephemeral(interaction, msg, title="✅ Subscribed to Alerts", color=0x22C55E)


@app_commands.command(name="unsubscribe", description="Unsubscribe this channel from new-challenge alerts")
async def unsub_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if bot.storage is None or interaction.channel is None:
        await bot._ephemeral(interaction, "Storage is still starting.", title="Please Wait")
        return
    await bot._defer_ephemeral(interaction)
    cid = str(interaction.channel.id)
    try:
        removed = await bot.storage.remove_subscription(cid)
    except Exception as exc:
        log.exception("unsubscribe failed")
        await bot._ephemeral(
            interaction,
            f"Could not unsubscribe: {type(exc).__name__}: {_clip(exc, 200)}",
            title="Unsubscribe Failed",
            color=0xEF4444,
        )
        return
    msg = "Removed this channel from alert subscriptions." if removed else "This channel was not subscribed."
    if cid == str(bot.settings.discord_channel_id or ""):
        msg += "\n*Note: it remains configured as `DISCORD_CHANNEL_ID`, so default alerts still post here.*"
    await bot._ephemeral(
        interaction,
        msg,
        title="✅ Unsubscribed" if removed else "Not Subscribed",
        color=0x22C55E if removed else 0x0EA5E9,
    )


@app_commands.command(name="cancel", description="Cancel the active collection in this channel")
async def cancel_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    channel = interaction.channel
    if channel is None:
        await bot._ephemeral(interaction, "This channel is not available.", title="Unavailable", color=0xEF4444)
        return
    handle = bot.active_jobs.get(channel.id)
    if handle is None:
        await bot._ephemeral(interaction, "No active collection is running in this channel.", title="Nothing to Cancel")
        return
    if handle.task is not None and not handle.task.done():
        handle.task.cancel()
    await bot._ephemeral(
        interaction,
        f"Cancelling job `{handle.request.job_id}` — temporary media and ZIPs will be deleted.",
        title="🛑 Cancelling Collection",
        color=0xF59E0B,
    )
