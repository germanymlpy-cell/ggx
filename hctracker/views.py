"""Persistent Discord UI components."""

from __future__ import annotations

import logging
from typing import Any

import discord

log = logging.getLogger("hctracker.views")


class CollectQuestionView(discord.ui.View):
    """A single persistent button that collects 100 tasks of a specific question."""

    def __init__(self, bot: Any, family_id: str, label: str = "Collect 100 of this question") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.family_id = family_id
        button = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.primary,
            custom_id=f"hct:collect:{family_id}",
            emoji="📥",
        )
        button.callback = self._on_click
        self.add_item(button)

    async def _on_click(self, interaction: discord.Interaction) -> None:
        try:
            await self.bot.handle_family_button(interaction, self.family_id)
        except Exception:
            log.exception("collect button handler failed for %s", self.family_id)
            try:
                if interaction.response.is_done():
                    await interaction.followup.send("Something went wrong starting the collection.", ephemeral=True)
                else:
                    await interaction.response.send_message("Something went wrong starting the collection.", ephemeral=True)
            except Exception:
                pass


class SetupReviewView(discord.ui.View):
    """Two-option solvability review card for `/setup` (non-persistent, ephemeral)."""

    def __init__(self, bot: Any, session_id: str, index: int, disabled: bool = False) -> None:
        super().__init__(timeout=1800)
        self.bot = bot
        self.session_id = session_id
        self.index = index

        yes = discord.ui.Button(
            label="Model can solve",
            style=discord.ButtonStyle.success,
            emoji="✅",
            disabled=disabled,
            row=0,
        )
        no = discord.ui.Button(
            label="Model cannot solve",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            disabled=disabled,
            row=0,
        )
        skip = discord.ui.Button(
            label="Skip",
            style=discord.ButtonStyle.secondary,
            emoji="⏭️",
            disabled=disabled,
            row=1,
        )
        yes.callback = self._make_callback(True)
        no.callback = self._make_callback(False)
        skip.callback = self._make_callback(None)
        self.add_item(yes)
        self.add_item(no)
        self.add_item(skip)

    def _make_callback(self, decision: bool | None):
        async def _cb(interaction: discord.Interaction) -> None:
            try:
                await self.bot.handle_setup_decision(interaction, self.session_id, self.index, decision)
            except Exception:
                log.exception("setup review button failed (%s #%s)", self.session_id, self.index)
                try:
                    if interaction.response.is_done():
                        await interaction.followup.send("Could not save that decision; try again.", ephemeral=True)
                    else:
                        await interaction.response.send_message("Could not save that decision; try again.", ephemeral=True)
                except Exception:
                    pass

        return _cb
