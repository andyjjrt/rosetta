"""Discord view for administering the assistant's guild policy."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import Any, Final, Protocol

import discord
from discord import ui

from rosetta.settings.policy import GuildPolicy, GuildPolicyLoadError

logger = logging.getLogger(__name__)

# The most Discord lets one select menu hold.
SELECT_LIMIT: Final = 25
TIMEOUT_SECONDS: Final = 300
# Forum and media posts are threads, so their parent has to be selectable.
CHANNEL_TYPES: Final = (
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.forum,
    discord.ChannelType.media,
)
# Keeps the whole view under Discord's 4000 characters.
_CHANNEL_LIST_LIMIT: Final = 2500
SETTINGS_UNAVAILABLE_MESSAGE: Final = "Settings are unavailable. Try again later."


class PolicyStore(Protocol):
    async def get(self, guild_id: int) -> GuildPolicy: ...

    async def set_enabled(self, guild_id: int, *, enabled: bool) -> None: ...

    async def update_channels(
        self,
        guild_id: int,
        *,
        add: Collection[int] = (),
        remove: Collection[int] = (),
    ) -> None: ...


class SettingsGuild(Protocol):
    id: int

    def get_channel(self, channel_id: int) -> SettingsChannel | None: ...


class SettingsChannel(Protocol):
    id: int
    type: discord.ChannelType


class SettingsUser(Protocol):
    id: int


class SettingsView(ui.LayoutView):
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
        # The newest interaction; its token can still edit the message on timeout.
        self._interaction: discord.Interaction | None = None
        self._build()

    def bind(self, interaction: discord.Interaction) -> None:
        """Remember the interaction that shows this view."""
        self._interaction = interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # The command opens this view for the bot's owner only.
        if interaction.user.id == self._user_id:
            return True
        await self._send_ephemeral(
            interaction,
            "Only the person who opened these settings can use this view.",
        )
        return False

    async def on_timeout(self) -> None:
        if self._interaction is None:
            return
        for item in self.walk_children():
            if isinstance(item, ui.Button | ui.ChannelSelect):
                item.disabled = True
        self.add_item(ui.TextDisplay("-# Expired. Run `/settings` again."))
        try:
            await self._interaction.edit_original_response(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            logger.debug("Could not mark the settings view as expired", exc_info=True)

    async def toggle(self, interaction: discord.Interaction) -> None:
        # What the button said, not what the store says now.
        enabled = not self._policy.enabled
        await self._apply(
            interaction,
            lambda: self._store.set_enabled(self._guild_id, enabled=enabled),
        )

    async def update_channels(
        self,
        interaction: discord.Interaction,
        *,
        add: Iterable[int] = (),
        remove: Iterable[int] = (),
    ) -> None:
        added, removed = frozenset(add), frozenset(remove)
        await self._apply(
            interaction,
            lambda: self._store.update_channels(
                self._guild_id, add=added, remove=removed
            ),
        )

    async def _apply(
        self,
        interaction: discord.Interaction,
        change: Callable[[], Awaitable[None]],
    ) -> None:
        try:
            await change()
            self._policy = await self._store.get(self._guild_id)
        except (GuildPolicyLoadError, OSError):
            logger.warning("Failed to update guild settings", exc_info=True)
            await self._send_ephemeral(interaction, SETTINGS_UNAVAILABLE_MESSAGE)
            return

        self._build()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )
        self._interaction = interaction

    def _build(self) -> None:
        self.clear_items()
        policy = self._policy
        channels = {
            channel_id: channel
            for channel_id in sorted(policy.channel_ids)
            if (channel := self._guild.get_channel(channel_id)) is not None
        }
        deleted = policy.channel_ids - channels.keys()

        if not policy.enabled:
            colour = discord.Colour.light_grey()
            status = "⚫ **Off**\nThe assistant ignores every message."
        elif not channels:
            colour = discord.Colour.gold()
            status = "🟡 **On, but no channel is allowed**\nPick a channel below."
        else:
            colour = discord.Colour.green()
            status = "🟢 **On**\nMembers can mention the assistant to talk to it."

        toggle: ui.Button[Any] = ui.Button(
            label="Turn off" if policy.enabled else "Turn on",
            style=discord.ButtonStyle.danger
            if policy.enabled
            else discord.ButtonStyle.success,
        )
        toggle.callback = self.toggle

        box: ui.Container[Any] = ui.Container(accent_colour=colour)
        box.add_item(ui.TextDisplay("## Assistant settings"))
        box.add_item(ui.Section(status, accessory=toggle))
        box.add_item(ui.Separator())
        box.add_item(
            ui.TextDisplay(
                f"### Allowed channels ({len(channels)})\n{_mentions(channels)}\n"
                "-# Threads and forum posts follow their parent channel."
            )
        )
        for select in self._channel_selects(channels):
            box.add_item(ui.ActionRow(select))
        if deleted:
            clean_up: ui.Button[Any] = ui.Button(label="Clean up")

            async def remove_deleted(interaction: discord.Interaction) -> None:
                await self.update_channels(interaction, remove=deleted)

            clean_up.callback = remove_deleted
            box.add_item(
                ui.Section(
                    f"Channels that no longer exist: {len(deleted)}",
                    accessory=clean_up,
                )
            )
        box.add_item(ui.Separator())
        box.add_item(
            ui.TextDisplay(
                "-# Each member has a separate conversation in each channel. "
                "Mention the assistant with only `reset` to restart yours."
            )
        )
        self.add_item(box)

    def _channel_selects(
        self, channels: dict[int, SettingsChannel]
    ) -> list[ui.ChannelSelect[Any]]:
        if len(channels) < SELECT_LIMIT:
            shown = frozenset(
                channel_id
                for channel_id, channel in channels.items()
                if channel.type in CHANNEL_TYPES
            )
            select = _channel_select("Choose the allowed channels", selected=shown)

            async def choose(interaction: discord.Interaction) -> None:
                # Only what changed in the menu, so that a stale view does not
                # undo a change made elsewhere.
                chosen = _selected_ids(select.values)
                await self.update_channels(
                    interaction, add=chosen - shown, remove=shown - chosen
                )

            select.callback = choose
            return [select]

        # One menu cannot show them all any more.
        add_select = _channel_select("Add channels")
        remove_select = _channel_select("Remove channels")

        async def add(interaction: discord.Interaction) -> None:
            await self.update_channels(
                interaction, add=_selected_ids(add_select.values)
            )

        async def remove(interaction: discord.Interaction) -> None:
            await self.update_channels(
                interaction, remove=_selected_ids(remove_select.values)
            )

        add_select.callback = add
        remove_select.callback = remove
        return [add_select, remove_select]

    async def _send_ephemeral(
        self, interaction: discord.Interaction, message: str
    ) -> None:
        await interaction.response.send_message(
            message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _channel_select(
    placeholder: str, *, selected: Collection[int] = ()
) -> ui.ChannelSelect[Any]:
    return ui.ChannelSelect(
        channel_types=list(CHANNEL_TYPES),
        placeholder=placeholder,
        min_values=0,
        max_values=SELECT_LIMIT,
        default_values=[
            discord.SelectDefaultValue(
                id=channel_id, type=discord.SelectDefaultValueType.channel
            )
            for channel_id in sorted(selected)
        ],
    )


def _selected_ids(channels: Iterable[SettingsChannel]) -> frozenset[int]:
    return frozenset(
        channel.id for channel in channels if channel.type in CHANNEL_TYPES
    )


def _mentions(channel_ids: Collection[int]) -> str:
    if not channel_ids:
        return "None yet"
    shown: list[str] = []
    length = 0
    for channel_id in channel_ids:
        mention = f"<#{channel_id}>"
        length += len(mention) + 1
        if length > _CHANNEL_LIST_LIMIT:
            break
        shown.append(mention)
    hidden = len(channel_ids) - len(shown)
    return " ".join(shown) + (f" and {hidden} more" if hidden else "")


__all__ = (
    "CHANNEL_TYPES",
    "SELECT_LIMIT",
    "SETTINGS_UNAVAILABLE_MESSAGE",
    "TIMEOUT_SECONDS",
    "SettingsView",
)
