"""Contract tests for the /settings command."""

from __future__ import annotations

import logging
from pathlib import Path

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from rosetta.settings.cog import (
    OWNER_ONLY_MESSAGE,
    SERVER_ONLY_MESSAGE,
    SettingsCog,
)
from rosetta.settings.policy import GuildPolicy, GuildPolicyLoadError
from rosetta.settings.view import SETTINGS_UNAVAILABLE_MESSAGE, SettingsView
from tests.settings.support import (
    FakeChannel,
    FakeInteraction,
    FakeUser,
    RecordingStore,
    guild,
    mentions_none,
    other_interaction,
    owner_interaction,
    view_text,
)

pytestmark = pytest.mark.anyio

TEXT_CHANNEL = FakeChannel(id=20, name="general", type=discord.ChannelType.text)


class FakeBot:
    error: Exception | None = None

    async def is_owner(self, user: FakeUser) -> bool:
        if self.error is not None:
            raise self.error
        return user.id == 99


def make_cog(
    store: RecordingStore | None = None, bot: FakeBot | None = None
) -> SettingsCog:
    return SettingsCog(bot=bot or FakeBot(), store=store or RecordingStore())  # type: ignore[arg-type]


async def run_settings(cog: SettingsCog, interaction: FakeInteraction) -> None:
    await cog.settings.callback(cog, interaction)  # type: ignore[misc]


def test_command_metadata_is_guild_install_guild_context_and_admin() -> None:
    cog = make_cog()
    command = cog.settings

    assert isinstance(command, app_commands.Command)
    assert not isinstance(command, app_commands.Group)
    assert command.name == "settings"
    assert command.allowed_installs.guild is True
    assert command.allowed_installs.user is False
    assert command.allowed_contexts.guild is True
    assert command.allowed_contexts.dm_channel is False
    assert command.allowed_contexts.private_channel is False
    assert command.default_permissions == discord.Permissions(administrator=True)


def test_cog_is_a_commands_cog() -> None:
    assert isinstance(make_cog(), commands.Cog)


async def test_non_guild_invocation_is_denied_before_store_access() -> None:
    store = RecordingStore()
    cog = make_cog(store)
    interaction = FakeInteraction(
        guild=None,
        user=FakeUser(id=99),
    )

    await run_settings(cog, interaction)

    sent = interaction.response.sent[-1]
    assert sent.content == SERVER_ONLY_MESSAGE
    assert sent.ephemeral is True
    assert store.calls == []


async def test_anyone_but_the_owner_is_denied_before_store_access() -> None:
    store = RecordingStore()
    cog = make_cog(store)
    server = guild(TEXT_CHANNEL)
    interaction = other_interaction(server)

    await run_settings(cog, interaction)

    sent = interaction.response.sent[-1]
    assert sent.content == OWNER_ONLY_MESSAGE
    assert sent.ephemeral is True
    assert store.calls == []


async def test_load_failure_sends_fixed_ephemeral_without_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Given: the policy cannot be loaded for a guild.
    caplog.set_level(logging.WARNING, logger="rosetta.settings.cog")
    store = RecordingStore(
        get_error=GuildPolicyLoadError(Path("/secret/guild-policies.json"), "bad json")
    )
    cog = make_cog(store)
    server = guild(TEXT_CHANNEL)
    interaction = owner_interaction(server)

    # When: the command runs.
    await run_settings(cog, interaction)

    # Then: the reply is fixed, ephemeral, and the reason only reaches the log.
    sent = interaction.response.sent[-1]
    assert sent.content == SETTINGS_UNAVAILABLE_MESSAGE
    assert sent.ephemeral is True
    assert "/secret" not in (sent.content or "")
    assert store.calls == [("get", 10)]
    assert any(
        "bad json" in str(record.exc_info[1])
        for record in caplog.records
        if record.exc_info is not None
    )


async def test_opens_ephemeral_view_with_the_current_policy() -> None:
    server = guild(TEXT_CHANNEL)
    store = RecordingStore(
        policy=GuildPolicy(enabled=True, channel_ids=frozenset({20}))
    )
    cog = make_cog(store)
    interaction = owner_interaction(server)

    await run_settings(cog, interaction)

    sent = interaction.response.sent[-1]
    assert sent.ephemeral is True
    assert isinstance(sent.view, SettingsView)
    assert sent.view.timeout == 300
    assert sent.content is None
    assert "**On**" in view_text(sent.view)
    assert "<#20>" in view_text(sent.view)
    assert mentions_none(sent.allowed_mentions)
    assert store.calls == [("get", 10)]


async def test_unknown_owner_is_denied_before_store_access() -> None:
    store = RecordingStore()
    bot = FakeBot()
    bot.error = TimeoutError()
    interaction = owner_interaction(guild(TEXT_CHANNEL))

    await run_settings(make_cog(store, bot), interaction)

    (sent,) = interaction.response.sent
    assert sent.content == SETTINGS_UNAVAILABLE_MESSAGE
    assert store.calls == []
