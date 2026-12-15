"""Tests for MCP tool argument validation, result passthrough, and error redaction."""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from rosetta.music.models import ErrorCode, LoopMode
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
    make_not_playing_failure,
)


async def _call(server: Any, name: str, arguments: dict[str, Any]) -> Any:
    return await server.call_tool(name, arguments)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "0" * 21,
        "abc",
        "-123",
        "123 456",
        "123\n",
        "١٢٣٤٥",  # non-ASCII Arabic-Indic digits
    ],
)
async def test_invalid_discord_ids_rejected_before_calling_service(bad_id: str) -> None:
    music = FakeMusicService()
    mygo = FakeMygoService()
    server = build_server(
        music, mygo, FakeWorkspaceFiles(), FakeImageViewer(), FakeGuildReader()
    )  # type: ignore[arg-type]

    with pytest.raises(ToolError):
        await _call(
            server,
            "music_skip",
            {"user_id": bad_id, "voice_channel_id": "123456"},
        )
    with pytest.raises(ToolError):
        await _call(
            server,
            "music_queue",
            {"guild_id": bad_id},
        )
    with pytest.raises(ToolError):
        await _call(
            server,
            "mygo_send",
            {
                "segment_id": 1,
                "guild_id": "123",
                "channel_id": bad_id,
                "message_id": "456",
            },
        )

    assert music.calls == []
    assert mygo.calls == []


@pytest.mark.anyio
async def test_limit_keyword_url_text_loop_and_resolution_validation() -> None:
    music = FakeMusicService()
    mygo = FakeMygoService()
    server = build_server(
        music, mygo, FakeWorkspaceFiles(), FakeImageViewer(), FakeGuildReader()
    )  # type: ignore[arg-type]

    # limit bounds: 0 and 26 rejected; 1 and 25 accepted
    for bad_limit in (0, 26, -5):
        with pytest.raises(ToolError):
            await _call(server, "music_search", {"keyword": "test", "limit": bad_limit})
        with pytest.raises(ToolError):
            await _call(server, "mygo_search", {"text": "test", "limit": bad_limit})
    # A long queue has to be visible to remove or move a track in it.
    for bad_limit in (0, 101):
        with pytest.raises(ToolError):
            await _call(server, "music_queue", {"guild_id": "10", "limit": bad_limit})
    await _call(server, "music_queue", {"guild_id": "10", "limit": 100})
    target = {"user_id": "1", "voice_channel_id": "2"}
    for bad_positions in ([], [0], [1] * 101):
        with pytest.raises(ToolError):
            await _call(server, "music_remove", target | {"positions": bad_positions})

    await _call(server, "music_search", {"keyword": "a" * 500, "limit": 1})
    await _call(server, "mygo_search", {"text": "b" * 500, "limit": 25})

    # blank or too-long keyword / text / url rejected
    for bad_text in ("", "   ", "a" * 501):
        with pytest.raises(ToolError):
            await _call(server, "music_search", {"keyword": bad_text})
        with pytest.raises(ToolError):
            await _call(server, "mygo_search", {"text": bad_text})

    for bad_url in ("", "   ", "u" * 2001):
        with pytest.raises(ToolError):
            await _call(
                server,
                "music_play",
                {"url": bad_url, "user_id": "1", "voice_channel_id": "2"},
            )

    await _call(
        server,
        "music_play",
        {"url": "u" * 2000, "user_id": "1", "voice_channel_id": "2", "loop": "queue"},
    )
    assert music.calls[-1][1]["loop"] is LoopMode.QUEUE

    # invalid loop rejected
    with pytest.raises(ToolError):
        await _call(
            server,
            "music_set_loop",
            {"loop": "forever", "user_id": "1", "voice_channel_id": "2"},
        )

    # resolution: 240/360/720 accepted, others rejected
    for bad_res in (120, 480, 1080):
        with pytest.raises(ToolError):
            await _call(
                server,
                "mygo_send",
                {
                    "segment_id": 1,
                    "guild_id": "1",
                    "channel_id": "2",
                    "message_id": "3",
                    "resolution": bad_res,
                },
            )

    for ok_res in (240, 360, 720):
        await _call(
            server,
            "mygo_send",
            {
                "segment_id": 1,
                "guild_id": "1",
                "channel_id": "2",
                "message_id": "3",
                "resolution": ok_res,
            },
        )


@pytest.mark.anyio
async def test_service_failure_returned_unchanged_and_exceptions_redacted() -> None:
    music = FakeMusicService()
    mygo = FakeMygoService()
    server = build_server(
        music, mygo, FakeWorkspaceFiles(), FakeImageViewer(), FakeGuildReader()
    )  # type: ignore[arg-type]

    # Business Failure model is returned unchanged (not raised as ToolError).
    music.failure = make_not_playing_failure()
    _content, structured = await _call(
        server,
        "music_skip",
        {"user_id": "123", "voice_channel_id": "456"},
    )
    payload = structured["result"]
    assert payload["ok"] is False
    assert payload["code"] == ErrorCode.NOT_PLAYING.value

    # Unexpected exception does NOT leak its internal text.
    music.failure = None
    music.error = RuntimeError("super-secret-internal-stack-detail")
    with pytest.raises(ToolError) as exc_info:
        await _call(server, "music_search", {"keyword": "song"})
    assert "super-secret-internal-stack-detail" not in str(exc_info.value)
