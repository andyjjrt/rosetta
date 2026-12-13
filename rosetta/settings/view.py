"""Discord view for administering the assistant's guild policy."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Final, Protocol

import discord

from rosetta.settings.policy import GuildPolicy, GuildPolicyLoadError

logger = logging.getLogger(__name__)

BATCH_LIMIT: Final = 25
TIMEOUT_SECONDS: Final = 300
# Forum and media posts are threads, so their parent has to be selectable.
CHANNEL_TYPES: Final = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.forum,
    discord.ChannelType.media,
)
# Keeps the whole message under Discord's 2000 characters.
_CHANNEL_LIST_LIMIT: Final = 1500
SETTINGS_UNAVAILABLE_MESSAGE: Final = "Settings are unavailable. Try again later."


class PolicyStore(Protocol):
    async def get(self, guild_id: int) -> GuildPolicy: ...

    async def set_enabled(self, guild_id: int, *, enabled: bool) -> None: ...

    async def add_channel(self, guild_id: int, channel_id: int) -> None: ...

    async def remove_channel(self, guild_id: int, channel_id: int) -> None: ...


class SettingsGuild(Protocol):
    id: int

    def get_channel(self, channel_id: int) -> SettingsChannel | None: ...


class SettingsChannel(Protocol):
    id: int
    name: str
    type: discord.ChannelType


class SettingsUser(Protocol):
    id: int


class SettingsView(discord.ui.View):
    def __init__(
        self,
        *,
        store: PolicyStore,
        guild: SettingsGuild,
        user: SettingsUser,
        policy: GuildPolicy,
    ) -> None:
        super().__init__(timeout=TIMEOUT_SECONDS)
        self._store = store
        self._guild = guild
        self._guild_id = guild.id
        self._user_id = user.id
        self._policy = policy
        self._refresh_items()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._user_id:
            return True

        await self._send_ephemeral(
            interaction,
            "Only the administrator who opened these settings can use this view.",
        )
        return False

    def render_text(self) -> str:
        status = "Enabled" if self._policy.enabled else "Disabled"
        channels = self._format_allowed_channels()
        text = (
            "**Assistant settings**\n"
            f"Status: **{status}**\n"
            f"Allowed channels: {channels}\n"
            "Members mention the assistant in an allowed channel, and threads "
            "follow their parent."
        )
        if self._policy.enabled and not self._policy.channel_ids:
            text += (
                "\nThe assistant is enabled, but mentions will not be handled "
                "until at least one channel is allowed."
            )
        return text

    async def enable(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_callback_allowed(interaction):
            return
        await self._apply(
            interaction,
            lambda: self._store.set_enabled(self._guild_id, enabled=True),
        )

    async def disable(self, interaction: discord.Interaction) -> None:
        if not await self._ensure_callback_allowed(interaction):
            return
        await self._apply(
            interaction,
            lambda: self._store.set_enabled(self._guild_id, enabled=False),
        )

    async def add_channels(
        self,
        interaction: discord.Interaction,
        channels: Sequence[SettingsChannel],
    ) -> None:
        if not await self._ensure_callback_allowed(interaction):
            return
        channel_ids = self._allowed_channel_ids(channels)

        async def add_all() -> None:
            for channel_id in channel_ids:
                await self._store.add_channel(self._guild_id, channel_id)

        await self._apply(interaction, add_all)

    async def remove_channels(
        self,
        interaction: discord.Interaction,
        channels: Sequence[SettingsChannel],
    ) -> None:
        if not await self._ensure_callback_allowed(interaction):
            return
        channel_ids = self._allowed_channel_ids(channels)

        async def remove_all() -> None:
            for channel_id in channel_ids:
                await self._store.remove_channel(self._guild_id, channel_id)

        await self._apply(interaction, remove_all)

    async def _apply(
        self,
        interaction: discord.Interaction,
        change: Callable[[], Awaitable[None]],
    ) -> None:
        try:
            self._policy = await self._store.get(self._guild_id)
            await change()
            self._policy = await self._store.get(self._guild_id)
        except (GuildPolicyLoadError, OSError):
            logger.warning("Failed to update guild settings", exc_info=True)
            await self._send_ephemeral(interaction, SETTINGS_UNAVAILABLE_MESSAGE)
            return

        self._refresh_items()
        await interaction.response.edit_message(
            content=self.render_text(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _refresh_items(self) -> None:
        self.clear_items()

        enable_button = discord.ui.Button(
            label="Enable",
            custom_id="settings_enable",
            style=discord.ButtonStyle.success,
            disabled=self._policy.enabled,
        )
        enable_button.callback = self.enable
        self.add_item(enable_button)

        disable_button = discord.ui.Button(
            label="Disable",
            custom_id="settings_disable",
            style=discord.ButtonStyle.danger,
            disabled=not self._policy.enabled,
        )
        disable_button.callback = self.disable
        self.add_item(disable_button)

        add_select = discord.ui.ChannelSelect(
            custom_id="settings_add_channels",
            channel_types=list(CHANNEL_TYPES),
            placeholder="Add channels allowed to mention the assistant",
            min_values=1,
            max_values=BATCH_LIMIT,
        )

        async def add_selected(interaction: discord.Interaction) -> None:
            await self.add_channels(interaction, tuple(add_select.values))

        add_select.callback = add_selected
        self.add_item(add_select)

        remove_select = discord.ui.ChannelSelect(
            custom_id="settings_remove_channels",
            channel_types=list(CHANNEL_TYPES),
            placeholder="Remove channels from the assistant's mentions",
            min_values=1,
            max_values=BATCH_LIMIT,
        )

        async def remove_selected(interaction: discord.Interaction) -> None:
            await self.remove_channels(interaction, tuple(remove_select.values))

        remove_select.callback = remove_selected
        self.add_item(remove_select)

    async def _ensure_callback_allowed(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await self._send_ephemeral(
                interaction,
                "Settings are only available in a server.",
            )
            return False
        if not interaction.permissions.administrator:
            await self._send_ephemeral(
                interaction,
                "Only server administrators can change settings.",
            )
            return False
        if interaction.user.id != self._user_id:
            await self._send_ephemeral(
                interaction,
                "Only the administrator who opened these settings can use this view.",
            )
            return False
        return True

    async def _send_ephemeral(
        self, interaction: discord.Interaction, message: str
    ) -> None:
        await interaction.response.send_message(
            message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _format_allowed_channels(self) -> str:
        if not self._policy.channel_ids:
            return "none"
        channel_ids = sorted(self._policy.channel_ids)
        shown: list[str] = []
        length = 0
        for channel_id in channel_ids:
            label = self._format_channel(channel_id)
            length += len(label) + 2
            if length > _CHANNEL_LIST_LIMIT:
                break
            shown.append(label)
        text = ", ".join(shown)
        hidden = len(channel_ids) - len(shown)
        return f"{text}, and {hidden} more" if hidden else text

    def _format_channel(self, channel_id: int) -> str:
        channel = self._guild.get_channel(channel_id)
        if channel is None:
            return f"channel `{channel_id}`"

        safe_name = discord.utils.escape_mentions(
            discord.utils.escape_markdown(channel.name)
        )
        return f"`#{safe_name}` (`{channel_id}`)"

    def _allowed_channel_ids(
        self, channels: Iterable[SettingsChannel]
    ) -> tuple[int, ...]:
        return tuple(
            channel.id for channel in channels if channel.type in CHANNEL_TYPES
        )


__all__ = (
    "BATCH_LIMIT",
    "SETTINGS_UNAVAILABLE_MESSAGE",
    "TIMEOUT_SECONDS",
    "SettingsView",
)
