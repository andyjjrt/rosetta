"""Playback must continue after recovery and after tracks that never sounded."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from lava_lyra.exceptions import NodeRestException

from rosetta.music.models import LoopMode
from tests.music.test_service import _FakePlaylist, _FakeTrack, _setup_env

pytestmark = pytest.mark.anyio

URL = "https://example.com/pl"


def _end(encoded: str, reason: str = "finished") -> dict[str, Any]:
    return {
        "type": "TrackEndEvent",
        "guildId": "10",
        "track": {"encoded": encoded},
        "reason": reason,
    }


def _start(encoded: str) -> dict[str, Any]:
    return {
        "type": "TrackStartEvent",
        "guildId": "10",
        "track": {"encoded": encoded},
    }


async def _playing(count: int, **env: Any) -> tuple[Any, Any, Any, list[_FakeTrack]]:
    service, _, _, channel, _, node = _setup_env(**env)
    tracks = [_FakeTrack(f"enc-{i}", f"Track {i}") for i in range(count)]
    node.tracks_by_query[URL] = _FakePlaylist("PL", tracks)
    await service.play(user_id=42, voice_channel_id=100, url=URL)
    return service, channel.created_players[0], node, tracks


async def _until(condition: Any) -> None:
    async with asyncio.timeout(1):
        while not condition():
            await asyncio.sleep(0.005)


async def test_queue_continues_after_the_node_is_lost_between_tracks() -> None:
    service, player, node, tracks = await _playing(3, recovery_timeout=1.0)
    await player._dispatch_event(_start("enc-0"))

    # The node is already down when the end of track 0 is handled.
    session_id = node._session_id
    node._available, node._session_id = False, None
    await player._dispatch_event(_end("enc-0"))
    await _until(lambda: 10 in service._recovery_tasks)
    node._available, node._session_id = True, session_id
    await _until(lambda: 10 not in service._recovery_tasks)
    assert node.send_calls[-1]["data"]["track"] == {"encoded": "enc-1"}

    await player._dispatch_event(_start("enc-1"))
    await player._dispatch_event(_end("enc-1"))
    await _until(lambda: tracks[2] in player.played_tracks)
    await service.aclose()


async def test_position_survives_a_failed_restore_attempt() -> None:
    service, player, node, tracks = await _playing(1, recovery_timeout=1.0)
    await player._dispatch_event(_start("enc-0"))
    real_send = node.send
    restores: list[int] = []

    async def flaky_send(**kwargs: Any) -> Any:
        data = kwargs.get("data") or {}
        if "track" in data:
            restores.append(data["position"])
            if len(restores) == 1:
                raise NodeRestException("500 busy")
            # The event can overtake the reply to the request that caused it.
            await player._dispatch_event(_start("enc-0"))
        return await real_send(**kwargs)

    node.send = flaky_send
    service._recovery_retry_base = 0.01
    session = service._sessions[10]
    service._start_recovery_task(
        session, saved_position=42_000, saved_paused=False, saved_track=tracks[0]
    )
    await _until(lambda: 10 not in service._recovery_tasks)

    assert restores == [42_000, 42_000]
    assert session.track_started
    await service.aclose()


async def test_track_that_finishes_without_sound_advances() -> None:
    service, player, _, tracks = await _playing(2)

    await player._dispatch_event(_end("enc-0"))

    await _until(lambda: player.played_tracks == tracks)
    await service.aclose()


async def test_silent_track_on_repeat_stops_after_five_tries() -> None:
    service, player, _, _ = await _playing(1)
    service._sessions[10].queue.set_loop(LoopMode.ONE)

    for _ in range(5):
        await player._dispatch_event(_end("enc-0"))
        await asyncio.sleep(0.01)

    assert 10 not in service._sessions
    assert len(player.played_tracks) == 5
    await service.aclose()


def _voice_closed() -> dict[str, Any]:
    return {
        "type": "WebSocketClosedEvent",
        "guildId": "10",
        "code": 4006,
        "reason": "session no longer valid",
        "byRemote": True,
    }


async def test_lost_voice_connection_ends_the_session() -> None:
    service, player, _, _ = await _playing(2)
    service._voice_grace = 0.02

    await player._dispatch_event(_voice_closed())

    await _until(lambda: 10 not in service._sessions)
    assert player.destroyed_count == 1
    await service.aclose()


async def test_voice_connection_that_returns_keeps_the_session() -> None:
    service, player, _, _ = await _playing(2)
    service._voice_grace = 0.02

    await player._dispatch_event(_voice_closed())
    await player._dispatch_event({"type": "BotConnectEvent", "guildId": "10"})
    await asyncio.sleep(0.06)

    assert 10 in service._sessions
    await service.aclose()


async def test_track_errors_do_not_log_the_title(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, player, _, _ = await _playing(1)
    track = _FakeTrack("enc", "PRIVATE TITLE")

    await service._on_track_exception(player, track, "PRIVATE TITLE failed")
    await service._on_track_stuck(player, track, 10_000)

    assert len(caplog.records) >= 2
    assert "PRIVATE" not in caplog.text
    assert "<title> failed" in caplog.text
    await service.aclose()
