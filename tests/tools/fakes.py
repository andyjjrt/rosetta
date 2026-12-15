"""Shared tiny fakes for MCP tool tests (no Discord, no Golalink)."""

from __future__ import annotations

import io
from typing import Any, Literal

from PIL import Image
from pydantic import SecretStr

from rosetta.config import McpSettings
from rosetta.guild import (
    ChannelRef,
    GuildErrorCode,
    GuildFailure,
    MessageSearchResult,
    MessagesResult,
)
from rosetta.images import ImageFailure, Picture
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
    TrackInfo,
)
from rosetta.mygo.scenes import Scene
from rosetta.mygo.service import MygoFailure, SceneResult, SendResult
from rosetta.workspace import FileSent, FileUploaded, WorkspaceFailure

FAKE_TOKEN = "test-mcp-bearer-token-0123456789abcdef"


def make_mcp_settings(
    *,
    port: int = 0,
    path: str = "/mcp",
    allowed_hosts: list[str] | None = None,
    token: str = FAKE_TOKEN,
) -> McpSettings:
    return McpSettings(
        _env_file=None,  # type: ignore[call-arg]
        HOST="127.0.0.1",
        PORT=port,
        PATH=path,
        BEARER_TOKEN=SecretStr(token),
        ALLOWED_HOSTS=allowed_hosts
        if allowed_hosts is not None
        else ["127.0.0.1", "localhost"],
    )


class FakeMusicService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None
        self.failure: Failure | None = None

    async def search(self, keyword: str, limit: int = 10) -> SearchResult | Failure:
        self.calls.append(("search", {"keyword": keyword, "limit": limit}))
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return SearchResult(
            tracks=(
                TrackInfo(
                    title="Haruhikage",
                    author="CRYCHIC",
                    duration_ms=240_000,
                    uri="https://example.com/1",
                    thumbnail=None,
                ),
            )
        )

    async def play(
        self,
        *,
        user_id: int,
        voice_channel_id: int,
        url: str,
        loop: LoopMode | None = None,
        shuffle: bool = False,
        top: bool = False,
    ) -> PlayResult | Failure:
        self.calls.append(
            (
                "play",
                {
                    "user_id": user_id,
                    "voice_channel_id": voice_channel_id,
                    "url": url,
                    "loop": loop,
                    "shuffle": shuffle,
                    "top": top,
                },
            )
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return PlayResult(
            status="started",
            title="Haruhikage",
            uri="https://example.com/1",
            thumbnail=None,
            enqueued=1,
        )

    async def skip(
        self, *, user_id: int, voice_channel_id: int
    ) -> SkipResult | Failure:
        self.calls.append(
            ("skip", {"user_id": user_id, "voice_channel_id": voice_channel_id})
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return SkipResult(now_playing=None)

    async def stop(
        self, *, user_id: int, voice_channel_id: int
    ) -> ActionResult | Failure:
        self.calls.append(
            ("stop", {"user_id": user_id, "voice_channel_id": voice_channel_id})
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return ActionResult()

    async def shuffle(
        self, *, user_id: int, voice_channel_id: int
    ) -> ActionResult | Failure:
        self.calls.append(
            ("shuffle", {"user_id": user_id, "voice_channel_id": voice_channel_id})
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return ActionResult()

    async def set_loop(
        self, *, user_id: int, voice_channel_id: int, loop: LoopMode
    ) -> ActionResult | Failure:
        self.calls.append(
            (
                "set_loop",
                {
                    "user_id": user_id,
                    "voice_channel_id": voice_channel_id,
                    "loop": loop,
                },
            )
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return ActionResult()

    async def remove(self, **kwargs: Any) -> RemoveResult | Failure:
        self.calls.append(("remove", kwargs))
        if self.error is not None:
            raise self.error
        return self.failure or RemoveResult(removed=("Haruhikage",), remaining=0)

    async def move(self, **kwargs: Any) -> MoveResult | Failure:
        self.calls.append(("move", kwargs))
        if self.error is not None:
            raise self.error
        return self.failure or MoveResult(title="Haruhikage", position=1)

    async def queue(self, *, guild_id: int, limit: int = 10) -> QueueResult | Failure:
        self.calls.append(("queue", {"guild_id": guild_id, "limit": limit}))
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return QueueResult(
            now_playing=None,
            position_ms=0,
            paused=False,
            loop=LoopMode.OFF,
            upcoming=(),
            total=0,
        )


class FakeMygoService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None
        self.failure: MygoFailure | None = None

    async def search(self, text: str, limit: int = 10) -> SceneResult | MygoFailure:
        self.calls.append(("search", {"text": text, "limit": limit}))
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return SceneResult(
            scenes=(
                Scene(segment_id=7, text="為什麼要演奏春日影", season=1, episode=7),
            )
        )

    async def send(
        self,
        *,
        guild_id: int,
        channel_id: int,
        message_id: int,
        segment_id: int,
        resolution: Literal[240, 360, 720] = 240,
    ) -> SendResult | MygoFailure:
        self.calls.append(
            (
                "send",
                {
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "segment_id": segment_id,
                    "resolution": resolution,
                },
            )
        )
        if self.error is not None:
            raise self.error
        if self.failure is not None:
            return self.failure
        return SendResult(already_sent=False)


class FakeWorkspaceFiles:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def upload(self, **kwargs: Any) -> FileUploaded | WorkspaceFailure:
        self.calls.append(kwargs)
        return FileUploaded(file_id="file_" + "a" * 26, name="a.csv", size=3)

    async def send(self, **kwargs: Any) -> FileSent | WorkspaceFailure:
        self.calls.append(kwargs)
        return FileSent()


class FakeImageViewer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.failure: ImageFailure | None = None

    async def view(self, **kwargs: Any) -> Picture | ImageFailure:
        self.calls.append(kwargs)
        if self.failure is not None:
            return self.failure
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), "red").save(buffer, "PNG")
        return Picture(buffer.getvalue(), "image/png", 8, 8, frames=3)


class FakeGuildReader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def read(self, **kwargs: Any) -> MessagesResult:
        self.calls.append(("read", kwargs))
        return MessagesResult(
            now="2026-01-01T00:00:00Z",
            channel=ChannelRef(id="1", name="general"),
            messages=(),
        )

    async def search(self, **kwargs: Any) -> MessageSearchResult:
        self.calls.append(("search", kwargs))
        return MessageSearchResult(
            now="2026-01-01T00:00:00Z", total=0, messages=(), has_more=False
        )

    async def server_info(self, **kwargs: Any) -> GuildFailure:
        self.calls.append(("server_info", kwargs))
        return GuildFailure(code=GuildErrorCode.UNAVAILABLE, message="x")


def make_not_playing_failure() -> Failure:
    return Failure(code=ErrorCode.NOT_PLAYING, message="Nothing is playing.")
