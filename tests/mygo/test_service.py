"""Tests for MyGO search, delivery, deduplication, and fallbacks."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import discord
import pytest

from rosetta.mygo import service as service_module
from rosetta.mygo.gif import GifRenderError, GifTooLarge
from rosetta.mygo.scenes import SceneStore
from rosetta.mygo.service import (
    MygoErrorCode,
    MygoFailure,
    MygoService,
    SceneResult,
    SendResult,
)

from .helpers import (
    FakeBot,
    FakeChannel,
    FakeRenderer,
    create_scene_dir,
    record,
)

RECORDS = [
    record(0, "scene zero"),
    record(7, "scene seven", season=2, episode=2),
]


def build_service(
    tmp_path: Path,
    renderer: FakeRenderer,
    channel: FakeChannel,
    *,
    cached: bool = True,
    videos: set[tuple[int, int]] | None = None,
) -> tuple[MygoService, FakeBot, Path]:
    directory = create_scene_dir(tmp_path / "mygo", RECORDS, videos=videos)
    bot = FakeBot(channel, cached=cached)
    service = MygoService(
        bot,  # type: ignore[arg-type]
        directory,
        renderer=renderer,  # type: ignore[arg-type]
        scenes=SceneStore(directory),
    )
    return service, bot, directory


def assert_posted(
    channel: FakeChannel,
    *,
    segment_id: int = 0,
    message_id: int = 99,
    guild_id: int = 1,
    body: bytes = b"GIF89a-fake",
) -> None:
    kwargs = channel.sent[0]
    reference = kwargs["reference"]
    assert isinstance(reference, discord.MessageReference)
    assert reference.message_id == message_id
    assert reference.channel_id == channel.id
    assert reference.guild_id == guild_id
    assert reference.fail_if_not_exists is False
    assert kwargs["mention_author"] is False
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False
    assert mentions.roles is False
    assert mentions.users is False
    uploaded = kwargs["file"]
    assert isinstance(uploaded, discord.File)
    assert uploaded.filename == f"{segment_id}.gif"
    assert uploaded.fp.read() == body


@pytest.mark.anyio
async def test_search_returns_scene_results(tmp_path: Path) -> None:
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, FakeRenderer(), channel)

    result = await service.search("scene zero")

    assert isinstance(result, SceneResult)
    assert [scene.segment_id for scene in result.scenes] == [0]


@pytest.mark.anyio
async def test_search_without_data_is_unavailable(tmp_path: Path) -> None:
    directory = tmp_path / "empty"
    directory.mkdir()
    service = MygoService(
        FakeBot(None),  # type: ignore[arg-type]
        directory,
        renderer=FakeRenderer(),  # type: ignore[arg-type]
    )

    result = await service.search("anything")

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.UNAVAILABLE


@pytest.mark.anyio
async def test_send_falls_back_to_lower_resolutions(tmp_path: Path) -> None:
    renderer = FakeRenderer(
        errors={
            720: GifTooLarge(),
            360: GifTooLarge(),
            240: GifTooLarge(),
        },
        results={160: b"GIF89a-small"},
    )
    channel = FakeChannel(filesize_limit=1234)
    service, _, _ = build_service(tmp_path, renderer, channel)

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
        resolution=720,
    )

    assert isinstance(result, SendResult)
    assert result.already_sent is False
    assert [call["resolution"] for call in renderer.calls] == [720, 360, 240, 160]
    assert all(call["max_bytes"] == 1234 for call in renderer.calls)
    assert_posted(channel, body=b"GIF89a-small")


@pytest.mark.anyio
async def test_send_returns_too_large_after_the_ladder(tmp_path: Path) -> None:
    renderer = FakeRenderer(
        errors={resolution: GifTooLarge() for resolution in (240, 160)}
    )
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, renderer, channel)

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.TOO_LARGE
    assert not channel.sent


@pytest.mark.anyio
async def test_render_error_hides_and_logs_ffmpeg_output(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    renderer = FakeRenderer(errors={240: GifRenderError(detail="SECRET-FFMPEG")})
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, renderer, channel)

    with caplog.at_level(logging.WARNING, logger="rosetta.mygo.service"):
        result = await service.send(
            guild_id=1,
            channel_id=10,
            message_id=99,
            segment_id=0,
        )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.RENDER_FAILED
    assert "SECRET-FFMPEG" not in result.message
    assert "SECRET-FFMPEG" in caplog.text
    assert not channel.sent


@pytest.mark.anyio
async def test_wrong_guild_is_rejected(tmp_path: Path) -> None:
    renderer = FakeRenderer()
    channel = FakeChannel(guild_id=2)
    service, _, _ = build_service(tmp_path, renderer, channel)

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.SEND_FAILED
    assert not renderer.calls
    assert not channel.sent


@pytest.mark.anyio
async def test_channel_is_fetched_when_not_cached(tmp_path: Path) -> None:
    channel = FakeChannel()
    service, bot, _ = build_service(
        tmp_path,
        FakeRenderer(),
        channel,
        cached=False,
    )

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, SendResult)
    assert bot.fetched == [10]
    assert len(channel.sent) == 1


@pytest.mark.anyio
async def test_missing_video_is_unavailable(tmp_path: Path) -> None:
    renderer = FakeRenderer()
    channel = FakeChannel()
    service, _, _ = build_service(
        tmp_path,
        renderer,
        channel,
        videos=set(),
    )

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.UNAVAILABLE
    assert not renderer.calls


@pytest.mark.anyio
async def test_broken_data_is_unavailable(tmp_path: Path) -> None:
    channel = FakeChannel()
    service, _, directory = build_service(tmp_path, FakeRenderer(), channel)
    (directory / "data.json").write_text("{not json", encoding="utf-8")

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.UNAVAILABLE


@pytest.mark.anyio
async def test_unknown_segment_is_not_found(tmp_path: Path) -> None:
    service, _, _ = build_service(tmp_path, FakeRenderer(), FakeChannel())

    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=999,
    )

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.SCENE_NOT_FOUND


@pytest.mark.anyio
async def test_sequential_duplicate_does_not_post_twice(tmp_path: Path) -> None:
    renderer = FakeRenderer()
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, renderer, channel)

    first = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )
    second = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(first, SendResult)
    assert first.already_sent is False
    assert isinstance(second, SendResult)
    assert second.already_sent is True
    assert len(renderer.calls) == 1
    assert len(channel.sent) == 1


@pytest.mark.anyio
async def test_different_messages_are_not_deduplicated(tmp_path: Path) -> None:
    renderer = FakeRenderer()
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, renderer, channel)

    await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )
    second = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=100,
        segment_id=0,
    )

    assert isinstance(second, SendResult)
    assert second.already_sent is False
    assert len(channel.sent) == 2


@pytest.mark.anyio
async def test_concurrent_duplicate_posts_once(tmp_path: Path) -> None:
    started = asyncio.Event()
    gate = asyncio.Event()

    class GatedRenderer:
        def __init__(self) -> None:
            self.calls = 0

        async def render(self, *args: object, **kwargs: object) -> bytes:
            self.calls += 1
            started.set()
            await gate.wait()
            return b"GIF89a-fake"

    renderer = GatedRenderer()
    channel = FakeChannel()
    directory = create_scene_dir(tmp_path / "mygo", RECORDS)
    service = MygoService(
        FakeBot(channel),  # type: ignore[arg-type]
        directory,
        renderer=renderer,  # type: ignore[arg-type]
        scenes=SceneStore(directory),
    )

    first = asyncio.create_task(
        service.send(
            guild_id=1,
            channel_id=10,
            message_id=99,
            segment_id=0,
        )
    )
    await started.wait()
    second = asyncio.create_task(
        service.send(
            guild_id=1,
            channel_id=10,
            message_id=99,
            segment_id=0,
        )
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert isinstance(first_result, SendResult)
    assert isinstance(second_result, SendResult)
    assert sorted([first_result.already_sent, second_result.already_sent]) == [
        False,
        True,
    ]
    assert renderer.calls == 1
    assert len(channel.sent) == 1


@pytest.mark.anyio
async def test_failed_send_can_be_retried(tmp_path: Path) -> None:
    renderer = FakeRenderer()
    channel = FakeChannel()
    channel.failures.append(discord.DiscordException("nope"))
    service, _, _ = build_service(tmp_path, renderer, channel)

    first = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )
    second = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(first, MygoFailure)
    assert first.code is MygoErrorCode.SEND_FAILED
    assert isinstance(second, SendResult)
    assert second.already_sent is False
    assert len(channel.sent) == 1


@pytest.mark.anyio
async def test_cancelled_send_can_be_retried(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingRenderer:
        async def render(self, *args: object, **kwargs: object) -> bytes:
            started.set()
            await release.wait()
            return b"GIF89a-fake"

    channel = FakeChannel()
    directory = create_scene_dir(tmp_path / "mygo", RECORDS)
    service = MygoService(
        FakeBot(channel),  # type: ignore[arg-type]
        directory,
        renderer=BlockingRenderer(),  # type: ignore[arg-type]
        scenes=SceneStore(directory),
    )

    task = asyncio.create_task(
        service.send(
            guild_id=1,
            channel_id=10,
            message_id=99,
            segment_id=0,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release.set()
    result = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=99,
        segment_id=0,
    )

    assert isinstance(result, SendResult)
    assert result.already_sent is False
    assert len(channel.sent) == 1


@pytest.mark.anyio
async def test_dedupe_memory_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "_MAX_DEDUPE", 2)
    renderer = FakeRenderer()
    channel = FakeChannel()
    service, _, _ = build_service(tmp_path, renderer, channel)

    for message_id in (1, 2, 3):
        await service.send(
            guild_id=1,
            channel_id=10,
            message_id=message_id,
            segment_id=0,
        )

    assert len(service._sent) == 2
    again = await service.send(
        guild_id=1,
        channel_id=10,
        message_id=1,
        segment_id=0,
    )
    assert isinstance(again, SendResult)
    assert again.already_sent is False
    assert len(channel.sent) == 4


@pytest.mark.anyio
async def test_aclose_is_safe(tmp_path: Path) -> None:
    service, _, _ = build_service(tmp_path, FakeRenderer(), FakeChannel())
    await service.aclose()


@pytest.mark.anyio
async def test_slow_render_fails_before_the_tool_times_out(tmp_path: Path) -> None:
    channel = FakeChannel()

    async def hang() -> None:
        await asyncio.Event().wait()

    directory = create_scene_dir(tmp_path / "mygo", RECORDS)
    service = MygoService(
        FakeBot(channel),  # type: ignore[arg-type]
        directory,
        renderer=FakeRenderer(before=hang),  # type: ignore[arg-type]
        render_timeout=0.02,
    )

    result = await service.send(guild_id=1, channel_id=2, message_id=99, segment_id=0)

    assert isinstance(result, MygoFailure)
    assert result.code is MygoErrorCode.RENDER_FAILED
    assert channel.sent == []
