"""Unit tests for rosetta.music.service."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from lava_lyra.exceptions import NodeRestException, TrackLoadError

from rosetta.config import GolalinkSettings
from rosetta.music.models import (
    ActionResult,
    ErrorCode,
    Failure,
    LoopMode,
    MoveResult,
    PlayResult,
    QueueResult,
    RemoveResult,
    SearchResult,
    SkipResult,
)
from rosetta.music.player import RosettaPlayer
from rosetta.music.service import MusicService


@dataclass
class _FakeTrack:
    track_id: str
    title: str
    author: str = "Artist"
    length: int = 120_000
    uri: str | None = "https://example.com/track"
    thumbnail: str | None = None
    original: Any = None


@dataclass
class _FakePlaylist:
    name: str
    tracks: list[_FakeTrack]
    uri: str | None = "https://example.com/playlist"
    thumbnail: str | None = None


class _FakeNode:
    def __init__(
        self, identifier: str = "golalink-1", session_id: str | None = "sess-1"
    ) -> None:
        self._identifier = identifier
        self._session_id = session_id
        self._available = session_id is not None
        self._log = None
        self._players: dict[int, Any] = {}
        self.health_score = 100.0
        self.tracks_by_query: dict[str, Any] = {}
        self.default_tracks: Any = []
        self.send_calls: list[dict[str, Any]] = []
        self.get_tracks_error: Exception | None = None

    @property
    def is_connected(self) -> bool:
        return self._available

    async def get_tracks(self, query: str, **kwargs: Any) -> Any:
        if self.get_tracks_error is not None:
            raise self.get_tracks_error
        if query in self.tracks_by_query:
            return self.tracks_by_query[query]
        return self.default_tracks

    async def send(self, **kwargs: Any) -> Any:
        self.send_calls.append(kwargs)
        return None

    async def disconnect(self) -> None:
        self._available = False
        self._session_id = None


class _FakeNodeManager:
    def __init__(self, nodes: list[_FakeNode]) -> None:
        self.nodes = {n._identifier: n for n in nodes}
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def get_node(self, identifier: str) -> _FakeNode | None:
        return self.nodes.get(identifier)

    def get_available_node(self, *, exclude_id: str | None = None) -> _FakeNode | None:
        for node in self.nodes.values():
            if node._identifier == exclude_id:
                continue
            if node._available and node._session_id:
                return node
        return None

    async def aclose(self) -> None:
        self.closed = True


class _FakePlayer(RosettaPlayer):
    __slots__ = (
        "played_tracks",
        "volume_calls",
        "stopped_count",
        "destroyed_count",
        "play_error",
        "volume_error",
        "play_hook",
    )

    def __init__(self, client: Any, channel: Any, *, node: Any = None) -> None:
        super().__init__(client, channel, node=node)
        self.played_tracks: list[Any] = []
        self.volume_calls: list[int] = []
        self.stopped_count = 0
        self.destroyed_count = 0
        self.play_error: Exception | None = None
        self.volume_error: Exception | None = None
        self.play_hook: Any = None
        self._is_connected = True
        self._voice_state = {
            "sessionId": "voice-sess",
            "event": {"token": "tok", "endpoint": "us-east.discord.media"},
        }

    async def set_volume(self, volume: int) -> None:  # type: ignore[override]
        if self.volume_error is not None:
            raise self.volume_error
        self._volume = volume
        self.volume_calls.append(volume)

    async def play(self, track: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        if self.play_hook is not None:
            await self.play_hook(track)
        if self.play_error is not None:
            raise self.play_error
        self._current = track
        self._last_position = 0
        self._last_update = 0
        self.played_tracks.append(track)
        return track

    async def stop(self) -> None:
        self.stopped_count += 1
        self._current = None

    async def disconnect(self, *, force: bool = False) -> None:
        self._is_connected = False
        self.channel = None  # type: ignore[assignment]

    async def destroy(self) -> None:
        self.destroyed_count += 1
        await super().destroy()


class _FakeVoiceChannel(discord.VoiceChannel):
    """Lightweight subclass of discord.VoiceChannel for isinstance checks."""

    def __init__(
        self,
        channel_id: int,
        guild: Any,
        *,
        can_connect: bool = True,
        can_speak: bool = True,
        connect_delay: float = 0.0,
        connect_error: Exception | None = None,
    ) -> None:
        self.id = channel_id
        self.guild = guild
        self._can_connect = can_connect
        self._can_speak = can_speak
        self._connect_delay = connect_delay
        self._connect_error = connect_error
        self.connect_calls = 0
        self.created_players: list[_FakePlayer] = []

    def permissions_for(self, _member: Any) -> Any:
        return SimpleNamespace(connect=self._can_connect, speak=self._can_speak)

    async def connect(self, *, cls: Any = _FakePlayer, **kwargs: Any) -> Any:  # type: ignore[override]
        self.connect_calls += 1
        if self._connect_delay > 0:
            await asyncio.sleep(self._connect_delay)
        if self._connect_error is not None:
            raise self._connect_error
        player = cls(self.guild._bot, self)
        player._node._players[self.guild.id] = player
        self.created_players.append(player)
        return player


class _FakeGuild:
    def __init__(self, guild_id: int, bot: Any) -> None:
        self.id = guild_id
        self._bot = bot
        self.me = SimpleNamespace(id=999)
        self.members: dict[int, Any] = {}
        self.channels: dict[int, Any] = {}

    def get_member(self, user_id: int) -> Any:
        return self.members.get(user_id)

    async def fetch_member(self, user_id: int) -> Any:
        member = self.members.get(user_id)
        if member is None:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "member"
            )
        return member

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)


class _FakeBot:
    def __init__(self) -> None:
        self.channels: dict[int, Any] = {}
        self.listeners: dict[str, list[Any]] = {}

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        ch = self.channels.get(channel_id)
        if ch is None:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "channel"
            )
        return ch

    def add_listener(self, func: Any, name: str) -> None:
        self.listeners.setdefault(name, []).append(func)

    def remove_listener(self, func: Any, name: str) -> None:
        items = self.listeners.get(name, [])
        if func in items:
            items.remove(func)

    def dispatch(self, event_name: str, *args: Any) -> None:
        for listener in list(self.listeners.get(f"on_{event_name}", [])):
            asyncio.create_task(listener(*args))


def _make_settings() -> GolalinkSettings:
    return GolalinkSettings(
        _env_file=None,  # type: ignore[call-arg]
        URLS=["http://127.0.0.1:2333"],
        PASSWORD="secret",
    )


def _setup_env(
    *,
    recovery_timeout: float = 0.2,
    nodes: list[_FakeNode] | None = None,
) -> tuple[
    MusicService, _FakeBot, _FakeGuild, _FakeVoiceChannel, _FakeVoiceChannel, _FakeNode
]:
    bot = _FakeBot()
    guild = _FakeGuild(10, bot)
    vc1 = _FakeVoiceChannel(100, guild)
    vc2 = _FakeVoiceChannel(200, guild)
    guild.channels[100] = vc1
    guild.channels[200] = vc2
    bot.channels[100] = vc1
    bot.channels[200] = vc2
    guild.members[42] = SimpleNamespace(id=42, voice=SimpleNamespace(channel=vc1))

    node = nodes[0] if nodes else _FakeNode()
    node_mgr = _FakeNodeManager(nodes if nodes is not None else [node])
    service = MusicService(
        bot,  # type: ignore[arg-type]
        _make_settings(),
        volume=20,
        recovery_timeout=recovery_timeout,
        recovery_poll_interval=0.01,
        node_manager=node_mgr,  # type: ignore[arg-type]
        player_cls=_FakePlayer,
    )
    return service, bot, guild, vc1, vc2, node


@pytest.mark.anyio
async def test_play_text_takes_only_first_result_and_sets_volume_once() -> None:
    service, _, _, vc1, _, node = _setup_env()
    t1 = _FakeTrack("id-1", "First")
    t2 = _FakeTrack("id-2", "Second")
    node.tracks_by_query["lofi beats"] = [t1, t2]

    res1 = await service.play(user_id=42, voice_channel_id=100, url="lofi beats")
    assert isinstance(res1, PlayResult)
    assert res1.status == "started"
    assert res1.title == "First"
    assert res1.enqueued == 1

    player = vc1.created_players[0]
    assert player.volume_calls == [20]
    assert player.filters.empty is True

    # Second play reuses player and does not call set_volume again.
    res2 = await service.play(user_id=42, voice_channel_id=100, url="lofi beats")
    assert isinstance(res2, PlayResult)
    assert res2.status == "queued"
    assert player.volume_calls == [20]

    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult)
    assert q.now_playing is not None and q.now_playing.title == "First"
    assert q.total == 1

    await service.aclose()


@pytest.mark.anyio
async def test_play_playlist_top_shuffle_and_loop_none_preserves_mode() -> None:
    service, _, _, _, _, node = _setup_env()
    t1 = _FakeTrack("id-1", "One")
    t2 = _FakeTrack("id-2", "Two")
    t3 = _FakeTrack("id-3", "Three")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("My List", [t1, t2])
    node.tracks_by_query["https://example.com/3"] = [t3]

    res = await service.play(
        user_id=42,
        voice_channel_id=100,
        url="https://example.com/pl",
        loop=LoopMode.QUEUE,
    )
    assert isinstance(res, PlayResult)
    assert res.enqueued == 2
    assert res.title == "My List"

    res2 = await service.play(
        user_id=42,
        voice_channel_id=100,
        url="https://example.com/3",
        top=True,
        loop=None,
    )
    assert isinstance(res2, PlayResult)
    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult)
    assert q.loop is LoopMode.QUEUE
    assert [t.title for t in q.upcoming] == ["Three", "Two"]

    await service.aclose()


@pytest.mark.anyio
async def test_every_error_code_and_nothing_changed_on_failure() -> None:
    service, bot, guild, vc1, vc2, node = _setup_env()

    # 1. CHANNEL_NOT_FOUND
    res = await service.play(user_id=42, voice_channel_id=9999, url="song")
    assert isinstance(res, Failure) and res.code is ErrorCode.CHANNEL_NOT_FOUND

    # 2. NOT_VOICE_CHANNEL
    bot.channels[300] = SimpleNamespace(id=300, guild=guild)
    res = await service.play(user_id=42, voice_channel_id=300, url="song")
    assert isinstance(res, Failure) and res.code is ErrorCode.NOT_VOICE_CHANNEL

    # 3. USER_NOT_IN_CHANNEL (not in guild / wrong channel)
    res = await service.play(user_id=777, voice_channel_id=100, url="song")
    assert isinstance(res, Failure) and res.code is ErrorCode.USER_NOT_IN_CHANNEL
    res = await service.play(user_id=42, voice_channel_id=200, url="song")
    assert isinstance(res, Failure) and res.code is ErrorCode.USER_NOT_IN_CHANNEL

    # 4. BOT_PERMISSION_DENIED
    vc1._can_speak = False
    res = await service.play(user_id=42, voice_channel_id=100, url="song")
    assert isinstance(res, Failure) and res.code is ErrorCode.BOT_PERMISSION_DENIED
    vc1._can_speak = True

    # 5. NOT_PLAYING
    for call in (
        service.skip(user_id=42, voice_channel_id=100),
        service.stop(user_id=42, voice_channel_id=100),
        service.shuffle(user_id=42, voice_channel_id=100),
        service.set_loop(user_id=42, voice_channel_id=100, loop=LoopMode.ONE),
    ):
        r = await call
        assert isinstance(r, Failure) and r.code is ErrorCode.NOT_PLAYING

    # 6. NO_TRACKS_FOUND (empty and TrackLoadError) - no half-open session created
    node.default_tracks = []
    res = await service.play(user_id=42, voice_channel_id=100, url="nothing")
    assert isinstance(res, Failure) and res.code is ErrorCode.NO_TRACKS_FOUND
    assert vc1.connect_calls == 0

    node.get_tracks_error = TrackLoadError("broken url")
    res = await service.play(
        user_id=42, voice_channel_id=100, url="https://bad.example/x"
    )
    assert isinstance(res, Failure) and res.code is ErrorCode.NO_TRACKS_FOUND
    assert vc1.connect_calls == 0
    node.get_tracks_error = None

    # 7. BACKEND_UNAVAILABLE (node error)
    node.get_tracks_error = NodeRestException("500")
    res = await service.search("test")
    assert isinstance(res, Failure) and res.code is ErrorCode.BACKEND_UNAVAILABLE
    node.get_tracks_error = None

    # Start playing in vc1
    t1 = _FakeTrack("id-1", "Track 1")
    t2 = _FakeTrack("id-2", "Track 2")
    node.default_tracks = [t1]
    assert isinstance(
        await service.play(user_id=42, voice_channel_id=100, url="t1"), PlayResult
    )
    node.default_tracks = [t2]
    assert isinstance(
        await service.play(user_id=42, voice_channel_id=100, url="t2"), PlayResult
    )

    # 8. PLAYER_CHANNEL_CONFLICT (user moves to vc2 while bot is in vc1)
    guild.members[42] = SimpleNamespace(id=42, voice=SimpleNamespace(channel=vc2))
    res = await service.play(user_id=42, voice_channel_id=200, url="t3")
    assert isinstance(res, Failure) and res.code is ErrorCode.PLAYER_CHANNEL_CONFLICT
    # Queue unchanged
    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult) and q.total == 1

    # Failed skip does not change queue
    guild.members[42] = SimpleNamespace(id=42, voice=SimpleNamespace(channel=vc1))
    player = vc1.created_players[0]
    player.play_error = NodeRestException("boom")
    res = await service.skip(user_id=42, voice_channel_id=100)
    assert isinstance(res, Failure) and res.code is ErrorCode.BACKEND_UNAVAILABLE
    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult)
    assert q.now_playing is not None and q.now_playing.title == "Track 1"
    assert q.total == 1

    await service.aclose()


@pytest.mark.anyio
async def test_simultaneous_first_plays_connect_only_once() -> None:
    service, _, _, vc1, _, node = _setup_env()
    vc1._connect_delay = 0.02
    node.tracks_by_query["song1"] = [_FakeTrack("1", "Song 1")]
    node.tracks_by_query["song2"] = [_FakeTrack("2", "Song 2")]

    r1, r2 = await asyncio.gather(
        service.play(user_id=42, voice_channel_id=100, url="song1"),
        service.play(user_id=42, voice_channel_id=100, url="song2"),
    )
    assert isinstance(r1, PlayResult)
    assert isinstance(r2, PlayResult)
    assert {r1.status, r2.status} == {"started", "queued"}
    assert vc1.connect_calls == 1

    await service.aclose()


@pytest.mark.anyio
async def test_track_end_reasons_and_load_failure_limit_of_5() -> None:
    service, _, _, vc1, _, node = _setup_env()
    tracks = [_FakeTrack(f"id-{i}", f"Track {i}") for i in range(7)]
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", tracks)

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]

    # Ignored reasons do not advance.
    for reason in ("stopped", "replaced", "cleanup"):
        await player._dispatch_event(
            {
                "type": "TrackEndEvent",
                "guildId": "10",
                "track": {"encoded": tracks[0].track_id},
                "reason": reason,
            }
        )
    await asyncio.sleep(0.02)
    assert len(player.played_tracks) == 1

    # 4 load failures advance through tracks 1..4.
    for i in range(4):
        await player._dispatch_event(
            {
                "type": "TrackEndEvent",
                "guildId": "10",
                "track": {"encoded": tracks[i].track_id},
                "reason": "loadFailed",
            }
        )
        await asyncio.sleep(0.01)
    assert player.played_tracks[-1] is tracks[4]
    assert player.destroyed_count == 0

    # 5th consecutive load failure stops and leaves.
    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": tracks[4].track_id},
            "reason": "loadFailed",
        }
    )
    await asyncio.sleep(0.02)
    assert player.destroyed_count == 1
    assert 10 not in service._sessions

    await service.aclose()


@pytest.mark.anyio
async def test_skip_racing_track_end_jumps_only_one_track() -> None:
    service, _, _, vc1, _, node = _setup_env()
    t1, t2, t3 = _FakeTrack("1", "T1"), _FakeTrack("2", "T2"), _FakeTrack("3", "T3")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2, t3])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})

    # Race skip against natural end of t1.
    skip_res, _ = await asyncio.gather(
        service.skip(user_id=42, voice_channel_id=100),
        player._dispatch_event(
            {
                "type": "TrackEndEvent",
                "guildId": "10",
                "track": {"encoded": t1.track_id},
                "reason": "finished",
            }
        ),
    )
    await asyncio.sleep(0.02)
    assert isinstance(skip_res, SkipResult)
    assert skip_res.now_playing is not None
    assert skip_res.now_playing.title == "T2"
    assert player.played_tracks == [t1, t2]

    await service.aclose()


@pytest.mark.anyio
async def test_recovery_on_same_node_waits_for_session_id() -> None:
    service, _, _, vc1, _, node = _setup_env(recovery_timeout=0.3)
    t1, t2 = _FakeTrack("1", "T1"), _FakeTrack("2", "T2")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})
    player._last_position = 42_000
    player._last_update = 0
    player._paused = True

    # Simulate node disconnect with no backup node.
    node._available = False
    node._session_id = None
    await service._on_node_disconnected(node._identifier, False, 1)
    await asyncio.sleep(0.02)

    # NodeConnected fires BEFORE session_id arrives.
    await service._on_node_connected(node._identifier, False, True)
    await asyncio.sleep(0.02)
    assert node.send_calls == []

    # Now op=ready arrives with new session_id.
    node._session_id = "sess-2"
    node._available = True
    await service._on_node_connected(node._identifier, False, True)

    for _ in range(30):
        if len(node.send_calls) >= 2:
            break
        await asyncio.sleep(0.01)

    assert player._player_endpoint_uri == "sessions/sess-2/players"
    assert len(node.send_calls) == 2
    assert "voice" in node.send_calls[0]["data"]
    patch_data = node.send_calls[1]["data"]
    assert patch_data["track"] == {"encoded": "1"}
    assert patch_data["position"] == 42_000
    assert patch_data["volume"] == 20
    assert patch_data["paused"] is True

    # Queue survived!
    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult)
    assert q.total == 1

    await service.aclose()


@pytest.mark.anyio
async def test_recovery_timeout_leaves_voice_and_drops_session() -> None:
    service, _, _, vc1, _, node = _setup_env(recovery_timeout=0.04)
    node.tracks_by_query["t1"] = [_FakeTrack("1", "T1")]

    await service.play(user_id=42, voice_channel_id=100, url="t1")
    player = vc1.created_players[0]

    node._available = False
    node._session_id = None
    await service._on_node_disconnected(node._identifier, False, 1)

    for _ in range(30):
        if 10 not in service._sessions:
            break
        await asyncio.sleep(0.01)

    assert 10 not in service._sessions
    assert player.destroyed_count == 1

    await service.aclose()


@pytest.mark.anyio
async def test_kick_cleans_up_and_move_follows_channel() -> None:
    service, _, guild, vc1, vc2, node = _setup_env()
    node.tracks_by_query["t1"] = [_FakeTrack("1", "T1")]

    await service.play(user_id=42, voice_channel_id=100, url="t1")
    player = vc1.created_players[0]
    player.cleanup = lambda: None  # type: ignore[method-assign]

    # Bot moved to vc2
    await player.on_voice_state_update({"session_id": "s1", "channel_id": "200"})
    assert service._sessions[10].channel is vc2

    # User moves to vc2 and can now shuffle/set_loop
    guild.members[42] = SimpleNamespace(id=42, voice=SimpleNamespace(channel=vc2))
    assert isinstance(
        await service.set_loop(user_id=42, voice_channel_id=200, loop=LoopMode.ONE),
        ActionResult,
    )

    # Bot kicked
    await player.on_voice_state_update({"session_id": "s1", "channel_id": None})
    for _ in range(20):
        if 10 not in service._sessions:
            break
        await asyncio.sleep(0.01)

    assert 10 not in service._sessions
    await service.aclose()


@pytest.mark.anyio
async def test_aclose_is_idempotent_and_search_returns_tracks() -> None:
    service, _, _, _, _, node = _setup_env()
    await service.start()
    node.tracks_by_query["rock"] = [
        _FakeTrack("1", "Rock 1"),
        _FakeTrack("2", "Rock 2"),
    ]

    res = await service.search("rock", limit=1)
    assert isinstance(res, SearchResult)
    assert len(res.tracks) == 1
    assert res.tracks[0].title == "Rock 1"

    await service.aclose()
    await service.aclose()


@pytest.mark.anyio
async def test_remove_and_move_change_only_the_queue() -> None:
    service, _, _, _, _, node = _setup_env()
    names = ("Now", "A", "B", "C")
    node.tracks_by_query["mix"] = _FakePlaylist(
        "mix", [_FakeTrack(name, name) for name in names]
    )
    who = {"user_id": 42, "voice_channel_id": 100}

    for call in (
        service.remove(**who, positions=[1]),
        service.move(**who, position=1, to=1),
    ):
        result = await call
        assert isinstance(result, Failure) and result.code is ErrorCode.NOT_PLAYING

    await service.play(**who, url="mix")
    moved = await service.move(**who, position=3, to=1)
    assert moved == MoveResult(title="C", position=1)
    removed = await service.remove(**who, positions=[2])
    assert removed == RemoveResult(removed=("A",), remaining=2)
    missing = await service.remove(**who, positions=[1, 3])
    assert isinstance(missing, Failure)
    assert missing.code is ErrorCode.POSITION_NOT_FOUND

    queue = await service.queue(guild_id=10)
    assert isinstance(queue, QueueResult)
    assert queue.now_playing is not None and queue.now_playing.title == "Now"
    assert [(t.position, t.title) for t in queue.upcoming] == [(1, "C"), (2, "B")]
    await service.aclose()
