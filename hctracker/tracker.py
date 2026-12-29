"""Polling loop that detects challenge families not seen before."""

from __future__ import annotations

import asyncio
import copy
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .config import Settings, TargetSpec
from .hcaptcha import HCaptchaClient
from .models import Challenge, FetchResult
from .normalize import is_allowed_type
from .storage import BaseStorage
from .terminal import emit_question, emit_terminal

log = logging.getLogger("hctracker.tracker")


@dataclass
class TrackerState:
    enabled: bool = True
    running: bool = False
    paused: bool = False
    started_at: float | None = None
    last_cycle_started: float | None = None
    last_cycle_finished: float | None = None
    cycles: int = 0
    last_error: str | None = None
    last_error_at: float | None = None
    last_cycle: dict[str, Any] = field(default_factory=dict)
    total_observations: int = 0
    total_new: int = 0

    def as_dict(self) -> dict[str, Any]:
        d = {
            "enabled": self.enabled,
            "running": self.running,
            "paused": self.paused,
            "started_at": self.started_at,
            "last_cycle_started": self.last_cycle_started,
            "last_cycle_finished": self.last_cycle_finished,
            "cycles": self.cycles,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "last_cycle": copy.deepcopy(self.last_cycle),
            "total_observations": self.total_observations,
            "total_new": self.total_new,
        }
        return d


