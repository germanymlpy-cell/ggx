"""New-challenge Discord alerts: professional embed, preview image and action buttons."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import discord

from .batch import question_quota
from .config import Settings
from .hsw_worker import HswWorker
from .media import MediaDownloader
from .models import Challenge
from .normalize import kind_label, type_short
from .preview import Tile, compose_task_image, make_contact_sheet
from .storage import (
    BaseStorage,
    family_review_state,
    family_variants,
    variant_review_states,
)
from .views import AlertActionsView

log = logging.getLogger("hctracker.notifier")

COLOR_NEW_FAMILY = 0x6366F1  # indigo — brand new question
COLOR_NEW_VARIANT = 0xF59E0B  # amber — new structural variant of a known question
COLOR_REVIEWED = 0x0EA5E9

_ALERT_FAMILY_RE = re.compile(r"fam_[0-9a-f]+")
_ALERT_VARIANT_RE = re.compile(r"var_[0-9a-f]+")


def _clip(text: Any, limit: int = 1024) -> str:
    s = str(text if text is not None else "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _alert_view(
    family_id: str, variant_key: str | None = None, **kwargs: Any
) -> AlertActionsView | None:
    """Build the persistent alert button row; None when ids are not template-safe."""
    if not isinstance(family_id, str) or not _ALERT_FAMILY_RE.fullmatch(family_id):
        log.debug("alert without buttons: invalid family id %r", family_id)
        return None
    if variant_key and (not isinstance(variant_key, str) or not _ALERT_VARIANT_RE.fullmatch(variant_key)):
        log.debug("alert without Solvable button: invalid variant key %r", variant_key)
        variant_key = None
    try:
        return AlertActionsView(family_id, variant_key or None, **kwargs)
    except Exception:
        log.exception("could not build alert buttons for %s / %s", family_id, variant_key)
        return None


class Notifier:
    def __init__(self, settings: Settings, storage: BaseStorage, hsw: HswWorker) -> None:
        self.settings = settings
        self.storage = storage
        self.hsw = hsw

    async def _preview_bytes(self, challenge: Challenge) -> bytes:
        """Download the new challenge's media into a temp dir, render preview, delete temp dir."""
        temp_dir = self.settings.tmp_dir / "notify" / uuid.uuid4().hex[:12]
        temp_dir.mkdir(parents=True, exist_ok=True)
        tiles: list[Tile] = []
        try:
            async with MediaDownloader(self.settings) as downloader:
                downloaded = await downloader.download_challenge(challenge, temp_dir)
            for i, entry in enumerate(downloaded.tasks[:2]):
                image = None
                bg_file = entry.get("bg_file", "")
                if challenge.is_video and self.hsw is not None:
                    try:
                        video_bytes = (temp_dir / bg_file).read_bytes()
                        if len(video_bytes) <= 4_500_000:
                            frame = await asyncio.to_thread(self.hsw.extract_video_frame, video_bytes, 0.35)
                            if frame:
                                image = frame
                    except Exception as exc:
                        log.debug("preview video frame failed: %s", exc)
                elif bg_file and not bg_file.endswith((".webm", ".mp4")):
                    image = await asyncio.to_thread(compose_task_image, temp_dir, entry)
                tiles.append(
                    Tile(
                        image=image,
                        badge=kind_label(challenge.kind).upper(),
                        label=f"Task {entry.get('task_index', i) + 1}",
                    )
                )
        except Exception as exc:
            log.debug("notifier preview download failed: %s", exc)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        header = [
            challenge.question,
            f"{type_short(challenge.request_type, challenge.is_video)}  •  captured from {challenge.sitekey}",
            f"{challenge.target_label or challenge.host}  •  first seen {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        ]
        try:
            return await asyncio.to_thread(make_contact_sheet, header, tiles, cols=2, tile_height=330, max_tiles=2)
        except Exception as exc:
            log.warning("new challenge preview render failed (%s); using header card", exc)
            return await asyncio.to_thread(make_contact_sheet, header, [], cols=2)

    @staticmethod
    def _policy_text(family: dict[str, Any], variant_key: str, is_new_variant: bool) -> tuple[str, str]:
        """Return (review state text, collection policy text) for the embed."""
        variants = family_variants(family)
        states = variant_review_states(family)
        reviewed = sum(1 for st in states.values() if st is not None)
        state_label = {
            "unreviewed": "Unreviewed",
            "needs_review": "Needs review (new/unreviewed variants)",
            "solvable": "Model-solvable",
            "unsolvable": "Non-solvable (collected)",
            "mixed": "Mixed variants",
        }.get(family_review_state(family), family_review_state(family))
        review_txt = f"**{state_label}** · {reviewed}/{len(variants)} variant(s) reviewed"
        other_states = [
            (entry or {}).get("solvable")
            for key, entry in variants.items()
            if key != variant_key and isinstance(entry, dict)
        ]
        if is_new_variant and any(state is True for state in other_states):
            policy = (
                "⚠️ Earlier variants were marked solvable, but this new structural variant is "
                "**not covered** — it stays collectable until you mark it **Solvable** or review it "
                "with `/setup`."
            )
        elif is_new_variant and other_states and all(state is False for state in other_states):
            policy = (
                "Earlier variants were marked non-solvable; this new variant is unreviewed and "
                "can be collected."
            )
        elif is_new_variant:
            policy = (
                "New unreviewed variant → eligible for collection. Nothing is scraped until you "
                "press **Scrap**."
            )
        elif family.get("solvable") is False:
            policy = "Non-solvable → eligible for collection. Nothing is scraped until you press **Scrap**."
        elif family.get("solvable") is True:
            policy = "Model-solvable → skipped by collection policy (not scraped)."
        else:
            policy = "Unreviewed → eligible for collection. Nothing is scraped until you press **Scrap**."
        return review_txt, policy

    def _build_embed(
        self,
        *,
        bot: Any,
        family: dict[str, Any],
        challenge: Challenge,
        result: Any,
        preview_filename: str,
    ) -> tuple[discord.Embed, str]:
        variants = family_variants(family)
        is_new_variant = bool(
            result is not None and not getattr(result, "is_new", True) and getattr(result, "is_new_variant", False)
        )
        variant_key = str(getattr(result, "variant_key", "") or "")
        variant_desc = str(getattr(result, "variant_descriptor", "") or "")
        if not variant_key and variants:
            # Fall back to the most recently seen variant (e.g. alert raised from a family snapshot).
            newest = max(
                variants.items(),
                key=lambda kv: float((kv[1] or {}).get("last_seen_at") or 0),
            )
            variant_key = str(newest[0])
            variant_desc = str((newest[1] or {}).get("descriptor") or "")
        first_seen = float(family.get("first_seen_at") or time.time())
        question = str(family.get("display_text") or challenge.question)
        quota = question_quota(family)
        video_q = quota == 10
        review_txt, policy_txt = self._policy_text(family, variant_key, is_new_variant)

        embed = discord.Embed(
            title="🧬 New variant of a known challenge" if is_new_variant else "🆕 New hCaptcha challenge detected",
            description=f"**{_clip(question, 400)}**",
            color=COLOR_NEW_VARIANT if is_new_variant else COLOR_NEW_FAMILY,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Type",
            value=_clip(type_short(challenge.request_type, challenge.is_video), 256),
            inline=True,
        )
        embed.add_field(
            name="Captured from",
            value=_clip(f"`{challenge.sitekey}`\n{challenge.target_label or challenge.host} · {challenge.host}", 1024),
            inline=True,
        )
        embed.add_field(
            name="First seen",
            value=f"<t:{int(first_seen)}:F>\nSeen {int(family.get('seen_count') or 1)}×",
            inline=True,
        )
        if variant_key:
            n_variants = len(variants)
            embed.add_field(
                name="Variant",
                value=_clip(
                    f"`{variant_key}` — {variant_desc or 'structural signature'}\n"
                    f"{n_variants} known variant(s) for this question",
                    1024,
                ),
                inline=False,
            )
        embed.add_field(name="Review", value=_clip(review_txt, 1024), inline=False)
        embed.add_field(
            name="Collection policy",
            value=_clip(f"{policy_txt}\nDefault quota: **{quota} tasks** ({'video' if video_q else 'normal'} question)", 1024),
            inline=False,
        )
        embed.add_field(
            name="Actions",
            value=_clip(
                "✅ **Solvable** — mark this variant model-solvable; it will **not** be scraped.\n"
                f"📥 **Scrap** — collect this question now: **{quota} tasks** "
                f"({'video' if video_q else 'normal'} question); solvable variants are skipped, "
                "one question per ZIP set.",
                1024,
            ),
            inline=False,
        )
        embed.set_image(url=f"attachment://{preview_filename}")
        embed.set_footer(
            text=_clip(
                f"family {family.get('id') or '?'} · template {str(family.get('fingerprint') or '')[:8] or '?'} · "
                "buttons work after restarts",
                2048,
            )
        )
        return embed, variant_key

    async def notify_new(
        self, bot: Any, family: dict[str, Any], challenge: Challenge, result: Any = None
    ) -> int:
        """Send a new-challenge (or new-variant) alert embed to the default channel and subscribers."""
        channel_ids: list[str] = []
        if self.settings.discord_channel_id:
            channel_ids.append(str(self.settings.discord_channel_id))
        try:
            for sub in await self.storage.list_subscriptions():
                cid = str(sub.get("channel_id") or "")
                if cid and cid not in channel_ids:
                    channel_ids.append(cid)
        except Exception as exc:
            log.warning("could not load subscriptions: %s", exc)

        if not channel_ids:
            log.warning(
                "new challenge %s (%s) but no Discord channel configured (set DISCORD_CHANNEL_ID or use /subscribe)",
                family.get("display_text"), family.get("id"),
            )
            return 0

        preview = await self._preview_bytes(challenge)
        filename = f"new_challenge_{family.get('fingerprint', 'x')[:8]}.jpg"
        embed, variant_key = self._build_embed(
            bot=bot,
            family=family,
            challenge=challenge,
            result=result,
            preview_filename=filename,
        )
        family_id = str(family.get("id") or "")
        sent = 0
        for cid in channel_ids:
            try:
                channel = bot.get_channel(int(cid))
                if channel is None:
                    channel = await bot.fetch_channel(int(cid))
                # Fresh embed/file/view per channel: discord.File cannot be reused.
                view = _alert_view(family_id, variant_key or None)
                file = discord.File(io.BytesIO(preview), filename=filename)
                if view is None:
                    await channel.send(embed=embed.copy(), file=file)
                else:
                    await channel.send(embed=embed.copy(), file=file, view=view)
                sent += 1
            except Exception as exc:
                log.warning("failed to send new-challenge alert to channel %s: %s", cid, exc)
        return sent
