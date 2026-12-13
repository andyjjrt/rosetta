"""Contract tests for the settings view."""

from __future__ import annotations

import logging
from pathlib import Path

import discord
import pytest

from rosetta.settings.policy import (
    GuildPolicy,
    GuildPolicyLoadError,
    GuildPolicyStore,
)
from rosetta.settings.view import (
    CHANNEL_TYPES,
    SETTINGS_UNAVAILABLE_MESSAGE,
    SettingsView,
)
from tests.settings.support import (
    FakeChannel,
    FakeGuild,
    FakeInteraction,
    FakePermissions,
    FakeUser,
    RecordingStore,
    admin_interaction,
    guild,
    mentions_none,
    non_admin_interaction,
)

pytestmark = pytest.mark.anyio

TEXT = discord.ChannelType.text
USAGE_SENTENCE = (
    "Members mention the assistant in an allowed channel, and threads follow "
    "their parent."
)
TEXT_CHANNEL = FakeChannel(id=20, name="general", type=TEXT)


def make_view(
    store: RecordingStore,
    server: object,
    *,
    policy: GuildPolicy | None = None,
    user: FakeUser | None = None,
) -> SettingsView:
    return SettingsView(
        store=store,
        guild=server,  # type: ignore[arg-type]
        user=user or FakeUser(id=99),
        policy=policy or GuildPolicy(enabled=False, channel_ids=frozenset()),
    )


async def open_view(
    store: GuildPolicyStore, server: object, *, user: FakeUser | None = None
) -> SettingsView:
    return SettingsView(
        store=store,
        guild=server,  # type: ignore[arg-type]
        user=user or FakeUser(id=99),
        policy=await store.get(10),
    )


async def test_view_has_a_300_second_timeout_and_batch_text_selects() -> None:
    view = make_view(RecordingStore(), guild())

    assert view.timeout == 300

    selects = [
        item for item in view.children if isinstance(item, discord.ui.ChannelSelect)
    ]
    assert {select.custom_id for select in selects} == {
        "settings_add_channels",
        "settings_remove_channels",
    }
    assert all(select.max_values == 25 for select in selects)
    assert all(select.channel_types == list(CHANNEL_TYPES) for select in selects)

    buttons = {
        item.custom_id: item
        for item in view.children
        if isinstance(item, discord.ui.Button)
    }
    assert set(buttons) == {"settings_enable", "settings_disable"}
    assert buttons["settings_enable"].disabled is False
    assert buttons["settings_disable"].disabled is True


async def test_render_text_reports_status_usage_and_zero_channel_warning() -> None:
    disabled = make_view(RecordingStore(), guild())
    text = disabled.render_text()
    assert "**Assistant settings**" in text
    assert "Status: **Disabled**" in text
    assert "Allowed channels: none" in text
    assert USAGE_SENTENCE in text
    assert "mentions will not be handled" not in text

    enabled = make_view(
        RecordingStore(),
        guild(),
        policy=GuildPolicy(enabled=True, channel_ids=frozenset()),
    )
    assert "Status: **Enabled**" in enabled.render_text()
    assert "mentions will not be handled" in enabled.render_text()


async def test_enable_and_disable_persist_and_refresh(tmp_path: Path) -> None:
    # Given: a disabled guild and a view opened by its administrator.
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    server = guild()
    view = await open_view(store, server)
    interaction = admin_interaction(server)

    # When: the administrator enables and then disables the assistant.
    await view.enable(interaction)
    assert (await store.get(10)).enabled is True
    assert "Status: **Enabled**" in view.render_text()
    assert interaction.response.edited
    assert mentions_none(interaction.response.edited[-1].allowed_mentions)

    await view.disable(admin_interaction(server))
    assert (await store.get(10)).enabled is False
    assert "Status: **Disabled**" in view.render_text()


