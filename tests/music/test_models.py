"""Tests for shared frozen music models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from rosetta.music.models import (
    ActionResult,
    ErrorCode,
    Failure,
    LoopMode,
    PlayResult,
    QueuedTrack,
    QueueResult,
    SearchResult,
    SkipResult,
    TrackInfo,
)


def test_enums_values() -> None:
    assert [m.value for m in LoopMode] == ["off", "one", "queue"]
    assert ErrorCode.BACKEND_UNAVAILABLE == "backend_unavailable"
    assert ErrorCode.CHANNEL_NOT_FOUND == "channel_not_found"
    assert ErrorCode.NOT_VOICE_CHANNEL == "not_voice_channel"
    assert ErrorCode.USER_NOT_IN_CHANNEL == "user_not_in_channel"
    assert ErrorCode.BOT_PERMISSION_DENIED == "bot_permission_denied"
    assert ErrorCode.PLAYER_CHANNEL_CONFLICT == "player_channel_conflict"
    assert ErrorCode.NOT_PLAYING == "not_playing"
    assert ErrorCode.NO_TRACKS_FOUND == "no_tracks_found"
    assert ErrorCode.POSITION_NOT_FOUND == "position_not_found"


def test_models_defaults_and_frozen() -> None:
    track = TrackInfo(
        title="Haruhikage",
        author="CRYCHIC",
        duration_ms=240000,
        uri="https://example.com/track",
        thumbnail=None,
    )
    failure = Failure(code=ErrorCode.NOT_PLAYING, message="Nothing is playing")
    search = SearchResult(tracks=(track,))
    play = PlayResult(
        status="started",
        title=track.title,
        uri=track.uri,
        thumbnail=track.thumbnail,
        enqueued=1,
    )
    skip = SkipResult(now_playing=None)
    action = ActionResult()
    queue = QueueResult(
        now_playing=track,
        position_ms=12000,
        paused=False,
        loop=LoopMode.QUEUE,
        upcoming=(QueuedTrack(**track.model_dump(), position=1),),
        total=1,
    )

    assert failure.ok is False
    assert search.ok is True
    assert play.ok is True
    assert skip.ok is True
    assert skip.now_playing is None
    assert action.ok is True
    assert queue.ok is True
    assert queue.loop is LoopMode.QUEUE

    with pytest.raises(ValidationError):
        track.title = "Other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        queue.paused = True  # type: ignore[misc]
