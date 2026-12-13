"""Regression tests for the 9 T2 review findings (written TDD-first)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from lava_lyra.exceptions import NodeNotAvailable, NodeRestException

from rosetta.music.models import (
    ErrorCode,
    Failure,
    LoopMode,
    PlayResult,
    QueueResult,
    SkipResult,
)
from rosetta.music.queue import MusicQueue
from rosetta.music.service import MusicService
from tests.music.test_service import (
    _FakeBot,
    _FakeGuild,
    _FakeNode,
    _FakeNodeManager,
    _FakePlayer,
    _FakePlaylist,
    _FakeTrack,
    _FakeVoiceChannel,
    _make_settings,
    _setup_env,
)

# ---------------------------------------------------------------------------
# Item 1: loadFailed without TrackStartEvent + skip race with same encoded track
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item1_load_failed_without_start_event_advances_via_raw_dispatch() -> (
    None
):
    """Track 2 fails before TrackStartEvent: lava-lyra's _ending_track is still Track 1."""
    service, _, _, vc1, _, node = _setup_env()
    t1 = _FakeTrack("enc-1", "Track 1")
    t2 = _FakeTrack("enc-2", "Track 2 (bad)")
    t3 = _FakeTrack("enc-3", "Track 3")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2, t3])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]

    # Track 1 starts and finishes normally through real _dispatch_event.
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})
    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "enc-1"},
            "reason": "finished",
        }
    )
    await asyncio.sleep(0.02)
    assert player.played_tracks == [t1, t2]
    assert player._ending_track is t1  # lava-lyra still holds Track 1!

    # Track 2 fails BEFORE any TrackStartEvent is emitted.
    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "enc-2"},
            "reason": "loadFailed",
        }
    )
    await asyncio.sleep(0.02)
    # Queue must advance to Track 3 instead of hanging.
    assert player.played_tracks == [t1, t2, t3]

    await service.aclose()


@pytest.mark.anyio
async def test_item1_same_song_twice_skip_racing_finished_does_not_skip_two() -> None:
    """Two identical encoded tracks in a row: a late finished during skip must not skip both."""
    service, _, _, vc1, _, node = _setup_env()
    t1 = _FakeTrack("same-enc", "Same Song")
    t2 = _FakeTrack("same-enc", "Same Song")
    t3 = _FakeTrack("enc-3", "Third Song")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2, t3])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})

    # Pause inside player.play(t2) during skip so finished for t1 arrives while skip holds the lock.
    in_play = asyncio.Event()
    release_play = asyncio.Event()

    async def slow_play(track: Any) -> None:
        if track is t2:
            in_play.set()
            await release_play.wait()

    player.play_hook = slow_play

    skip_task = asyncio.create_task(service.skip(user_id=42, voice_channel_id=100))
    await in_play.wait()

    # Late finished for t1 (same encoded string!) arrives while skip is mid-play for t2.
    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "same-enc"},
            "reason": "finished",
        }
    )
    release_play.set()
    res = await skip_task
    await asyncio.sleep(0.02)

    assert isinstance(res, SkipResult)
    assert res.now_playing is not None and res.now_playing.title == "Same Song"
    assert player.played_tracks == [t1, t2]
    q = await service.queue(guild_id=10)
    assert isinstance(q, QueueResult)
    assert [t.title for t in q.upcoming] == ["Third Song"]

    await service.aclose()


# ---------------------------------------------------------------------------
# Item 2: Player.play on unavailable node must raise instead of silently succeeding
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item2_start_track_raises_when_node_unavailable() -> None:
    service, _, _, vc1, _, node = _setup_env()
    t1 = _FakeTrack("enc-1", "Track 1")
    node.tracks_by_query["t1"] = [t1]

    await service.play(user_id=42, voice_channel_id=100, url="t1")
    session = service._sessions[10]

    # Mark node unavailable: _start_track must raise NodeNotAvailable before calling player.play.
    node._available = False
    with pytest.raises(NodeNotAvailable):
        await service._start_track(session, _FakeTrack("enc-2", "Track 2"))

    await service.aclose()


# ---------------------------------------------------------------------------
# Item 3: Failed start on advance handles REST track errors vs node errors
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item3_failed_advance_rest_error_counts_toward_limit_and_advances() -> (
    None
):
    service, _, _, vc1, _, node = _setup_env()
    tracks = [_FakeTrack(f"enc-{i}", f"Track {i}") for i in range(7)]
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", tracks)

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})

    # Tracks 1..5 fail with a track-specific REST error on play -> should hit limit of 5 and drop session.
    async def fail_rest(track: Any) -> None:
        raise NodeRestException("400 Bad Request: invalid encoded track")

    player.play_hook = fail_rest

    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "enc-0"},
            "reason": "finished",
        }
    )
    await asyncio.sleep(0.03)

    assert 10 not in service._sessions
    assert player.destroyed_count == 1
    await service.aclose()