async def test_add_and_remove_text_channels_are_filtered_escaped_and_idempotent(
    tmp_path: Path,
) -> None:
    # Given: two text channels and one voice channel.
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    server = guild(
        FakeChannel(id=20, name="general", type=TEXT),
        FakeChannel(id=30, name="team_*ops*", type=TEXT),
        FakeChannel(id=40, name="voice", type=discord.ChannelType.voice),
    )
    view = await open_view(store, server)
    interaction = admin_interaction(server)
    await view.enable(interaction)

    # When: the same full selection is added twice and then partially removed.
    await view.add_channels(interaction, tuple(server.channels.values()))
    await view.add_channels(interaction, tuple(server.channels.values()))
    assert (await store.get(10)).channel_ids == frozenset({20, 30})

    text = view.render_text()
    assert "`#general` (`20`)" in text
    assert "`#team\\_\\*ops\\*` (`30`)" in text

    await view.remove_channels(
        interaction,
        (server.channels[20], server.channels[20], server.channels[40]),
    )
    assert (await store.get(10)).channel_ids == frozenset({30})
    assert "general" not in view.render_text()


async def test_channel_names_are_escaped_and_missing_channels_render_by_id() -> None:
    view = make_view(
        RecordingStore(),
        guild(
            FakeChannel(id=20, name="general", type=TEXT),
            FakeChannel(id=50, name="@everyone", type=TEXT),
        ),
        policy=GuildPolicy(enabled=True, channel_ids=frozenset({20, 50, 99})),
    )

    text = view.render_text()
    assert "`#general` (`20`)" in text
    assert "@\u200beveryone" in text
    assert "@everyone" not in text
    assert "channel `99`" in text


async def test_callbacks_read_before_and_after_each_change() -> None:
    store = RecordingStore()
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)
    interaction = admin_interaction(server)

    await view.enable(interaction)
    assert store.calls == [
        ("get", 10),
        ("set_enabled", 10, True),
        ("get", 10),
    ]

    store.calls.clear()
    await view.add_channels(interaction, (TEXT_CHANNEL,))
    assert store.calls == [
        ("get", 10),
        ("add_channel", 10, 20),
        ("get", 10),
    ]

    store.calls.clear()
    await view.remove_channels(interaction, (TEXT_CHANNEL,))
    assert store.calls == [
        ("get", 10),
        ("remove_channel", 10, 20),
        ("get", 10),
    ]


async def test_stale_view_preserves_external_changes(tmp_path: Path) -> None:
    # Given: an open stale view while another actor enables and allows a channel.
    store = GuildPolicyStore(tmp_path / "guild-policies.json")
    server = guild(FakeChannel(id=30, name="ops", type=TEXT))
    view = await open_view(store, server)
    await store.set_enabled(10, enabled=True)
    await store.add_channel(10, 30)

    # When: the stale view toggles the policy off.
    await view.disable(admin_interaction(server))

    # Then: the external channel survives and the displayed state is refreshed.
    policy = await store.get(10)
    assert policy.enabled is False
    assert policy.channel_ids == frozenset({30})
    assert "`#ops` (`30`)" in view.render_text()


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("enable", ()),
        ("disable", ()),
        ("add_channels", ((TEXT_CHANNEL,),)),
        ("remove_channels", ((TEXT_CHANNEL,),)),
    ],
)
async def test_every_callback_rechecks_administrator_without_store_access(
    method: str, args: tuple[object, ...]
) -> None:
    store = RecordingStore()
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)
    interaction = non_admin_interaction(server)

    await getattr(view, method)(interaction, *args)

    sent = interaction.response.sent[-1]
    assert sent.ephemeral is True
    assert sent.content == "Only server administrators can change settings."
    assert store.calls == []


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("enable", ()),
        ("disable", ()),
        ("add_channels", ((TEXT_CHANNEL,),)),
        ("remove_channels", ((TEXT_CHANNEL,),)),
    ],
)
async def test_every_callback_requires_a_guild(
    method: str, args: tuple[object, ...]
) -> None:
    store = RecordingStore()
    view = make_view(store, guild(TEXT_CHANNEL))
    interaction = FakeInteraction(
        guild=None,
        user=FakeUser(id=99),
        permissions=FakePermissions(administrator=True),
    )

    await getattr(view, method)(interaction, *args)

    sent = interaction.response.sent[-1]
    assert sent.ephemeral is True
    assert sent.content == "Settings are only available in a server."
    assert store.calls == []


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("enable", ()),
        ("disable", ()),
        ("add_channels", ((TEXT_CHANNEL,),)),
        ("remove_channels", ((TEXT_CHANNEL,),)),
    ],
)
async def test_every_callback_rechecks_the_invoker_without_store_access(
    method: str, args: tuple[object, ...]
) -> None:
    store = RecordingStore()
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)
    intruder = FakeInteraction(
        guild=server,
        user=FakeUser(id=100),
        permissions=FakePermissions(administrator=True),
    )

    await getattr(view, method)(intruder, *args)

    sent = intruder.response.sent[-1]
    assert sent.ephemeral is True
    assert "Only the administrator who opened" in (sent.content or "")
    assert store.calls == []


