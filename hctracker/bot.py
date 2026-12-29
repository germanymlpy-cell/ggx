"""Discord bot: slash commands, persistent alert buttons (Solvable / Scrap), tracker loop, web status."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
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
    quota_for_question,
)
from .config import Settings, TargetSpec, public_config_summary
from .hcaptcha import HCaptchaClient
from .hsw_worker import HswWorker
from .imghash import compress_reference
from .normalize import kind_label, type_short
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
from .views import (
    AlertActionsView,
    CollectDynamicButton,
    ModelSolveDynamicButton,
    SetupReviewView,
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


@dataclass
class JobHandle:
    request: CollectRequest
    channel_id: int
    progress_message: Any = None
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
    """Final status embed that replaces the plain-text progress message."""
    req = handle.request
    total = req.effective_total()
    n = len(artifacts.tasks)
    counts_txt = counts_line(artifacts.progress.get("counts") or {}) if n else "no tasks"
    zip_mb = sum(p.size_bytes for p in artifacts.parts) / (1024 * 1024)
    partial = n < total
    embed = discord.Embed(
        title="⚠️ Question collected — stopped early" if partial else "✅ Question collected",
        description=f"**{_clip(req.question, 350)}**",
        color=0xF59E0B if partial else 0x22C55E,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Tasks", value=_clip(f"{n}/{total}\n{counts_txt}", 1024), inline=True)
    embed.add_field(
        name="Archives",
        value=_clip(f"{len(artifacts.parts)} ZIP part(s) · {zip_mb:.1f} MB\n{len(artifacts.messages)} message(s)", 1024),
        inline=True,
    )
    embed.add_field(
        name="Run",
        value=_clip(
            f"{artifacts.progress.get('attempts', 0)} attempts · {artifacts.progress.get('elapsed', 0)}s\n"
            f"job `{artifacts.job_id}`",
            1024,
        ),
        inline=True,
    )
    embed.add_field(name="Cleanup", value="Temp media, ZIP parts and preview deleted.", inline=False)
    embed.set_footer(text="one question per ZIP set · result with preview and ZIPs posted below")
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


class HCTrackerBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.settings = settings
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
            collect_cmd, scrap_cmd, setup_cmd, status_cmd, newest_cmd, targets_cmd,
            subscribe_cmd, unsub_cmd, cancel_cmd,
        ):
            self.tree.add_command(cmd)
        self.tree.on_error = self._on_tree_error

        try:
            if s.discord_guild_id:
                guild = discord.Object(id=int(s.discord_guild_id))
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("synced %d slash command(s) to guild %s", len(synced), s.discord_guild_id)
            else:
                synced = await self.tree.sync()
                log.info("synced %d global slash command(s)", len(synced))
        except Exception as exc:
            log.exception("slash command sync failed: %s", exc)

    async def on_ready(self) -> None:
        log.info("logged in as %s (id=%s)", self.user, getattr(self.user, "id", None))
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
            kind = "video question" if item.is_video else "normal question"
            try:
                msg = await channel.send(
                    f"⏳ **Question {idx}/{total_items}** — **{_clip(item.question, 160)}**\n"
                    f"Collecting **{item.total} tasks** ({kind}) · each question gets its own ZIP set…"
                )
            except Exception as exc:
                log.warning("queue: could not post progress message for %r: %s", item.question[:60], exc)
                results.append({"question": item.question, "status": "failed", "tasks": 0, "total": item.total})
                continue
            handle = JobHandle(request=req, channel_id=channel.id, progress_message=msg)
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
            lines = [
                f"✅ **Question queue finished** — {done} delivered · {failed} failed · {cancelled} cancelled "
                f"(of {len(items)} question(s))"
            ]
            for r in results:
                mark = {"done": "✅", "cancelled": "🛑"}.get(r.get("status"), "❌")
                lines.append(
                    f"{mark} {_clip(r.get('question'), 110)} — {r.get('tasks', 0)}/{r.get('total', 0)} task(s)"
                )
            await self._safe_edit(overview_message, "\n".join(lines))
        except asyncio.CancelledError:
            await self._safe_edit(overview_message, "🛑 Question queue cancelled; temp files deleted.")

    # ── notifier / views ─────────────────────────────────────────────────
    async def _on_new_challenge(self, family: dict[str, Any], challenge: Any, result: Any = None) -> int:
        if self.notifier is None:
            return 0
        return await self.notifier.notify_new(self, family, challenge, result)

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

    async def _ephemeral(self, interaction: discord.Interaction, text: str) -> None:
        """Send an ephemeral message whether or not the interaction was acknowledged."""
        msg = _clip(text, 1900)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            log.debug("ephemeral reply failed", exc_info=True)

    async def _fail_thinking(self, interaction: discord.Interaction, text: str) -> None:
        """Ephemeral error after a 'thinking…' defer; removes the placeholder first."""
        if not interaction.response.is_done():
            await self._ephemeral(interaction, text)
            return
        try:
            await interaction.delete_original_response()
        except Exception:
            pass
        try:
            await interaction.followup.send(_clip(text, 1900), ephemeral=True)
        except Exception:
            log.debug("ephemeral followup failed", exc_info=True)

    def _is_action_authorized(self, interaction: discord.Interaction) -> bool:
        owner = self.settings.discord_owner_id.strip()
        if owner:
            return str(interaction.user.id) == owner
        if interaction.guild is None:
            return True
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_guild))

    async def _deny(self, interaction: discord.Interaction) -> None:
        msg = (
            "You are not authorized to use this bot. "
            "Set DISCORD_OWNER_ID to your Discord user ID (or, if unset, you need Manage Server permission)."
        )
        await self._ephemeral(interaction, msg)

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
                await self._safe_edit(progress_msg, progress_text(p))

        try:
            handle.status = "collecting"
            artifacts = await self.collector.collect(handle.request, progress_cb=on_progress)
            handle.progress = artifacts.progress
            handle.status = "uploading"
            await self._safe_edit(
                progress_msg,
                f"📤 Uploading {len(artifacts.tasks)} task(s) in {len(artifacts.parts)} ZIP part(s) "
                f"({len(artifacts.messages)} message(s))…",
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
            await self._safe_edit(progress_msg, "🛑 Collection cancelled; temp files deleted.")
            raise
        except Exception as exc:
            handle.status = "failed"
            log.exception("collection job %s failed", handle.request.job_id)
            if artifacts is not None:
                artifacts.cleanup()
            await self._safe_edit(progress_msg, f"❌ Collection failed: {type(exc).__name__}: {_clip(exc, 400)}")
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
    def _setup_summary_text(self, session: SetupSession) -> str:
        lines = ["✅ **Review session complete** — decisions saved to the database."]
        for i, (sample, dec) in enumerate(zip(session.samples, session.decisions), 1):
            lines.append(
                f"{i}. {decision_label(dec)}\n   {_clip(sample.question, 90)} · `{sample.variant_key}` · {sample.variant_descriptor}"
            )
        lines.append("")
        lines.append(
            f"Policy `{self.settings.solvable_policy}`: variants marked “solvable” are skipped by policy-bound jobs; "
            "the **Scrap** button, `/collect` and `/scrap` collect them only with `force:true`."
        )
        lines.append(
            "Variants marked “cannot solve” and all unreviewed / new variants keep being collected. "
            "New structural variants of a solved question are never auto-skipped — run `/setup` again to review them."
        )
        lines.append(f"_scrape:_ {session.scrape_summary}")
        return _clip("\n".join(lines), 1950)

    async def _send_setup_card(self, session: SetupSession, send: Any) -> None:
        if session.index >= len(session.samples):
            text = self._setup_summary_text(session)
            self.setup_sessions.pop(session.id, None)
            await send(content=text, ephemeral=True)
            return
        sample = session.samples[session.index]
        file = discord.File(
            io.BytesIO(sample.preview), filename=f"setup_{session.index + 1}_{sample.variant_key}.jpg"
        )
        await send(
            content=sample.card_content(session.index, len(session.samples)),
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
            await interaction.response.send_message("Storage is still starting; try again shortly.", ephemeral=True)
            return
        session = self.setup_sessions.get(session_id)
        if session is None:
            await interaction.response.send_message(
                "This review session expired. Run `/setup` again to get fresh cards.", ephemeral=True
            )
            return
        if index != session.index or index >= len(session.samples):
            await interaction.response.send_message("This review card was already answered.", ephemeral=True)
            return
        sample = session.samples[index]
        if decision is not None:
            try:
                family = await self.storage.set_variant_solvable(
                    sample.family_id, sample.variant_key, decision, str(interaction.user.id)
                )
            except Exception as exc:
                log.exception("saving setup decision failed: %s", exc)
                await interaction.response.send_message(
                    f"Could not save the decision: {type(exc).__name__}: {_clip(exc, 200)}", ephemeral=True
                )
                return
            if family is None:
                await interaction.response.send_message(
                    "That challenge family is no longer in the database.", ephemeral=True
                )
                return
            sample.variant_solvable = decision
            sample.family_state = family_review_state(family)
            sample.reviewed_count = sum(1 for st in variant_review_states(family).values() if st is not None)
            sample.variant_count = len(family_variants(family))
        session.decisions.append(decision)
        # Advance before awaiting anything so a double-click on the same card cannot
        # record a second decision while the edit is in flight.
        session.index += 1
        saved_line = f"\n\n**Saved:** {decision_label(decision)} — <@{interaction.user.id}>"
        content = _clip(sample.card_content(index, len(session.samples)) + saved_line, 1950)
        try:
            await interaction.response.edit_message(
                content=content, view=SetupReviewView(self, session.id, index, disabled=True)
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

    async def _on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        log.exception("slash command error: %s", error)
        msg = f"Command failed: {type(error).__name__}: {_clip(error, 300)}"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            pass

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
                    snap["storage"] = await self.storage.stats()
                except Exception as exc:
                    snap["storage"] = {"error": str(exc)}
            else:
                snap["storage"] = {"backend": "not ready"}
            snap["subscriptions"] = []
            if self.storage is not None:
                try:
                    snap["subscriptions"] = await self.storage.list_subscriptions()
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
        last = tracker.get("last_cycle") or {}
        last_cycle_txt = "not run yet"
        if last:
            last_cycle_txt = (
                f"attempts {last.get('attempts', 0)} · challenges {last.get('challenges', 0)} · "
                f"new {last.get('new', 0)} · new variants {last.get('new_variants', 0)} · alerts {last.get('alerts_sent', 0)} · "
                f"rate-limited {last.get('rate_limited', 0)} · errors {last.get('errors', 0)}"
            )
        tracker_val = (
            f"running: **{tracker.get('running')}** · cycles: {tracker.get('cycles', 0)} · "
            f"every {s.tracker_interval_seconds}s × {s.tracker_samples_per_target} samples/target\n"
            f"last cycle: {last_cycle_txt} ({_ts(tracker.get('last_cycle_finished'))})\n"
            f"new families so far: {tracker.get('total_new', 0)} · observations: {tracker.get('total_observations', 0)}"
        )
        if tracker.get("last_error"):
            tracker_val += f"\nlast error: `{_clip(tracker['last_error'], 250)}`"

        storage_val = (
            f"backend: **{st.get('backend', 'n/a')}** · catalog v{st.get('catalog_version', '?')}\n"
            f"families total {st.get('families_total', 0)} · new **{st.get('families_new', 0)}** · "
            f"baseline {st.get('families_baseline', 0)}\n"
            f"variants {st.get('variants_reviewed', 0)}/{st.get('variants_total', 0)} reviewed · "
            f"pending families **{st.get('review_pending', 0)}** (unreviewed {st.get('review_unreviewed', 0)}, "
            f"needs_review {st.get('review_needs_review', 0)})\n"
            f"model-solvable {st.get('review_solvable', 0)} (skipped) · non-solvable {st.get('review_unsolvable', 0)} · "
            f"mixed {st.get('review_mixed', 0)} · subscribers {st.get('subscriptions', 0)}"
        )

        active = coll.get("active_jobs") or []
        if active:
            job_lines = []
            for j in active:
                job_lines.append(
                    f"`{j['job_id']}` {j['status']} {j['accepted']}/{j['total']} "
                    f"(attempts {j['attempts']}, {_fmt_duration(j['elapsed'])})"
                )
            coll_val = "active jobs:\n" + "\n".join(job_lines)
        elif coll.get("last_progress"):
            lp = coll["last_progress"]
            coll_val = (
                f"no active job · last job `{lp.get('job_id')}` {lp.get('phase')} "
                f"{lp.get('accepted', 0)}/{lp.get('total', 0)} · {lp.get('parts', 0)} ZIP part(s)"
            )
        else:
            coll_val = "no active job yet"
        coll_val += (
            f"\nupload limit {s.discord_upload_limit_mb:g} MB/part · max {s.discord_max_zip_parts} parts · "
            f"solvable policy **{s.solvable_policy}**\n"
            f"auto start queue **{s.auto_collect_on_start}** — new/unreviewed questions only, one ZIP set each "
            f"({s.auto_collect_total} tasks normal / {s.collect_video_default} tasks video)"
        )

        hsw_val = (
            f"api version `{snap['hcaptcha'].get('version') or '?'}` · "
            f"{hsw.get('workers', 1)} thread(s) `{hsw.get('launch_mode') or '?'}` · solves {hsw.get('solves', 0)} · "
            f"errors {hsw.get('solve_errors', 0)} · restarts {hsw.get('restarts', 0)} · "
            f"last solve {hsw.get('last_solve_seconds', 0)}s · video frames {hsw.get('video_frames', 0)}"
        )
        if hsw.get("init_error") or hsw.get("last_error"):
            hsw_val += f"\nlast error: `{_clip(hsw.get('last_error') or hsw.get('init_error'), 220)}`"

        enabled = sum(1 for t in snap["targets"] if t["enabled"])
        targets_val = f"{enabled}/{len(snap['targets'])} targets enabled · use `/targets` for details"
        last_err = f"\nlast target error: `{_clip(tracker.get('last_error'), 300)}`" if tracker.get("last_error") else ""

        embed = discord.Embed(
            title="hCaptcha tracker status",
            description=f"Uptime {_fmt_duration(snap['uptime_seconds'])} · gateway latency "
            f"{snap['bot'].get('latency_ms')} ms · hCaptcha version `{snap['hcaptcha'].get('version') or '?'}`",
            color=0x0EA5E9,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Tracker", value=_clip(tracker_val, 1024), inline=False)
        embed.add_field(name="Storage & families", value=_clip(storage_val, 1024), inline=False)
        embed.add_field(name="Collector", value=_clip(coll_val, 1024), inline=False)
        embed.add_field(name="HSW worker", value=_clip(hsw_val, 1024), inline=False)
        embed.add_field(name="Targets", value=_clip(targets_val + last_err, 1024), inline=False)
        return embed

    async def build_targets_embed(self) -> discord.Embed:
        s = self.settings
        snap = await self.get_status_snapshot(quick=True)
        embed = discord.Embed(
            title="hCaptcha targets",
            description=(
                f"{sum(1 for t in snap['targets'] if t['enabled'])}/{len(snap['targets'])} enabled · "
                f"tracker samples {s.tracker_samples_per_target} per target every {s.tracker_interval_seconds}s"
            ),
            color=0x0EA5E9,
        )
        for t in snap["targets"][:20]:
            status = "enabled" if t["enabled"] else "disabled"
            cd = f" · cooldown {t['cooldown_remaining']}s" if t.get("cooldown_remaining") else ""
            value = (
                f"`{t['sitekey']}` · host `{t['host']}` · **{status}**{cd}\n"
                f"label: {t['label'] or '(none)'} · attempts {t['attempts']} · challenges {t['challenges']} · "
                f"autopass {t['autopass']} · 429s {t['rate_limited']} · errors {t['errors']}"
            )
            if t.get("last_error"):
                value += f"\nlast error: `{_clip(t['last_error'], 140)}`"
            if t.get("note"):
                value += f"\nnote: {_clip(t['note'], 180)}"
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
        lines = [
            f"📋 **Queued {len(items)} new/unreviewed question(s)** — each question is collected separately "
            f"(own ZIP set, own info.json):"
        ]
        for i, it in enumerate(items[:15], 1):
            lines.append(
                f"{i}. {_clip(it.question, 120)} — {it.total} tasks · {'video' if it.is_video else 'normal'} · {it.state}"
            )
        if len(items) > 15:
            lines.append(f"… +{len(items) - 15} more")
        lines.append("Collection runs sequentially; progress for each question appears below.")
        try:
            await interaction.edit_original_response(content=_clip("\n".join(lines), 1950))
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
        await interaction.response.send_message("Bot is still starting; try again shortly.", ephemeral=True)
        return
    want = 6 if samples is None else int(samples)
    if want < 1 or want > 10:
        await interaction.response.send_message("samples must be between 1 and 10.", ephemeral=True)
        return
    q = (question or "").strip() or None
    if q and len(q) > 300:
        await interaction.response.send_message("question is too long (max 300 chars).", ephemeral=True)
        return
    sk = (sitekey or "").strip() or None
    if sk:
        target = next((t for t in bot.settings.targets if t.sitekey == sk), None)
        if target is None:
            await interaction.response.send_message("Unknown sitekey. See `/targets`.", ephemeral=True)
            return
        if not target.enabled:
            await interaction.response.send_message(
                "That sitekey is disabled in TARGETS. Enable it first or omit `sitekey` to review all enabled targets.",
                ephemeral=True,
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
            f"Setup sampling failed: {type(exc).__name__}: {_clip(exc, 300)}", ephemeral=True
        )
        return
    if not result.samples:
        await interaction.followup.send(
            _clip(
                "No review samples found. Nothing pending was scraped (or all sampled variants already have decisions).\n"
                + result.summary_text()
                + "\nTry raising SETUP_MAX_ATTEMPTS / SETUP_TIME_LIMIT_SECONDS, another sitekey, `include_reviewed:true`, "
                "or check `/targets` for cooldowns/autopass.",
                1900,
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
        await interaction.response.send_message("Storage is still starting.", ephemeral=True)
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
            msg += "\nPass `include_baseline: True` to list the seeded catalog."
        await interaction.followup.send(msg, ephemeral=True)
        return
    lines = []
    for i, fam in enumerate(families, 1):
        sources = fam.get("sources") or []
        src_bits = []
        for src in sources[:2]:
            if src.get("sitekey") == "baseline":
                continue
            src_bits.append(f"`{src.get('sitekey')}`")
        src_txt = ", ".join(src_bits) if src_bits else "baseline catalog"
        flag = " · baseline" if fam.get("is_baseline") else ""
        state = family_review_state(fam)
        state_icon = {
            "unreviewed": "🆕 unreviewed",
            "needs_review": "⚠️ needs review",
            "solvable": "✅ model-solvable (skipped)",
            "unsolvable": "❌ non-solvable (collected)",
            "mixed": "🔀 mixed variants",
        }.get(state, state)
        variants = family_variants(fam)
        reviewed = sum(1 for st in variant_review_states(fam).values() if st is not None)
        v_txt = f" · variants {reviewed}/{len(variants)}" if variants else ""
        lines.append(
            f"**{i}. {_clip(fam.get('display_text'), 160)}**\n"
            f"`{type_short(fam.get('request_type'), bool(fam.get('is_video')))}` · "
            f"{kind_label(fam.get('kind', ''))} · captured from {src_txt} · "
            f"first seen {_ts(fam.get('first_seen_at'))} · seen {fam.get('seen_count', 1)}×{flag}\n"
            f"{state_icon}{v_txt}"
        )
    embed = discord.Embed(
        title="Newest challenge families" + (" (incl. baseline)" if include_baseline else ""),
        description=_clip("\n\n".join(lines), 4096),
        color=0x0EA5E9,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"new {stats.get('families_new', 0)} · baseline {stats.get('families_baseline', 0)} · total {stats.get('families_total', 0)}")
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
        await bot._ephemeral(interaction, "Storage is still starting.")
        return
    await bot._defer_ephemeral(interaction)
    cid = str(interaction.channel.id)
    gid = str(interaction.guild.id) if interaction.guild else None
    try:
        await bot.storage.add_subscription(cid, gid, str(interaction.user.id))
    except Exception as exc:
        log.exception("subscribe failed")
        await bot._ephemeral(interaction, f"Could not subscribe: {type(exc).__name__}: {_clip(exc, 200)}")
        return
    already = cid == str(bot.settings.discord_channel_id or "")
    msg = f"✅ This channel (`{cid}`) is subscribed to new-challenge alerts."
    if already:
        msg += "\nIt is also the default `DISCORD_CHANNEL_ID`, so alerts already went here."
    msg += (
        "\nNew alerts are sent as embeds with a preview image and two buttons: "
        "**Solvable** (mark model-solvable, nothing scraped) and **Scrap** "
        "(collect now: 60 tasks, or 10 for video questions)."
    )
    await bot._ephemeral(interaction, msg)


@app_commands.command(name="unsubscribe", description="Unsubscribe this channel from new-challenge alerts")
async def unsub_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    if bot.storage is None or interaction.channel is None:
        await bot._ephemeral(interaction, "Storage is still starting.")
        return
    await bot._defer_ephemeral(interaction)
    cid = str(interaction.channel.id)
    try:
        removed = await bot.storage.remove_subscription(cid)
    except Exception as exc:
        log.exception("unsubscribe failed")
        await bot._ephemeral(interaction, f"Could not unsubscribe: {type(exc).__name__}: {_clip(exc, 200)}")
        return
    msg = "✅ Removed this channel from alerts." if removed else "This channel was not subscribed."
    if cid == str(bot.settings.discord_channel_id or ""):
        msg += "\nNote: it is still the default `DISCORD_CHANNEL_ID` from the environment, so alerts will keep going here."
    await bot._ephemeral(interaction, msg)


@app_commands.command(name="cancel", description="Cancel the active collection in this channel")
async def cancel_cmd(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    if not bot._is_action_authorized(interaction):
        await bot._deny(interaction)
        return
    channel = interaction.channel
    if channel is None:
        await interaction.response.send_message("This channel is not available.", ephemeral=True)
        return
    handle = bot.active_jobs.get(channel.id)
    if handle is None:
        await interaction.response.send_message("No active collection in this channel.", ephemeral=True)
        return
    if handle.task is not None and not handle.task.done():
        handle.task.cancel()
    await interaction.response.send_message(
        f"🛑 Cancelling job `{handle.request.job_id}` — temp files will be deleted.", ephemeral=True
    )
