"""Shared frozen Pydantic models for the music service and MCP tools."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class LoopMode(StrEnum):
    OFF = "off"
    ONE = "one"
    QUEUE = "queue"


class ErrorCode(StrEnum):
    BACKEND_UNAVAILABLE = "backend_unavailable"
    CHANNEL_NOT_FOUND = "channel_not_found"
    NOT_VOICE_CHANNEL = "not_voice_channel"
    USER_NOT_IN_CHANNEL = "user_not_in_channel"
    BOT_PERMISSION_DENIED = "bot_permission_denied"
    PLAYER_CHANNEL_CONFLICT = "player_channel_conflict"
    NOT_PLAYING = "not_playing"
    NO_TRACKS_FOUND = "no_tracks_found"
    POSITION_NOT_FOUND = "position_not_found"


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class Failure(_FrozenModel):
    ok: Literal[False] = False
    code: ErrorCode
    message: str


class TrackInfo(_FrozenModel):
    title: str
    author: str
    duration_ms: int
    uri: str | None
    thumbnail: str | None


class QueuedTrack(TrackInfo):
    # 1 plays next.
    position: int


class SearchResult(_FrozenModel):
    ok: Literal[True] = True
    tracks: tuple[TrackInfo, ...]


class PlayResult(_FrozenModel):
    ok: Literal[True] = True
    status: Literal["started", "queued"]
    title: str
    uri: str | None
    thumbnail: str | None
    enqueued: int


class SkipResult(_FrozenModel):
    ok: Literal[True] = True
    now_playing: TrackInfo | None


class ActionResult(_FrozenModel):
    ok: Literal[True] = True


class QueueResult(_FrozenModel):
    ok: Literal[True] = True
    now_playing: TrackInfo | None
    position_ms: int
    paused: bool
    loop: LoopMode
    upcoming: tuple[QueuedTrack, ...]
    total: int


class RemoveResult(_FrozenModel):
    ok: Literal[True] = True
    removed: tuple[str, ...]
    remaining: int


class MoveResult(_FrozenModel):
    ok: Literal[True] = True
    title: str
    position: int
