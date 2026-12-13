"""Shared fixtures and fakes for MyGO tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord


def record(
    segment_id: int,
    text: str,
    *,
    season: int = 1,
    episode: int = 1,
    frame_start: int = 0,
    frame_end: int = 9,
) -> dict[str, Any]:
    return {
        "segment_id": segment_id,
        "text": text,
        "season": season,
        "episode": episode,
        "frame_start": frame_start,
        "frame_end": frame_end,
    }


def write_data(directory: Path, records: list[Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "data.json").write_text(
        json.dumps(records, ensure_ascii=False),
        encoding="utf-8",
    )


def create_scene_dir(
    directory: Path,
    records: list[dict[str, Any]],
    *,
    videos: set[tuple[int, int]] | None = None,
) -> Path:
    write_data(directory, records)
    if videos is None:
        videos = {(item["season"], item["episode"]) for item in records}
    for season, episode in videos:
        (directory / f"{season}-{episode}.mp4").touch()
    return directory


class FakeGuild:
    def __init__(self, guild_id: int, filesize_limit: int) -> None:
        self.id = guild_id
        self.filesize_limit = filesize_limit


class FakeChannel:
    def __init__(
        self,
        *,
        channel_id: int = 10,
        guild_id: int = 1,
        filesize_limit: int = 10_000_000,
    ) -> None:
        self.id = channel_id
        self.guild = FakeGuild(guild_id, filesize_limit)
        self.sent: list[dict[str, Any]] = []
        self.failures: list[Exception] = []

    async def send(self, **kwargs: Any) -> SimpleNamespace:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(kwargs)
        return SimpleNamespace(id=999)


class FakeBot:
    def __init__(self, channel: FakeChannel | None, *, cached: bool = True) -> None:
        self.channel = channel
        self.cached = cached
        self.fetched: list[int] = []

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        if self.cached and self.channel is not None and self.channel.id == channel_id:
            return self.channel
        return None

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        self.fetched.append(channel_id)
        if self.channel is None:
            raise discord.DiscordException("channel unavailable")
        return self.channel


class FakeRenderer:
    def __init__(
        self,
        *,
        default: bytes = b"GIF89a-fake",
        results: dict[int, bytes] | None = None,
        errors: dict[int, Exception] | None = None,
        before: Any = None,
    ) -> None:
        self.default = default
        self.results = results or {}
        self.errors = errors or {}
        self.before = before
        self.calls: list[dict[str, Any]] = []

    async def render(
        self,
        video: Path,
        *,
        frame_start: int,
        frame_end: int,
        resolution: int,
        max_bytes: int,
    ) -> bytes:
        self.calls.append(
            {
                "video": video,
                "frame_start": frame_start,
                "frame_end": frame_end,
                "resolution": resolution,
                "max_bytes": max_bytes,
            }
        )
        if self.before is not None:
            await self.before()
        error = self.errors.get(resolution)
        if error is not None:
            raise error
        return self.results.get(resolution, self.default)
