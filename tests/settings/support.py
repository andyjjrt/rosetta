"""Fakes shared by the settings tests."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

import discord

from rosetta.settings.policy import GuildPolicy


@dataclass(slots=True)
class FakeUser:
    id: int


@dataclass(frozen=True, slots=True)
class FakeChannel:
    id: int
    name: str
    type: discord.ChannelType


@dataclass(slots=True)
class FakeGuild:
    id: int
    channels: dict[int, FakeChannel]

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.channels.get(channel_id)


@dataclass(frozen=True, slots=True)
class SentMessage:
    content: str | None
    ephemeral: bool
    view: discord.ui.LayoutView | None
    allowed_mentions: discord.AllowedMentions | None


@dataclass(frozen=True, slots=True)
class EditedMessage:
    content: str | None
    view: discord.ui.LayoutView | None
    allowed_mentions: discord.AllowedMentions | None


@dataclass(slots=True)
class FakeResponse:
    sent: list[SentMessage] = field(default_factory=list)
    edited: list[EditedMessage] = field(default_factory=list)

    async def send_message(
        self,
        content: str | None = None,
        *,
        ephemeral: bool = False,
        view: discord.ui.LayoutView | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        self.sent.append(SentMessage(content, ephemeral, view, allowed_mentions))

    async def edit_message(
        self,
        *,
        content: str | None = None,
        view: discord.ui.LayoutView | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        self.edited.append(EditedMessage(content, view, allowed_mentions))


@dataclass(slots=True)
class FakeInteraction:
    guild: FakeGuild | None
    user: FakeUser
    response: FakeResponse = field(default_factory=FakeResponse)
    original_edits: list[EditedMessage] = field(default_factory=list)

    async def edit_original_response(
        self,
        *,
        view: discord.ui.LayoutView | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        self.original_edits.append(EditedMessage(None, view, allowed_mentions))


class RecordingStore:
    def __init__(
        self,
        policy: GuildPolicy | None = None,
        *,
        get_error: Exception | None = None,
        mutation_error: Exception | None = None,
    ) -> None:
        self.policy = policy or GuildPolicy(enabled=False, channel_ids=frozenset())
        self.get_error = get_error
        self.mutation_error = mutation_error
        self.calls: list[tuple[Any, ...]] = []

    async def get(self, guild_id: int) -> GuildPolicy:
        self.calls.append(("get", guild_id))
        if self.get_error is not None:
            raise self.get_error
        return self.policy

    async def set_enabled(self, guild_id: int, *, enabled: bool) -> None:
        self.calls.append(("set_enabled", guild_id, enabled))
        if self.mutation_error is not None:
            raise self.mutation_error
        self.policy = GuildPolicy(enabled=enabled, channel_ids=self.policy.channel_ids)

    async def update_channels(
        self,
        guild_id: int,
        *,
        add: Collection[int] = (),
        remove: Collection[int] = (),
    ) -> None:
        self.calls.append(("update_channels", guild_id, set(add), set(remove)))
        if self.mutation_error is not None:
            raise self.mutation_error
        self.policy = GuildPolicy(
            enabled=self.policy.enabled,
            channel_ids=(self.policy.channel_ids | frozenset(add)) - frozenset(remove),
        )


def guild(*channels: FakeChannel) -> FakeGuild:
    return FakeGuild(id=10, channels={channel.id: channel for channel in channels})


def owner_interaction(server: FakeGuild | None) -> FakeInteraction:
    return FakeInteraction(server, FakeUser(id=99))


def other_interaction(server: FakeGuild | None) -> FakeInteraction:
    return FakeInteraction(server, FakeUser(id=13))


def view_text(view: discord.ui.LayoutView) -> str:
    return "\n".join(
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


def mentions_none(value: discord.AllowedMentions | None) -> bool:
    return (
        value is not None
        and value.everyone is False
        and value.users is False
        and value.roles is False
        and value.replied_user is False
    )
