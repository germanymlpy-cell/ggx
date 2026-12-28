"""New-challenge Discord notifications with a temporary preview image."""

from __future__ import annotations

import asyncio
import io
import logging
import shutil
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import discord

from .config import Settings
from .hsw_worker import HswWorker
from .media import MediaDownloader
from .models import Challenge
from .normalize import kind_label, type_short
from .preview import Tile, compose_task_image, make_contact_sheet
from .storage import BaseStorage
from .views import CollectQuestionView

log = logging.getLogger("hctracker.notifier")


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
                    image = compose_task_image(temp_dir, entry)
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

    async def notify_new(
        self, bot: Any, family: dict[str, Any], challenge: Challenge, result: Any = None
    ) -> int:
        """Send a new-challenge (or new-variant) alert to the default channel and all subscribers."""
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
        # Register the persistent button for this family (idempotent in Bot helper).
        try:
            bot.register_family_view(family["id"])
        except Exception:
            log.debug("view registration failed", exc_info=True)

        first_seen = datetime.fromtimestamp(float(family.get("first_seen_at") or time.time()), tz=timezone.utc)
        is_new_variant = bool(
            result is not None and not getattr(result, "is_new", True) and getattr(result, "is_new_variant", False)
        )
        variant_key = getattr(result, "variant_key", "") or ""
        variant_desc = getattr(result, "variant_descriptor", "") or ""
        lines = []
        if is_new_variant:
            lines.append("🧬 **New variant of a known hCaptcha question**")
        else:
            lines.append("🆕 **New hCaptcha challenge detected**")
        lines.extend(
            [
                f"question: {family.get('display_text') or challenge.question}",
                f"type: {type_short(challenge.request_type, challenge.is_video)}",
                f"captured from {challenge.sitekey} ({challenge.host})",
                f"first seen: {first_seen.strftime('%Y-%m-%d %H:%M:%S UTC')}  •  seen {family.get('seen_count', 1)}×",
            ]
        )
        if variant_key:
            lines.append(f"variant: `{variant_key}` · {variant_desc or 'structural signature'}")
            n_variants = len(family.get("variants") or {})
            lines.append(f"known variants for this question: {n_variants}")
        variants = family.get("variants") if isinstance(family.get("variants"), dict) else {}
        other_states = [
            (entry or {}).get("solvable")
            for key, entry in variants.items()
            if key != variant_key and isinstance(entry, dict)
        ]
        if is_new_variant and any(state is True for state in other_states):
            lines.append(
                "⚠️ Earlier variants of this question were marked model-solvable, but this new structural "
                "variant is NOT covered — it stays collectable until reviewed with `/setup`."
            )
        elif is_new_variant and other_states and all(state is False for state in other_states):
            lines.append(
                "collection policy: earlier variants were marked non-solvable; this new variant is unreviewed "
                "and still collected."
            )
        elif is_new_variant:
            lines.append(
                "collection policy: new unreviewed variant → still collected "
                "(only variants marked model-solvable are skipped)."
            )
        elif family.get("solvable") is False:
            lines.append("collection policy: non-solvable → still collected.")
        elif family.get("solvable") is True:
            lines.append("collection policy: model-solvable → skipped by auto batches.")
        else:
            lines.append("collection policy: unreviewed → still collected.")
        lines.append("Press the button to collect 100 tasks of this question.")
        content = "\n".join(lines)
        sent = 0
        for cid in channel_ids:
            try:
                channel = bot.get_channel(int(cid))
                if channel is None:
                    channel = await bot.fetch_channel(int(cid))
                view = CollectQuestionView(bot, family["id"])
                file = discord.File(io.BytesIO(preview), filename=f"new_challenge_{family.get('fingerprint', 'x')[:8]}.jpg")
                await channel.send(content=content[:1950], file=file, view=view)
                sent += 1
            except Exception as exc:
                log.warning("failed to send new-challenge alert to channel %s: %s", cid, exc)
        return sent