class Tracker:
    def __init__(
        self,
        settings: Settings,
        storage: BaseStorage,
        client: HCaptchaClient,
        on_new: Callable[[dict[str, Any], Challenge], Awaitable[Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.client = client
        self.on_new = on_new
        self.state = TrackerState(enabled=bool(settings.tracker_enabled))
        self._paused = False
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._wake_event = asyncio.Event()

    def pause(self) -> None:
        """Pause new tracker cycles (e.g. during active /review mode)."""
        if not self._paused:
            self._paused = True
            self.state.paused = True
            self._resume_event.clear()
            log.info("tracker paused for review mode")
            emit_terminal("tracker", "PAUS", "Tracker paused for /review mode")

    def resume(self, *, run_now: bool = False) -> None:
        """Resume tracker polling for new challenges."""
        was_paused = self._paused
        self._paused = False
        self.state.paused = False
        self._resume_event.set()
        if run_now:
            self._wake_event.set()
        if was_paused:
            log.info("tracker resumed (finding new challenges)")
            emit_terminal("tracker", "POLL", "Tracker resumed — polling for new challenges")

    async def _wait_unpaused(self, stop_event: asyncio.Event) -> bool:
        """Block while paused; return True if stop was requested."""
        while self._paused and not stop_event.is_set():
            stop_task = asyncio.create_task(stop_event.wait())
            res_task = asyncio.create_task(self._resume_event.wait())
            try:
                await asyncio.wait(
                    {stop_task, res_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (stop_task, res_task):
                    if not t.done():
                        t.cancel()
        return stop_event.is_set()

    async def _sleep(self, stop_event: asyncio.Event, seconds: float) -> bool:
        """Sleep up to `seconds`; return True if stop was requested, False on timeout/wake."""
        if seconds <= 0:
            return stop_event.is_set()
        self._wake_event.clear()
        stop_task = asyncio.create_task(stop_event.wait())
        wake_task = asyncio.create_task(self._wake_event.wait())
        try:
            done, _ = await asyncio.wait(
                {stop_task, wake_task},
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done or stop_event.is_set():
                return True
            return False
        finally:
            for t in (stop_task, wake_task):
                if not t.done():
                    t.cancel()

    def trigger_now(self) -> None:
        """Wake a sleeping tracker loop so the next cycle starts immediately."""
        self._wake_event.set()

    async def run(self, stop_event: asyncio.Event, *, immediate: bool = False) -> None:
        self.state.enabled = True
        self.state.running = True
        self.state.paused = self._paused
        self.state.started_at = time.time()
        try:
            if self.settings.seed_baseline:
                try:
                    res = await self.storage.seed_baseline()
                    log.info("baseline catalog: %s", res)
                    emit_terminal(
                        "tracker",
                        "BASE",
                        f"Baseline catalog v{res.get('catalog_version', '?')} ({res.get('families', 0)} families)",
                    )
                except Exception as exc:
                    log.exception("baseline seeding failed: %s", exc)
                    self.state.last_error = f"baseline seeding failed: {exc}"
                    self.state.last_error_at = time.time()
            else:
                log.info("SEED_BASELINE=false; every allowed prompt seen will alert")

            if not immediate:
                if await self._sleep(stop_event, float(self.settings.tracker_startup_delay_seconds)):
                    return
            while not stop_event.is_set():
                if await self._wait_unpaused(stop_event):
                    break
                if stop_event.is_set():
                    break
                try:
                    await self.run_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.exception("tracker cycle failed: %s", exc)
                    self.state.last_error = f"{type(exc).__name__}: {exc}"
                    self.state.last_error_at = time.time()
                if await self._sleep(stop_event, float(self.settings.tracker_interval_seconds)):
                    break
        finally:
            self.state.running = False

    async def run_cycle(self) -> dict[str, Any]:
        targets: list[TargetSpec] = [t for t in self.settings.targets if t.enabled]
        self.state.last_cycle_started = time.time()
        t0 = time.monotonic()
        if not targets:
            self.state.last_error = "no enabled targets"
            self.state.last_error_at = time.time()
            self.state.last_cycle = {"attempts": 0, "note": "no enabled targets"}
            self.state.last_cycle_finished = time.time()
            return self.state.last_cycle

        jobs: list[TargetSpec] = []
        samples = max(1, int(self.settings.tracker_samples_per_target))
        for target in targets:
            if self.client.cooldown_remaining(target.sitekey) > 0:
                continue
            jobs.extend([target] * samples)
        if not jobs:
            # Every target is in rate-limit cooldown; skip this cycle without hammering.
            self.state.last_cycle = {"attempts": 0, "skipped": "all targets in cooldown"}
            self.state.last_cycle_finished = time.time()
            return self.state.last_cycle
        random.shuffle(jobs)
        emit_terminal(
            "tracker",
            "POLL",
            f"Cycle #{self.state.cycles + 1} started ({len(targets)} target(s) x {samples})",
        )

        sem = asyncio.Semaphore(max(1, min(3, int(self.settings.tracker_samples_per_target) * len(targets))))
        stats: dict[str, Any] = {
            "attempts": 0,
            "challenges": 0,
            "ignored_type": 0,
            "autopass": 0,
            "no_challenge": 0,
            "rate_limited": 0,
            "errors": 0,
            "new": 0,
            "new_variants": 0,
            "alerts_sent": 0,
            "targets": {},
        }
        new_items: list[tuple[dict[str, Any], Challenge, Any]] = []

        async def one(target: TargetSpec) -> None:
            async with sem:
                try:
                    res: FetchResult = await self.client.fetch_async(target)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    stats["errors"] += 1
                    self.state.last_error = f"{target.sitekey}: {exc}"
                    self.state.last_error_at = time.time()
                    return
            stats["attempts"] += 1
            tinfo = stats["targets"].setdefault(
                target.sitekey,
                {"label": target.label, "host": target.host, "challenges": 0, "new": 0, "errors": 0, "autopass": 0, "rate_limited": 0},
            )
            if res.status == "challenge" and res.challenge is not None:
                challenge = res.challenge
                stats["challenges"] += 1
                tinfo["challenges"] += 1
                if not is_allowed_type(challenge.request_type):
                    stats["ignored_type"] += 1
                    emit_question(
                        "tracker_q",
                        "IGN",
                        challenge.request_type,
                        challenge.is_video,
                        target.label or target.host,
                        challenge.question,
                        note="ignored",
                    )
                    return
                try:
                    proc = await self.storage.process_challenge(challenge)
                    family = proc.family
                    is_new = proc.is_new
                    await self.storage.record_observation(challenge, family["id"], is_new)
                except Exception as exc:
                    log.exception("failed to persist challenge: %s", exc)
                    stats["errors"] += 1
                    self.state.last_error = f"storage: {exc}"
                    self.state.last_error_at = time.time()
                    emit_terminal("error", "ERR", f"Tracker storage failed: {str(exc)[:100]}")
                    return
                self.state.total_observations += 1
                q_display = str(family.get("display_text") or challenge.question)
                src_label = target.label or target.host
                if is_new:
                    stats["new"] += 1
                    tinfo["new"] += 1
                    self.state.total_new += 1
                    log.info(
                        "NEW challenge family [%s] %s (sitekey %s, host %s, variant %s: %s)",
                        challenge.kind, family.get("display_text"), target.sitekey, target.host,
                        proc.variant_key, proc.variant_descriptor,
                    )
                    emit_question(
                        "tracker_q",
                        "NEW",
                        challenge.request_type,
                        challenge.is_video,
                        src_label,
                        q_display,
                        note=proc.variant_key,
                    )
                    new_items.append((family, challenge, proc))
                elif proc.is_new_variant:
                    stats["new_variants"] += 1
                    log.info(
                        "NEW VARIANT of family %s (%s): %s [%s] (sitekey %s, host %s)",
                        family.get("display_text"), family.get("id"), proc.variant_key,
                        proc.variant_descriptor, target.sitekey, target.host,
                    )
                    emit_question(
                        "tracker_q",
                        "VAR",
                        challenge.request_type,
                        challenge.is_video,
                        src_label,
                        q_display,
                        note=proc.variant_key,
                    )
                    new_items.append((family, challenge, proc))
                else:
                    emit_question(
                        "tracker_q",
                        "Q",
                        challenge.request_type,
                        challenge.is_video,
                        src_label,
                        q_display,
                        note="known",
                    )
            elif res.status == "autopass":
                stats["autopass"] += 1
                tinfo["autopass"] += 1
            elif res.status == "no_challenge":
                stats["no_challenge"] += 1
            elif res.status == "rate_limited":
                stats["rate_limited"] += 1
                tinfo["rate_limited"] += 1
            else:
                stats["errors"] += 1
                tinfo["errors"] += 1
                self.state.last_error = f"{target.sitekey}: {res.status} {res.error or ''}".strip()
                self.state.last_error_at = time.time()

        await asyncio.gather(*[one(t) for t in jobs])

        notifier_error = False
        for family, challenge, proc in new_items:
            if self.on_new is None:
                continue
            try:
                sent = await self.on_new(family, challenge, proc)
                if isinstance(sent, int):
                    stats["alerts_sent"] += sent
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                notifier_error = True
                log.exception("new-challenge notifier failed: %s", exc)
                self.state.last_error = f"notifier: {exc}"
                self.state.last_error_at = time.time()

        if stats["errors"] == 0 and not notifier_error:
            self.state.last_error = None
            self.state.last_error_at = None
        stats["duration_seconds"] = round(time.monotonic() - t0, 2)
        self.state.cycles += 1
        self.state.last_cycle = stats
        self.state.last_cycle_finished = time.time()
        log.info(
            "tracker cycle %d: %d attempts, %d challenges, %d new, %d new variants, %d alerts, %d rate-limited, %d errors in %.1fs",
            self.state.cycles, stats["attempts"], stats["challenges"], stats["new"], stats["new_variants"],
            stats["alerts_sent"], stats["rate_limited"], stats["errors"], stats["duration_seconds"],
        )
        emit_terminal(
            "tracker",
            "POLL",
            (
                f"Cycle #{self.state.cycles} done: {stats['challenges']}/{stats['attempts']} ok · "
                f"{stats['new']} new · {stats['new_variants']} var · {stats['alerts_sent']} alerts · "
                f"{stats['rate_limited']} 429 · {stats['errors']} err ({stats['duration_seconds']}s)"
            ),
            collapse=False,
        )
        return stats
