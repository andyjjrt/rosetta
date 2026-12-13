"""Discord-facing MyGO scene search and GIF delivery service."""

from __future__ import annotations

import asyncio
import io
import logging
from collections import OrderedDict
from enum import StrEnum
from pathlib import Path
from typing import Literal

import discord
from discord.ext import commands
from pydantic import BaseModel, ConfigDict

from .gif import GifRenderer, GifRenderError, GifTooLarge
from .scenes import Scene, SceneStore

logger = logging.getLogger(__name__)

_MAX_DEDUPE = 1024
_RESOLUTIONS = (720, 360, 240, 160)
# All render attempts together. Leaves room for the upload inside the 120 s tool
# timeout in weftline.yaml, so the model gets a real answer.
_RENDER_TIMEOUT = 90.0


class MygoErrorCode(StrEnum):
    UNAVAILABLE = "unavailable"
    SCENE_NOT_FOUND = "scene_not_found"
    RENDER_FAILED = "render_failed"
    TOO_LARGE = "too_large"
    SEND_FAILED = "send_failed"


class SceneResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[True] = True
    scenes: tuple[Scene, ...]


class SendResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[True] = True
    already_sent: bool = False


class MygoFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[False] = False
    code: MygoErrorCode
    message: str


_MESSAGES = {
    MygoErrorCode.UNAVAILABLE: "MyGO videos are unavailable.",
    MygoErrorCode.SCENE_NOT_FOUND: "Scene not found.",
    MygoErrorCode.RENDER_FAILED: "GIF rendering failed.",
    MygoErrorCode.TOO_LARGE: "The GIF is too large.",
    MygoErrorCode.SEND_FAILED: "Could not send the GIF.",
}


class MygoService:
    def __init__(
        self,
        bot: commands.Bot,
        directory: Path,
        *,
        renderer: GifRenderer | None = None,
        scenes: SceneStore | None = None,
        render_timeout: float = _RENDER_TIMEOUT,
    ) -> None:
        self._render_timeout = render_timeout
        self._bot = bot
        self._scenes = scenes or SceneStore(Path(directory))
        self._renderer = renderer or GifRenderer()
        self._sent: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._inflight: dict[
            tuple[int, int], asyncio.Future[SendResult | MygoFailure]
        ] = {}
        self._lock = asyncio.Lock()

    async def search(self, text: str, limit: int = 10) -> SceneResult | MygoFailure:
        index = await self._scenes.index()
        if index is None:
            return _failure(MygoErrorCode.UNAVAILABLE)
        scenes = await asyncio.to_thread(index.search, text, limit)
        return SceneResult(scenes=scenes)

    async def send(
        self,
        *,
        guild_id: int,
        channel_id: int,
        message_id: int,
        segment_id: int,
        resolution: Literal[240, 360, 720] = 240,
    ) -> SendResult | MygoFailure:
        key = (message_id, segment_id)
        loop = asyncio.get_running_loop()

        async with self._lock:
            if key in self._sent:
                return SendResult(already_sent=True)
            pending = self._inflight.get(key)
            owner = pending is None
            if pending is None:
                pending = loop.create_future()
                self._inflight[key] = pending

        if not owner:
            result = await asyncio.shield(pending)
            if isinstance(result, SendResult):
                return SendResult(already_sent=True)
            return result

        try:
            result = await self._send_once(
                guild_id=guild_id,
                channel_id=channel_id,
                message_id=message_id,
                segment_id=segment_id,
                resolution=resolution,
            )
        except asyncio.CancelledError:
            await self._finish(key, pending, _failure(MygoErrorCode.SEND_FAILED))
            raise
        except Exception:
            logger.exception("Unexpected MyGO send failure")
            result = _failure(MygoErrorCode.SEND_FAILED)

        await self._finish(key, pending, result)
        return result

    async def aclose(self) -> None:
        """The service owns no long-lived tasks or connections."""

    async def _send_once(
        self,
        *,
        guild_id: int,
        channel_id: int,
        message_id: int,
        segment_id: int,
        resolution: Literal[240, 360, 720],
    ) -> SendResult | MygoFailure:
        index = await self._scenes.index()
        if index is None:
            return _failure(MygoErrorCode.UNAVAILABLE)
        entry = index.get(segment_id)
        if entry is None:
            return _failure(MygoErrorCode.SCENE_NOT_FOUND)

        video = index.video_path(entry)
        if not await asyncio.to_thread(video.is_file):
            return _failure(MygoErrorCode.UNAVAILABLE)

        channel = await self._resolve_channel(guild_id, channel_id)
        if channel is None:
            return _failure(MygoErrorCode.SEND_FAILED)

        limit = int(channel.guild.filesize_limit)
        data: bytes | None = None
        start = _RESOLUTIONS.index(resolution)
        try:
            async with asyncio.timeout(self._render_timeout):
                for attempt in _RESOLUTIONS[start:]:
                    try:
                        data = await self._renderer.render(
                            video,
                            frame_start=entry.frame_start,
                            frame_end=entry.frame_end,
                            resolution=attempt,
                            max_bytes=limit,
                        )
                    except GifTooLarge:
                        continue
                    break
        except (GifRenderError, TimeoutError) as exc:
            logger.warning(
                "MyGO render failed for segment %s: %s",
                segment_id,
                getattr(exc, "detail", "") or str(exc) or "timed out",
            )
            return _failure(MygoErrorCode.RENDER_FAILED)

        if not data:
            return _failure(MygoErrorCode.TOO_LARGE)

        file = discord.File(io.BytesIO(data), filename=f"{segment_id}.gif")
        reference = discord.MessageReference(
            message_id=message_id,
            channel_id=channel.id,
            guild_id=guild_id,
            fail_if_not_exists=False,
        )
        try:
            await channel.send(
                file=file,
                reference=reference,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.DiscordException, OSError):
            logger.warning("MyGO GIF could not be sent", exc_info=True)
            return _failure(MygoErrorCode.SEND_FAILED)
        return SendResult()

    async def _resolve_channel(
        self, guild_id: int, channel_id: int
    ) -> discord.abc.Messageable | None:
        channel = self._bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self._bot.fetch_channel(channel_id)
            except (discord.DiscordException, OSError):
                logger.warning("MyGO channel could not be fetched", exc_info=True)
                return None

        guild = getattr(channel, "guild", None)
        if getattr(guild, "id", None) != guild_id:
            return None
        if not hasattr(channel, "send"):
            return None
        return channel

    async def _finish(
        self,
        key: tuple[int, int],
        pending: asyncio.Future[SendResult | MygoFailure],
        result: SendResult | MygoFailure,
    ) -> None:
        async with self._lock:
            if self._inflight.get(key) is pending:
                del self._inflight[key]
            if result.ok:
                self._sent[key] = None
                self._sent.move_to_end(key)
                while len(self._sent) > _MAX_DEDUPE:
                    self._sent.popitem(last=False)
        if not pending.done():
            pending.set_result(result)


def _failure(code: MygoErrorCode) -> MygoFailure:
    return MygoFailure(code=code, message=_MESSAGES[code])