async def test_view_is_invoker_only() -> None:
    store = RecordingStore()
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)

    invoker = FakeInteraction(
        guild=server,
        user=FakeUser(id=99),
        permissions=FakePermissions(administrator=True),
    )
    assert await view.interaction_check(invoker) is True

    intruder = FakeInteraction(
        guild=server,
        user=FakeUser(id=100),
        permissions=FakePermissions(administrator=True),
    )
    assert await view.interaction_check(intruder) is False
    sent = intruder.response.sent[-1]
    assert sent.ephemeral is True
    assert "Only the administrator who opened" in (sent.content or "")
    assert mentions_none(sent.allowed_mentions)
    assert store.calls == []


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("enable", ()),
        ("disable", ()),
        ("add_channels", ((TEXT_CHANNEL,),)),
        ("remove_channels", ((TEXT_CHANNEL,),)),
    ],
)
async def test_save_failure_sends_fixed_ephemeral_without_path(
    method: str,
    args: tuple[object, ...],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Given: every save attempt fails with an OSError that names a path.
    caplog.set_level(logging.WARNING, logger="rosetta.settings.view")
    store = RecordingStore(
        mutation_error=OSError("disk full at /secret/guild-policies.json")
    )
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)
    interaction = admin_interaction(server)

    # When: the callback attempts the change.
    await getattr(view, method)(interaction, *args)

    # Then: the admin sees only the fixed message and the reason stays in the log.
    sent = interaction.response.sent[-1]
    assert sent.content == SETTINGS_UNAVAILABLE_MESSAGE
    assert sent.ephemeral is True
    assert "/secret" not in (sent.content or "")
    assert interaction.response.edited == []
    assert any(
        "disk full" in str(record.exc_info[1])
        for record in caplog.records
        if record.exc_info is not None
    )


async def test_load_failure_on_callback_sends_fixed_ephemeral_without_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Given: reading the policy fails before the mutation.
    caplog.set_level(logging.WARNING, logger="rosetta.settings.view")
    store = RecordingStore(
        get_error=GuildPolicyLoadError(Path("/secret/guild-policies.json"), "bad json")
    )
    server = guild(TEXT_CHANNEL)
    view = make_view(store, server)
    interaction = admin_interaction(server)

    # When: the administrator presses enable.
    await view.enable(interaction)

    # Then: the reply is fixed and ephemeral, and the reason is logged.
    sent = interaction.response.sent[-1]
    assert sent.content == SETTINGS_UNAVAILABLE_MESSAGE
    assert sent.ephemeral is True
    assert "/secret" not in (sent.content or "")
    assert interaction.response.edited == []
    assert any(
        "bad json" in str(record.exc_info[1])
        for record in caplog.records
        if record.exc_info is not None
    )


async def test_long_channel_list_stays_under_the_discord_limit() -> None:
    channels = {
        number: FakeChannel(id=number, name="long-channel-name-" * 5, type=TEXT)
        for number in range(10**18, 10**18 + 80)
    }
    view = make_view(
        RecordingStore(),
        FakeGuild(id=10, channels=channels),
        policy=GuildPolicy(enabled=True, channel_ids=frozenset(channels)),
    )

    text = view.render_text()

    assert len(text) <= 2000
    assert " more" in text


@pytest.mark.parametrize(
    "kind",
    [
        discord.ChannelType.news,
        discord.ChannelType.forum,
        discord.ChannelType.media,
    ],
)
async def test_parents_of_threads_can_be_allowed(
    kind: discord.ChannelType,
) -> None:
    channel = FakeChannel(id=70, name="posts", type=kind)
    view = make_view(RecordingStore(), FakeGuild(id=10, channels={70: channel}))

    assert view._allowed_channel_ids([channel]) == (70,)
