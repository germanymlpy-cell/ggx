"""`/setup` review sampler: scrape fresh challenges of every format, render a
temporary preview for each distinct question+variant, and return cards that the
Discord UI turns into "model can solve / cannot solve" decisions.

Previews live only in memory for the duration of the review session (and the
temporary download directory is deleted immediately after rendering).
"""

from __future__ import annotations

import asyncio
import logging
import random
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .collector import QuestionMatcher
from .config import Settings, TargetSpec
from .hcaptcha import HCaptchaClient
from .hsw_worker import HswWorker
from .media import MediaDownloader
from .models import Challenge
from .normalize import is_allowed_type, kind_label, type_display, type_short
from .preview import Tile, compose_task_image, make_contact_sheet
from .storage import (
    BaseStorage,
    family_review_state,
    family_variants,
    variant_review_states,
)
from .terminal import emit_question
from .variants import VariantInfo, build_variant

log = logging.getLogger("hctracker.review")


@dataclass
class ReviewSample:
    family_id: str
    variant_key: str
    variant_descriptor: str
    question: str
    request_type: str
    is_video: bool
    kind: str
    sitekey: str
    host: str
    target_label: str
    preview: bytes
    variant_solvable: bool | None
    family_state: str
    variant_count: int
    reviewed_count: int
    family_seen_count: int = 1
    variant_seen_count: int = 1
    is_baseline: bool = False
    tasks_in_sample: int = 0
    captured_at: float = field(default_factory=time.time)

    def card_content(self, index: int, total: int, sample_no: int | None = None) -> str:
        state_txt = {
            None: "unreviewed",
            True: "already marked: model can solve",
            False: "already marked: model cannot solve",
        }[self.variant_solvable]
        lines = [
            f"🧪 **Review {sample_no or (index + 1)}/{total}** — {self.question[:180]}",
            f"type: {type_short(self.request_type, self.is_video)} ({kind_label(self.kind)})  •  captured from `{self.sitekey}` ({self.host})",
            f"variant: `{self.variant_key}` · {self.variant_descriptor}",
            f"status: {state_txt}  •  question variants reviewed: {self.reviewed_count}/{self.variant_count}  •  family state: {self.family_state}",
            "",
            "Can the model solve **this question with this format**?",
            "• **Model can solve** → this variant stops being scraped (policy `skip_solvable`).",
            "• **Model cannot solve** → it keeps being scraped.",
            "• New structural variants that appear later are never auto-skipped; they get their own review.",
        ]
        return "\n".join(lines)[:1950]

    def card_embed(
        self,
        index: int,
        total: int,
        *,
        attachment_name: str | None = None,
        saved_text: str | None = None,
        color: int | None = None,
    ):
        import discord

        state_txt = {
            None: "🆕 Unreviewed",
            True: "✅ Model can solve",
            False: "❌ Model cannot solve",
        }[self.variant_solvable]
        embed_color = color if color is not None else (
            0x22C55E if self.variant_solvable is True
            else 0xEF4444 if self.variant_solvable is False
            else 0x6366F1
        )
        embed = discord.Embed(
            title=self.question[:256],
            description="Can your solver model solve **this question and structural variant**?",
            color=embed_color,
        )
        embed.set_author(name=f"🧪 Solvability Review · Card {index + 1}/{total}")
        embed.add_field(
            name="Type & Source",
            value=(
                f"{type_display(self.request_type, self.is_video)} (`{self.request_type}`)\n"
                f"{self.target_label or self.host} · `{self.sitekey}`"
            )[:1024],
            inline=True,
        )
        embed.add_field(
            name="Review State",
            value=(
                f"{state_txt}\n"
                f"Variants reviewed: **{self.reviewed_count}/{self.variant_count}** · `{self.family_state}`"
            )[:1024],
            inline=True,
        )
        embed.add_field(
            name="Variant",
            value=f"`{self.variant_key}` — {self.variant_descriptor}"[:1024],
            inline=False,
        )
        if saved_text:
            embed.add_field(name="Decision Saved", value=saved_text[:1024], inline=False)
        else:
            embed.add_field(
                name="Policy Impact",
                value="✅ **Model can solve** skips this variant (`skip_solvable`) · ❌ **Cannot solve** keeps scraping it",
                inline=False,
            )
        if attachment_name:
            embed.set_image(url=f"attachment://{attachment_name}")
        embed.set_footer(text="New structural variants get their own review automatically")
        return embed

    def review_embed(
        self,
        index: int,
        *,
        solvable_count: int = 0,
        scrap_count: int = 0,
        buffered_ahead: int = 0,
        attachment_name: str | None = None,
    ):
        """Professional continuous /review card embed with Solvable / Scrap / Stop Review."""
        import discord

        kind_emoji = {"drag_drop": "🧩", "video": "🎬", "area_select": "🎯"}.get(self.kind, "🔍")
        current_state = {
            None: "🆕 Unreviewed",
            True: "✅ Previously Solvable",
            False: "📥 Previously Scrap",
        }[self.variant_solvable]
        source_lbl = self.target_label or self.host
        embed = discord.Embed(
            title=self.question[:256],
            description=(
                f"{kind_emoji} **{type_display(self.request_type, self.is_video)}** (`{self.request_type}`)\n"
                f"Source: **{source_lbl}** (`{self.host}`)"
            )[:2048],
            color=0x6366F1,
        )
        embed.set_author(name=f"⚡ Review Mode · Card #{index + 1} · Tracker Paused")
        embed.add_field(
            name="Structural Variant",
            value=f"`{self.variant_key}`\n{self.variant_descriptor}"[:1024],
            inline=True,
        )
        embed.add_field(
            name="DB & Session Tally",
            value=(
                f"Status: {current_state} · {self.tasks_in_sample} task(s)\n"
                f"Saved: **✅ {solvable_count} Solvable** · **📥 {scrap_count} Scrap**"
            )[:1024],
            inline=True,
        )
        if attachment_name:
            embed.set_image(url=f"attachment://{attachment_name}")
        buf_txt = f"{buffered_ahead} queued ahead · " if buffered_ahead > 0 else ""
        embed.set_footer(
            text=f"{buf_txt}Sitekey {self.sitekey} · Click ✅ Solvable, 📥 Scrap, or ⏹️ Stop Review"
        )
        return embed


