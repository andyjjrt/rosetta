"""The /settings command for administering the assistant's guild policy."""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from rosetta.settings.policy import GuildPolicyLoadError, GuildPolicyStore
from rosetta.settings.view import SETTINGS_UNAVAILABLE_MESSAGE, SettingsView

logger = logging.getLogger(__name__)

SERVER_ONLY_MESSAGE = "Settings are only available in a server."
ADMIN_ONLY_MESSAGE = "Only server administrators can change settings."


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
    @app_commands.default_permissions(administrator=True)
    async def settings(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(SERVER_ONLY_MESSAGE, ephemeral=True)
            return
        if not interaction.permissions.administrator:
            await interaction.response.send_message(ADMIN_ONLY_MESSAGE, ephemeral=True)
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
        await interaction.response.send_message(
            content=view.render_text(),
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


__all__ = ("SettingsCog",)
