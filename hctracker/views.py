"""Persistent Discord UI components.

Alert action buttons use `discord.ui.DynamicItem` templates so every
new-challenge embed gets working "Collect" and "Model can solve" buttons
without registering a separate persistent view per question family. Discord
dispatches each click from the custom_id alone, so the buttons keep working
after bot restarts and on older alert messages.
"""

from __future__ import annotations

import logging
from typing import Any

import discord

log = logging.getLogger("hctracker.views")

# Real ids from storage: family_id_for() -> "fam_<20 hex>", variant -> "var_<16 hex>".
# Anchored with \Z so discord.py's template.match() (DynamicItem.__init__) and
# template.fullmatch() (dispatch) both reject trailing garbage.
COLLECT_TEMPLATE = r"hct:collect:(?P<family_id>fam_[0-9a-f]+)\Z"
MODEL_SOLVE_TEMPLATE = r"hct:msolve:(?P<family_id>fam_[0-9a-f]+):(?P<variant_key>var_[0-9a-f]+)\Z"


def collect_custom_id(family_id: str) -> str:
    return f"hct:collect:{family_id}"


def model_solve_custom_id(family_id: str, variant_key: str) -> str:
    return f"hct:msolve:{family_id}:{variant_key}"


async def _respond_error(interaction: discord.Interaction, text: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except Exception:
        pass


class CollectDynamicButton(discord.ui.DynamicItem[discord.ui.Button], template=COLLECT_TEMPLATE):
    """Persistent `Scrap` button: collects this question's default quota (60 / 10)."""

    def __init__(self, family_id: str, label: str = "Scrap", disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                emoji="📥",
                custom_id=collect_custom_id(family_id),
                disabled=disabled,
            )
        )
        self.family_id = family_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: Any, /
    ) -> "CollectDynamicButton":
        return cls(match["family_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.client.handle_family_button(interaction, self.family_id)  # type: ignore[attr-defined]
        except Exception:
            log.exception("collect button handler failed for %s", self.family_id)
            await _respond_error(interaction, "Something went wrong starting the collection.")


class ModelSolveDynamicButton(discord.ui.DynamicItem[discord.ui.Button], template=MODEL_SOLVE_TEMPLATE):
    """Persistent `Solvable` button: marks this question+variant model-solvable (never scrapes)."""

    def __init__(self, family_id: str, variant_key: str, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Solvable",
                style=discord.ButtonStyle.success,
                emoji="✅",
                custom_id=model_solve_custom_id(family_id, variant_key),
                disabled=disabled,
            )
        )
        self.family_id = family_id
        self.variant_key = variant_key

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: Any, /
    ) -> "ModelSolveDynamicButton":
        return cls(match["family_id"], match["variant_key"])

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.client.handle_model_solvable_button(  # type: ignore[attr-defined]
                interaction, self.family_id, self.variant_key
            )
        except Exception:
            log.exception(
                "model-solve button handler failed for %s / %s", self.family_id, self.variant_key
            )
            await _respond_error(interaction, "Could not save that decision; try again.")


class AlertActionsView(discord.ui.View):
    """Button row attached to new-challenge alert embeds.

    The children are `DynamicItem` instances (`CollectDynamicButton` /
    `ModelSolveDynamicButton`), so discord.py treats the view as fully dynamic:
    nothing is registered per message in the view store and clicks are
    dispatched from the custom_id templates alone — the buttons keep working
    after bot restarts and on older alert messages. Use `model_solved=True` to
    show the "Model can solve" button as already applied (disabled).
    """

    def __init__(
        self,
        family_id: str,
        variant_key: str | None = None,
        *,
        model_solved: bool = False,
        collect_label: str = "Scrap",
        collect_disabled: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.family_id = family_id
        self.variant_key = variant_key
        if variant_key:
            self.add_item(
                ModelSolveDynamicButton(family_id, variant_key, disabled=bool(model_solved))
            )
        self.add_item(
            CollectDynamicButton(family_id, label=collect_label, disabled=collect_disabled)
        )


class CollectQuestionView(discord.ui.View):
    """Legacy single-button view retained for backwards compatibility."""

    def __init__(self, bot: Any, family_id: str, label: str = "Collect") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.family_id = family_id
        button = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.primary,
            custom_id=collect_custom_id(family_id),
            emoji="📥",
        )
        button.callback = self._on_click
        self.add_item(button)

    async def _on_click(self, interaction: discord.Interaction) -> None:
        try:
            await self.bot.handle_family_button(interaction, self.family_id)
        except Exception:
            log.exception("collect button handler failed for %s", self.family_id)
            await _respond_error(interaction, "Something went wrong starting the collection.")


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
                await _respond_error(interaction, "Could not save that decision; try again.")

        return _cb