@dataclass
class ReviewScrapeResult:
    samples: list[ReviewSample] = field(default_factory=list)
    attempts: int = 0
    challenges: int = 0
    ignored_type: int = 0
    skipped_question: int = 0
    skipped_reviewed: int = 0
    duplicates: int = 0
    download_failed: int = 0
    autopass: int = 0
    no_challenge: int = 0
    rate_limited: int = 0
    errors: int = 0
    elapsed: float = 0.0
    targets: list[str] = field(default_factory=list)

    def summary_text(self) -> str:
        return (
            f"samples {len(self.samples)} · attempts {self.attempts} · challenges {self.challenges} · "
            f"duplicates {self.duplicates} · already reviewed {self.skipped_reviewed} · "
            f"skipped question {self.skipped_question} · ignored type {self.ignored_type} · "
            f"autopass {self.autopass} · no-challenge {self.no_challenge} · rate-limited {self.rate_limited} · "
            f"errors {self.errors} · download failed {self.download_failed} · {self.elapsed:.0f}s"
        )


async def _render_preview(
    settings: Settings, hsw: HswWorker | None, challenge: Challenge, variant: VariantInfo
) -> tuple[bytes, int]:
    """Download media to a temp dir, render a compact contact sheet, delete temp dir."""
    temp_dir = settings.tmp_dir / "setup" / uuid.uuid4().hex[:12]
    temp_dir.mkdir(parents=True, exist_ok=True)
    tiles: list[Tile] = []
    try:
        async with MediaDownloader(settings) as downloader:
            downloaded = await downloader.download_challenge(
                challenge, temp_dir, include_examples=False
            )
        for i, entry in enumerate(downloaded.tasks[:2]):
            image = None
            bg_file = entry.get("bg_file", "")
            if challenge.is_video and hsw is not None:
                try:
                    video_bytes = (temp_dir / bg_file).read_bytes()
                    if len(video_bytes) <= 4_500_000:
                        frame = await asyncio.to_thread(hsw.extract_video_frame, video_bytes, 0.35)
                        if frame:
                            image = frame
                except Exception as exc:
                    log.debug("setup preview video frame failed: %s", exc)
            elif bg_file and not bg_file.endswith((".webm", ".mp4")):
                image = compose_task_image(temp_dir, entry)
            tiles.append(
                Tile(image=image, badge=kind_label(challenge.kind).upper(), label=f"Task {entry.get('task_index', i) + 1}")
            )
        tasks_in_sample = len(downloaded.tasks)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    header = [
        challenge.question,
        f"{type_display(challenge.request_type, challenge.is_video)}  ·  "
        f"{challenge.target_label or challenge.host}  ·  {variant.descriptor}",
    ]
    try:
        preview = await asyncio.to_thread(
            make_contact_sheet, header, tiles, cols=2, tile_height=360, max_tiles=2
        )
    except Exception as exc:
        log.warning("setup preview render failed (%s); using header card", exc)
        preview = await asyncio.to_thread(make_contact_sheet, header, [], cols=2)
    return preview, tasks_in_sample


