"""Contract tests for the settings view."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import discord
import pytest

from rosetta.settings.policy import GuildPolicy, GuildPolicyLoadError, GuildPolicyStore
from rosetta.settings.view import (
    CHANNEL_TYPES,
    SELECT_LIMIT,
    SETTINGS_UNAVAILABLE_MESSAGE,
    SettingsView,
)
from tests.settings.support import (
    FakeChannel,
    FakeGuild,
    FakeUser,
    RecordingStore,
    guild,
    mentions_none,
    other_interaction,
    owner_interaction,
    view_text,
)

pytestmark = pytest.mark.anyio

TEXT = discord.ChannelType.text
GENERAL = FakeChannel(id=20, name="general", type=TEXT)
OPS = FakeChannel(id=30, name="ops", type=TEXT)

type Change = Callable[[SettingsView, Any], Awaitable[None]]
CHANGES: list[Change] = [
    lambda view, interaction: view.toggle(interaction),
    lambda view, interaction: view.update_channels(interaction, add={20}),
    lambda view, interaction: view.update_channels(interaction, remove={20}),
]
every_change = pytest.mark.parametrize("change", CHANGES, ids=["toggle", "add", "rm"])


def make_view(
    store: Any, server: FakeGuild, *, enabled: bool = False, channels: Any = ()
) -> SettingsView:
    return SettingsView(
        store=store,
        guild=server,
        user=FakeUser(id=99),
        policy=GuildPolicy(enabled=enabled, channel_ids=frozenset(channels)),
    )


def buttons(view: SettingsView) -> dict[str | None, discord.ui.Button[Any]]:
    return {
        item.label: item
        for item in view.walk_children()
        if isinstance(item, discord.ui.Button)
    }


def selects(view: SettingsView) -> list[discord.ui.ChannelSelect[Any]]:
    return [
        item
        for item in view.walk_children()
        if isinstance(item, discord.ui.ChannelSelect)
    ]


async def choose(
    select: discord.ui.ChannelSelect[Any], interaction: Any, *channels: FakeChannel
) -> None:
    select._values = list(channels)  # type: ignore[assignment]
    await select.callback(interaction)


async def test_view_uses_components_v2_and_fits_discord_limits() -> None:
    channels = {
        number: FakeChannel(id=number, name="x", type=TEXT)
        for number in range(10**18, 10**18 + 300)
    }
    view = make_view(
        RecordingStore(),
        FakeGuild(id=10, channels=channels),
        enabled=True,
        channels=[*channels, 5],
    )

    assert view.has_components_v2()
    assert view.timeout == 300
    assert view.content_length() <= 4000
    assert view.total_children_count <= 40
    assert " more" in view_text(view)
    view.to_components()


async def test_state_is_explained() -> None:
    off = make_view(RecordingStore(), guild(GENERAL), channels=[20])
    assert "**Off**" in view_text(off)
    assert set(buttons(off)) == {"Turn on"}

    no_channel = make_view(RecordingStore(), guild(GENERAL), enabled=True)
    assert "no channel is allowed" in view_text(no_channel)
    assert "None yet" in view_text(no_channel)

    on = make_view(RecordingStore(), guild(GENERAL), enabled=True, channels=[20])
    assert "🟢 **On**" in view_text(on)
    assert "Allowed channels (1)\n<#20>" in view_text(on)
    assert set(buttons(on)) == {"Turn off"}


async def test_toggle_persists_and_redraws(tmp_path: Path) -> None:
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    server = guild(GENERAL)
    view = make_view(store, server)
    interaction = owner_interaction(server)

    await buttons(view)["Turn on"].callback(interaction)
    assert (await store.get(10)).enabled is True
    edited = interaction.response.edited[-1]
    assert edited.view is view
    assert edited.content is None
    assert mentions_none(edited.allowed_mentions)

    await buttons(view)["Turn off"].callback(owner_interaction(server))
    assert (await store.get(10)).enabled is False


async def test_menu_shows_the_allowed_channels_and_sets_them(tmp_path: Path) -> None:
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    await store.update_channels(10, add={20})
    server = guild(GENERAL, OPS)
    view = make_view(store, server, channels=[20])

    (select,) = selects(view)
    assert select.min_values == 0
    assert select.channel_types == list(CHANNEL_TYPES)
    assert [value.id for value in select.default_values] == [20]

    await choose(select, owner_interaction(server), OPS)
    assert (await store.get(10)).channel_ids == {30}
    assert [value.id for value in selects(view)[0].default_values] == [30]

    await choose(selects(view)[0], owner_interaction(server))
    assert (await store.get(10)).channel_ids == frozenset()


async def test_stale_menu_keeps_a_change_made_elsewhere(tmp_path: Path) -> None:
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    await store.update_channels(10, add={20})
    server = guild(GENERAL, OPS, FakeChannel(id=40, name="new", type=TEXT))
    view = make_view(store, server, channels=[20])
    await store.update_channels(10, add={40})

    await choose(selects(view)[0], owner_interaction(server), OPS)

    assert (await store.get(10)).channel_ids == {30, 40}


async def test_more_channels_than_one_menu_holds(tmp_path: Path) -> None:
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    channels = {
        number: FakeChannel(id=number, name="x", type=TEXT)
        for number in range(1, SELECT_LIMIT + 2)
    }
    allowed = set(range(1, SELECT_LIMIT + 1))
    await store.update_channels(10, add=allowed)
    server = FakeGuild(id=10, channels=channels)
    view = make_view(store, server, channels=allowed)

    add, _ = selects(view)
    await choose(add, owner_interaction(server), channels[SELECT_LIMIT + 1])
    assert len((await store.get(10)).channel_ids) == SELECT_LIMIT + 1

    _, remove = selects(view)
    await choose(remove, owner_interaction(server), channels[1], channels[2])
    assert (await store.get(10)).channel_ids == set(channels) - {1, 2}
    assert len(selects(view)) == 1


async def test_deleted_channels_can_be_cleaned_up(tmp_path: Path) -> None:
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    await store.update_channels(10, add={20, 98, 99})
    server = guild(GENERAL)
    view = make_view(store, server, channels=[20, 98, 99])

    assert "no longer exist: 2" in view_text(view)
    assert [value.id for value in selects(view)[0].default_values] == [20]

    await buttons(view)["Clean up"].callback(owner_interaction(server))
    assert (await store.get(10)).channel_ids == {20}
    assert "Clean up" not in buttons(view)


@pytest.mark.parametrize("kind", CHANNEL_TYPES)
async def test_parents_of_threads_can_be_allowed(kind: discord.ChannelType) -> None:
    posts = FakeChannel(id=70, name="posts", type=kind)
    voice = FakeChannel(id=71, name="voice", type=discord.ChannelType.voice)
    store = RecordingStore()
    server = guild(posts, voice)

    await choose(
        selects(make_view(store, server))[0], owner_interaction(server), posts, voice
    )

    assert store.policy.channel_ids == {70}


async def test_only_the_person_who_opened_it_can_use_it() -> None:
    server = guild(GENERAL)
    view = make_view(RecordingStore(), server)
    intruder = other_interaction(server)

    assert await view.interaction_check(owner_interaction(server)) is True  # type: ignore[arg-type]
    assert await view.interaction_check(intruder) is False  # type: ignore[arg-type]
    (sent,) = intruder.response.sent
    assert "Only the person who opened" in (sent.content or "")
    assert sent.ephemeral is True
    assert mentions_none(sent.allowed_mentions)


@every_change
@pytest.mark.parametrize(
    "errors",
    [
        {"mutation_error": OSError("disk full at /secret/file")},
        {"get_error": GuildPolicyLoadError(Path("/secret/file"), "disk full")},
    ],
)
async def test_failure_shows_a_fixed_message_and_logs_the_reason(
    change: Change, errors: dict[str, Exception], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="rosetta.settings.view")
    server = guild(GENERAL)
    interaction = owner_interaction(server)

    await change(make_view(RecordingStore(**errors), server), interaction)

    sent = interaction.response.sent[-1]
    assert sent.content == SETTINGS_UNAVAILABLE_MESSAGE
    assert sent.ephemeral is True
    assert interaction.response.edited == []
    assert "disk full" in caplog.text


async def test_expired_view_is_disabled_on_screen() -> None:
    server = guild(GENERAL)
    view = make_view(RecordingStore(), server, enabled=True, channels=[20])
    opened = owner_interaction(server)
    view.bind(opened)  # type: ignore[arg-type]

    await view.on_timeout()

    assert all(item.disabled for item in (*buttons(view).values(), *selects(view)))
    assert "Expired" in view_text(view)
    assert mentions_none(opened.original_edits[-1].allowed_mentions)
