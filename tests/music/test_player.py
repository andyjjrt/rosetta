"""Unit tests for rosetta.music.player."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from rosetta.music.player import RosettaPlayer


@dataclass
class _FakeTrack:
    track_id: str = "encoded-1"
    title: str = "Song 1"
    author: str = "Artist 1"
    length: int = 180_000
    uri: str | None = "https://example.com/1"
    thumbnail: str | None = None
    original: Any = None


@dataclass
class _FakeNode:
    _identifier: str
    _session_id: str | None = "sess-1"
    _available: bool = True
    _log: Any = None
    _players: dict[int, Any] = field(default_factory=dict)
    send_calls: list[dict[str, Any]] = field(default_factory=list)
    fail_on_patch: bool = False

    @property
    def is_connected(self) -> bool:
        return self._available

    async def send(self, **kwargs: Any) -> Any:
        self.send_calls.append(kwargs)
        if (
            self.fail_on_patch
            and kwargs.get("method") == "PATCH"
            and "voice" not in (kwargs.get("data") or {})
        ):
            raise RuntimeError("node rejected patch")
        return None


class _FakeGuild:
    def __init__(self, guild_id: int, channels: dict[int, Any]) -> None:
        self.id = guild_id
        self._channels = channels
        self.voice_changes: list[Any] = []

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)

    async def change_voice_state(self, *, channel: Any = None, **kwargs: Any) -> None:
        self.voice_changes.append(channel)


class _FakeBot:
    def __init__(self) -> None:
        self.dispatched: list[tuple[str, tuple[Any, ...]]] = []

    def dispatch(self, event_name: str, *args: Any) -> None:
        self.dispatched.append((event_name, args))


def _make_player(
    node: _FakeNode,
    *,
    channels: dict[int, Any] | None = None,
) -> tuple[RosettaPlayer, _FakeBot, _FakeGuild]:
    bot = _FakeBot()
    ch1 = SimpleNamespace(id=100)
    ch2 = SimpleNamespace(id=200)
    ch_map = channels if channels is not None else {100: ch1, 200: ch2}
    guild = _FakeGuild(guild_id=1, channels=ch_map)
    ch1.guild = guild
    ch2.guild = guild
    player = RosettaPlayer(bot, ch1, node=node)  # type: ignore[arg-type]
    player._is_connected = True
    player._voice_state = {
        "sessionId": "voice-sess",
        "event": {"token": "tok", "endpoint": "us-east.discord.media"},
    }
    node._players[guild.id] = player
    return player, bot, guild


@pytest.mark.anyio
async def test_unknown_events_ignored_without_error() -> None:
    node = _FakeNode("node-1")
    player, bot, _ = _make_player(node)

    await player._dispatch_event({"type": "BotConnectEvent", "guildId": "1"})
    await player._dispatch_event({"type": "BotDisconnectEvent", "guildId": "1"})
    assert bot.dispatched == []

    # Known event still dispatches.
    track = _FakeTrack()
    player._current = track  # type: ignore[assignment]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "1"})
    assert len(bot.dispatched) == 1
    assert bot.dispatched[0][0] == "lyra_track_start"


@pytest.mark.anyio
async def test_restore_on_node_success_migrates_without_filters() -> None:
    node1 = _FakeNode("node-1", _session_id="sess-1")
    node2 = _FakeNode("node-2", _session_id="sess-2")
    player, _, guild = _make_player(node1)
    track = _FakeTrack()

    await player.restore_on_node(
        node2,  # type: ignore[arg-type]
        track=track,
        position=15_000,
        volume=20,
        paused=False,
    )

    assert player.node is node2
    assert guild.id not in node1._players
    assert node2._players[guild.id] is player
    assert player._player_endpoint_uri == "sessions/sess-2/players"

    # Voice update + state PATCH, and no filters sent.
    assert len(node2.send_calls) == 2
    assert "voice" in node2.send_calls[0]["data"]
    patch_data = node2.send_calls[1]["data"]
    assert patch_data["track"] == {"encoded": "encoded-1"}
    assert patch_data["position"] == 15_000
    assert patch_data["volume"] == 20
    assert patch_data["paused"] is False
    assert "filters" not in patch_data


@pytest.mark.anyio
async def test_restore_on_node_rollback_on_failure() -> None:
    node1 = _FakeNode("node-1", _session_id="sess-1")
    node2 = _FakeNode("node-2", _session_id="sess-2", fail_on_patch=True)
    player, _, guild = _make_player(node1)
    track = _FakeTrack()

    with pytest.raises(RuntimeError, match="node rejected patch"):
        await player.restore_on_node(
            node2,  # type: ignore[arg-type]
            track=track,
            position=15_000,
            volume=20,
            paused=False,
        )

    assert player.node is node1
    assert node1._players[guild.id] is player
    assert guild.id not in node2._players
    assert player._player_endpoint_uri == "sessions/sess-1/players"


@pytest.mark.anyio
async def test_voice_state_update_kick_and_move() -> None:
    node = _FakeNode("node-1")
    player, _, _ = _make_player(node)
    player.cleanup = lambda: None  # type: ignore[method-assign]

    disconnected = 0
    moved_channels: list[Any] = []

    def on_disc() -> None:
        nonlocal disconnected
        disconnected += 1

    player.bind_session(
        on_voice_disconnect=on_disc,
        on_voice_move=moved_channels.append,
    )

    # Move to channel 200
    await player.on_voice_state_update({"session_id": "s1", "channel_id": "200"})
    assert len(moved_channels) == 1
    assert moved_channels[0].id == 200
    assert disconnected == 0

    # Kick (channel_id is None)
    await player.on_voice_state_update({"session_id": "s1", "channel_id": None})
    assert disconnected == 1
