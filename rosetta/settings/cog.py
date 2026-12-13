"""The /settings command for administering the assistant's guild policy."""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from rosetta.chat.render import DISCORD_ERRORS
from rosetta.settings.policy import GuildPolicyLoadError, GuildPolicyStore
from rosetta.settings.view import SETTINGS_UNAVAILABLE_MESSAGE, SettingsView

logger = logging.getLogger(__name__)

SERVER_ONLY_MESSAGE = "Settings are only available in a server."
OWNER_ONLY_MESSAGE = "Only the bot's owner can change settings."


class SettingsCog(commands.Cog):
    def __init__(self, bot: commands.Bot, store: GuildPolicyStore) -> None:
        super().__init__()
        self.bot = bot
        self._store = store

    @app_commands.command(
        name="settings",
        description="Configure which channels may mention the assistant",
    )
    @app_commands.allowed_installs(guilds=True, users=False)
    @app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
    # Discord cannot hide a command from everyone but the bot's owner. This hides
    # it from ordinary members; the check below is what decides.
    @app_commands.default_permissions(administrator=True)
    async def settings(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(SERVER_ONLY_MESSAGE, ephemeral=True)
            return
        try:
            is_owner = await self.bot.is_owner(interaction.user)
        except DISCORD_ERRORS:
            logger.warning("Failed to look up the bot's owner", exc_info=True)
            await interaction.response.send_message(
                SETTINGS_UNAVAILABLE_MESSAGE, ephemeral=True
            )
            return
        if not is_owner:
            await interaction.response.send_message(OWNER_ONLY_MESSAGE, ephemeral=True)
            return

        try:
            policy = await self._store.get(interaction.guild.id)
        except (GuildPolicyLoadError, OSError):
            logger.warning("Failed to load guild settings", exc_info=True)
            await interaction.response.send_message(
                SETTINGS_UNAVAILABLE_MESSAGE, ephemeral=True
            )
            return

        view = SettingsView(
            store=self._store,
            guild=interaction.guild,
            user=interaction.user,
            policy=policy,
        )
        view.bind(interaction)
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


__all__ = ("SettingsCog",)