@pytest.mark.anyio
async def test_item3_failed_advance_node_error_starts_recovery_at_position_0() -> None:
    service, _, _, vc1, _, node = _setup_env(recovery_timeout=0.3)
    t1, t2 = _FakeTrack("enc-1", "Track 1"), _FakeTrack("enc-2", "Track 2")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})
    player._last_position = 55_000

    # Fail play of t2 with session-not-found REST error -> triggers recovery at position 0.
    fail_once = True

    async def fail_session(track: Any) -> None:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise NodeRestException("404 Not Found: Session not found")

    player.play_hook = fail_session

    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "enc-1"},
            "reason": "finished",
        }
    )

    for _ in range(40):
        if len(node.send_calls) >= 2:
            break
        await asyncio.sleep(0.01)

    assert len(node.send_calls) >= 2
    patch_data = node.send_calls[-1]["data"]
    assert patch_data["track"] == {"encoded": "enc-2"}
    assert patch_data["position"] == 0

    await service.aclose()


# ---------------------------------------------------------------------------
# Item 4: Failed skip restores session generation & active_track too
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item4_failed_skip_still_advances_when_original_track_ends() -> None:
    service, _, _, vc1, _, node = _setup_env()
    t1, t2 = _FakeTrack("enc-1", "Track 1"), _FakeTrack("enc-2", "Track 2")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2])

    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})

    # Skip fails when calling player.play(t2)
    player.play_error = NodeRestException("500 temporary error")
    res = await service.skip(user_id=42, voice_channel_id=100)
    assert isinstance(res, Failure) and res.code is ErrorCode.BACKEND_UNAVAILABLE

    # Clear error; when t1 finishes naturally, it MUST still advance to t2!
    player.play_error = None
    await player._dispatch_event(
        {
            "type": "TrackEndEvent",
            "guildId": "10",
            "track": {"encoded": "enc-1"},
            "reason": "finished",
        }
    )
    await asyncio.sleep(0.02)
    assert player.played_tracks == [t1, t2]

    await service.aclose()


# ---------------------------------------------------------------------------
# Item 5: Single migration/recovery path, failed restore does not falsely finish, backoff
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item5_swap_node_is_noop_and_failed_restore_retries_with_backoff_then_drops() -> (
    None
):
    node1 = _FakeNode("golalink-1", session_id="sess-1")
    node2 = _FakeNode("golalink-2", session_id="sess-2")
    patch_attempts = 0

    async def failing_send(**kwargs: Any) -> Any:
        nonlocal patch_attempts
        if kwargs.get("method") == "PATCH" and "voice" not in (
            kwargs.get("data") or {}
        ):
            patch_attempts += 1
            raise NodeRestException("500 node2 busy")
        return None

    node2.send = failing_send  # type: ignore[method-assign]

    bot = _FakeBot()
    guild = _FakeGuild(10, bot)
    vc1 = _FakeVoiceChannel(100, guild)
    guild.channels[100] = vc1
    bot.channels[100] = vc1
    guild.members[42] = SimpleNamespace(id=42, voice=SimpleNamespace(channel=vc1))

    service = MusicService(
        bot,  # type: ignore[arg-type]
        _make_settings(),
        volume=20,
        recovery_timeout=0.08,
        recovery_poll_interval=0.01,
        recovery_retry_base=0.03,
        node_manager=_FakeNodeManager([node1, node2]),  # type: ignore[arg-type]
        player_cls=_FakePlayer,
    )

    t1 = _FakeTrack("enc-1", "Track 1")
    node1.tracks_by_query["t1"] = [t1]
    await service.play(user_id=42, voice_channel_id=100, url="t1")
    player = vc1.created_players[0]
    await player._dispatch_event({"type": "TrackStartEvent", "guildId": "10"})

    # _swap_node must be a no-op (does not fight recovery).
    await player._swap_node(new_node=node2)  # type: ignore[arg-type]
    assert player.node is node1

    # Node 1 disconnects; node 2 is available but rejects PATCH.
    # Recovery must NOT falsely think it succeeded, must back off (not 8+ retries), and must drop at timeout.
    node1._available = False
    node1._session_id = None
    await service._on_node_disconnected(node1._identifier, False, 1)

    for _ in range(40):
        if 10 not in service._sessions:
            break
        await asyncio.sleep(0.01)

    assert 10 not in service._sessions
    assert player.destroyed_count == 1
    assert 1 <= patch_attempts <= 3

    await service.aclose()