async def scrape_review_samples(
    settings: Settings,
    client: HCaptchaClient,
    storage: BaseStorage,
    hsw: HswWorker | None,
    *,
    samples: int = 6,
    question: str | None = None,
    sitekey: str | None = None,
    include_reviewed: bool = False,
    time_limit: float | None = None,
    max_attempts: int | None = None,
    on_sample: Callable[[ReviewSample], Awaitable[None] | None] | None = None,
    continuous: bool = False,
    stop_event: asyncio.Event | None = None,
    wait_for_slot: Callable[[], Awaitable[None]] | None = None,
    max_idle_attempts: int = 60,
) -> ReviewScrapeResult:
    """Scrape distinct question+format variants across targets for review.

    When `continuous=True`, keeps rotating across all enabled sitekeys until
    `stop_event` is set (or `max_idle_attempts` consecutive attempts yield no
    unreviewed challenges), throttling via `wait_for_slot` when buffered ahead.
    """
    result = ReviewScrapeResult()
    started = time.monotonic()
    limit_s = float(time_limit or settings.setup_time_limit_seconds)
    limit_attempts = int(max_attempts or settings.setup_max_attempts)
    want = max(1, min(int(samples), 25))

    if sitekey:
        targets = [t for t in settings.targets if t.sitekey == sitekey]
        if not targets:
            raise ValueError(f"unknown sitekey: {sitekey}")
        if not targets[0].enabled:
            raise ValueError(f"sitekey is disabled in TARGETS: {sitekey}")
    else:
        targets = [t for t in settings.targets if t.enabled]
    if not targets:
        raise ValueError("no enabled targets configured")
    result.targets = [t.sitekey for t in targets]

    families = await storage.list_families(limit=1000, include_baseline=True)
    matcher = QuestionMatcher(question, families) if question else None
    rotation = list(targets)
    random.shuffle(rotation)
    cursor = 0

    seen_pairs: set[tuple[str, str]] = set()
    idle_streak = 0

    def pick_target(now: float) -> tuple[TargetSpec | None, float]:
        nonlocal cursor
        n = len(rotation)
        start = cursor
        best_wait: float | None = None
        for step in range(n):
            idx = (start + step) % n
            t = rotation[idx]
            wait = client.cooldown_remaining(t.sitekey)
            if wait <= 0.0:
                nxt = idx + 1
                if nxt >= n:
                    random.shuffle(rotation)
                    cursor = 0
                else:
                    cursor = nxt
                return t, 0.0
            best_wait = wait if best_wait is None else min(best_wait, wait)
        return None, max(0.1, best_wait or 0.5)

    def _keep_going() -> bool:
        if stop_event is not None and stop_event.is_set():
            return False
        if continuous:
            return idle_streak < max_idle_attempts
        return (
            len(result.samples) < want
            and result.attempts < limit_attempts
            and (time.monotonic() - started) < limit_s
        )

    while _keep_going():
        if wait_for_slot is not None:
            await wait_for_slot()
            if not _keep_going():
                break
        now = time.monotonic()
        target, wait_s = pick_target(now)
        if target is None:
            await asyncio.sleep(min(wait_s, 1.5))
            continue
        if not _keep_going():
            break
        result.attempts += 1
        idle_streak += 1

        try:
            res = await client.fetch_async(target)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result.errors += 1
            log.debug("setup fetch raised: %r", exc)
            continue

        if res.status == "autopass":
            result.autopass += 1
            continue
        if res.status == "no_challenge":
            result.no_challenge += 1
            continue
        if res.status == "rate_limited":
            result.rate_limited += 1
            continue
        if res.status != "challenge" or res.challenge is None:
            result.errors += 1
            continue

        challenge = res.challenge
        result.challenges += 1
        if not is_allowed_type(challenge.request_type):
            result.ignored_type += 1
            continue
        if matcher is not None and not matcher.matches(
            challenge.canonical, challenge.request_type, challenge.is_video
        ):
            result.skipped_question += 1
            continue

        try:
            proc = await storage.process_challenge(challenge)
            family = proc.family
            await storage.record_observation(challenge, family["id"], proc.is_new)
        except Exception as exc:
            log.warning("setup: storing challenge failed: %s", exc)
            result.errors += 1
            continue

        variant_key = proc.variant_key or build_variant(challenge).key
        pair = (family["id"], variant_key)
        if pair in seen_pairs:
            result.duplicates += 1
            continue
        v_states = variant_review_states(family)
        v_state = v_states.get(variant_key)
        if v_state is not None and not include_reviewed:
            result.skipped_reviewed += 1
            continue

        variant = build_variant(challenge)
        try:
            preview, n_tasks = await _render_preview(settings, hsw, challenge, variant)
        except Exception as exc:
            log.warning("setup preview failed: %s", exc)
            result.download_failed += 1
            continue

        seen_pairs.add(pair)
        idle_streak = 0
        variants = family_variants(family)
        reviewed_count = sum(
            1 for st in variant_review_states(family).values() if st is not None
        )
        var_entry = variants.get(variant_key) if isinstance(variants, dict) else None
        sample = ReviewSample(
            family_id=family["id"],
            variant_key=variant_key,
            variant_descriptor=proc.variant_descriptor or variant.descriptor,
            question=family.get("display_text") or challenge.question,
            request_type=challenge.request_type,
            is_video=challenge.is_video,
            kind=challenge.kind,
            sitekey=challenge.sitekey,
            host=challenge.host,
            target_label=challenge.target_label,
            preview=preview,
            variant_solvable=v_state,
            family_state=family_review_state(family),
            variant_count=len(variants),
            reviewed_count=reviewed_count,
            family_seen_count=int(family.get("seen_count") or 1),
            variant_seen_count=int((var_entry or {}).get("seen_count") or 1),
            is_baseline=bool(family.get("is_baseline")),
            tasks_in_sample=n_tasks,
        )
        result.samples.append(sample)
        if on_sample is not None:
            res_cb = on_sample(sample)
            if asyncio.iscoroutine(res_cb):
                await res_cb
        emit_question(
            "review_q",
            "REV",
            challenge.request_type,
            challenge.is_video,
            target.label or target.host,
            sample.question,
            note=variant_key,
        )
        log.info(
            "setup sample %d/%d: [%s] %s (%s, variant %s) via %s",
            len(result.samples), want, challenge.kind, challenge.question[:60], challenge.sitekey,
            variant_key, target.host,
        )

    result.elapsed = round(time.monotonic() - started, 1)
    return result


def decision_label(decision: bool | None) -> str:
    if decision is True:
        return "✅ model can solve → skipped from now on"
    if decision is False:
        return "❌ model cannot solve → still collected"
    return "⏭ skipped (unchanged)"