class FastReviewView(discord.ui.View):
    """Continuous review card controls for `/review`: Solvable, Scrap, Stop Review."""

    def __init__(self, bot: Any, session_id: str, index: int, *, waiting: bool = False) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.session_id = session_id
        self.index = index

        solvable_btn = discord.ui.Button(
            label="Solvable",
            style=discord.ButtonStyle.success,
            emoji="✅",
            disabled=waiting,
            row=0,
        )
        scrap_btn = discord.ui.Button(
            label="Scrap",
            style=discord.ButtonStyle.primary,
            emoji="📥",
            disabled=waiting,
            row=0,
        )
        stop_btn = discord.ui.Button(
            label="Stop Review",
            style=discord.ButtonStyle.danger,
            emoji="⏹️",
            disabled=False,
            row=0,
        )
        solvable_btn.callback = self._make_callback(True)
        scrap_btn.callback = self._make_callback(False)
        stop_btn.callback = self._on_stop
        self.add_item(solvable_btn)
        self.add_item(scrap_btn)
        self.add_item(stop_btn)

    def _make_callback(self, solvable: bool):
        async def _cb(interaction: discord.Interaction) -> None:
            try:
                await self.bot.handle_fast_review_decision(
                    interaction, self.session_id, self.index, solvable
                )
            except Exception:
                log.exception("fast review button failed (%s #%s)", self.session_id, self.index)
                await _respond_error(interaction, "Could not save that decision; try again.")

        return _cb

    async def _on_stop(self, interaction: discord.Interaction) -> None:
        try:
            await self.bot.handle_fast_review_stop(interaction, self.session_id)
        except Exception:
            log.exception("stop review button failed (%s)", self.session_id)
            await _respond_error(interaction, "Could not stop review cleanly.")


class TerminalView(discord.ui.View):
    """Interactive controls for `/terminal` live activity console."""

    def __init__(
        self,
        bot: Any,
        session_id: str,
        *,
        filter_name: str = "all",
        live: bool = True,
    ) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.session_id = session_id
        self.filter_name = filter_name
        self.live = bool(live)

        live_btn = discord.ui.Button(
            label="Pause Live" if self.live else "Start Live",
            style=discord.ButtonStyle.success if not self.live else discord.ButtonStyle.secondary,
            emoji="⏸️" if self.live else "▶️",
            row=0,
        )
        refresh_btn = discord.ui.Button(
            label="Refresh",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            row=0,
        )
        clear_btn = discord.ui.Button(
            label="Clear",
            style=discord.ButtonStyle.secondary,
            emoji="🧹",
            row=0,
        )
        stop_btn = discord.ui.Button(
            label="Close",
            style=discord.ButtonStyle.danger,
            emoji="⏹️",
            row=0,
        )
        live_btn.callback = self._make_action("toggle_live")
        refresh_btn.callback = self._make_action("refresh")
        clear_btn.callback = self._make_action("clear")
        stop_btn.callback = self._make_action("close")
        for btn in (live_btn, refresh_btn, clear_btn, stop_btn):
            self.add_item(btn)

        filter_defs = (
            ("all", "All", "📋"),
            ("questions", "Questions", "❓"),
            ("tracker", "Tracker", "📡"),
            ("collect", "Collect", "📦"),
            ("errors", "Errors", "⚠️"),
        )
        for key, label, emoji in filter_defs:
            active = key == self.filter_name
            fbtn = discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary,
                emoji=emoji,
                row=1,
            )
            fbtn.callback = self._make_action(f"filter:{key}")
            self.add_item(fbtn)

    def _make_action(self, action: str):
        async def _cb(interaction: discord.Interaction) -> None:
            try:
                await self.bot.handle_terminal_action(interaction, self.session_id, action)
            except Exception:
                log.exception("terminal button failed (%s %s)", self.session_id, action)
                await _respond_error(interaction, "Could not update terminal view.")

        return _cb