# ---------------------------------------------------------------------------
# Item 6: get_tracks does not hold the guild lock
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item6_slow_get_tracks_does_not_block_skip() -> None:
    service, _, _, vc1, _, node = _setup_env()
    t1, t2, t3 = _FakeTrack("1", "T1"), _FakeTrack("2", "T2"), _FakeTrack("3", "T3")
    node.tracks_by_query["https://example.com/pl"] = _FakePlaylist("PL", [t1, t2])
    await service.play(user_id=42, voice_channel_id=100, url="https://example.com/pl")

    in_get_tracks = asyncio.Event()
    release_get_tracks = asyncio.Event()
    orig_get_tracks = node.get_tracks

    async def slow_get_tracks(query: str, **kwargs: Any) -> Any:
        if query == "slow-song":
            in_get_tracks.set()
            await release_get_tracks.wait()
            return [t3]
        return await orig_get_tracks(query, **kwargs)

    node.get_tracks = slow_get_tracks  # type: ignore[method-assign]

    play_task = asyncio.create_task(
        service.play(user_id=42, voice_channel_id=100, url="slow-song")
    )
    await in_get_tracks.wait()

    # skip MUST complete immediately without waiting for slow_get_tracks!
    skip_res = await asyncio.wait_for(
        service.skip(user_id=42, voice_channel_id=100),
        timeout=0.1,
    )
    assert isinstance(skip_res, SkipResult)
    assert skip_res.now_playing is not None and skip_res.now_playing.title == "T2"

    release_get_tracks.set()
    play_res = await play_task
    assert isinstance(play_res, PlayResult)
    await service.aclose()


# ---------------------------------------------------------------------------
# Item 7: Leftover voice client is disconnected (force=True) before connect
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item7_leftover_voice_client_disconnected_before_connect() -> None:
    service, _, guild, vc1, _, node = _setup_env()
    node.tracks_by_query["t1"] = [_FakeTrack("1", "T1")]

    forced_disconnects: list[bool] = []

    class _LeftoverVC:
        async def disconnect(self, *, force: bool = False) -> None:
            forced_disconnects.append(force)
            guild.voice_client = None

    guild.voice_client = _LeftoverVC()

    orig_connect = vc1.connect

    async def checked_connect(**kwargs: Any) -> Any:
        if guild.voice_client is not None:
            raise discord.ClientException("Already connected to a voice channel.")
        return await orig_connect(**kwargs)

    vc1.connect = checked_connect  # type: ignore[method-assign]

    res = await service.play(user_id=42, voice_channel_id=100, url="t1")
    assert isinstance(res, PlayResult)
    assert forced_disconnects == [True]
    await service.aclose()


# ---------------------------------------------------------------------------
# Item 8: guild_remove drops session even when Discord calls fail
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_item8_guild_remove_drops_session_even_if_disconnect_fails() -> None:
    service, bot, guild, vc1, _, node = _setup_env()
    await service.start()
    node.tracks_by_query["t1"] = [_FakeTrack("1", "T1")]
    await service.play(user_id=42, voice_channel_id=100, url="t1")
    player = vc1.created_players[0]

    async def failing_disconnect(*, force: bool = False) -> None:
        raise discord.HTTPException(
            SimpleNamespace(status=404, reason="Unknown Guild"), "gone"
        )

    player.disconnect = failing_disconnect  # type: ignore[method-assign]

    # Listener must be registered for on_guild_remove.
    assert "on_guild_remove" in bot.listeners
    for listener in list(bot.listeners["on_guild_remove"]):
        await listener(guild)

    assert 10 not in service._sessions
    await service.aclose()


# ---------------------------------------------------------------------------
# Item 9: MusicQueue.snapshot() and MusicQueue.restore()
# ---------------------------------------------------------------------------


def test_item9_queue_snapshot_and_restore() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B", "C"])
    q.set_loop(LoopMode.QUEUE)
    q.advance()

    snap = q.snapshot()
    q.advance(force=True)
    q.set_loop(LoopMode.OFF)
    assert q.now_playing == "B"

    q.restore(snap)
    assert q.now_playing == "A"
    assert q.upcoming == ("B", "C")
    assert q.loop is LoopMode.QUEUE
