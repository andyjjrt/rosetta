"""GIF rendering through ffprobe and ffmpeg."""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
from pathlib import Path

_MAX_FRAMES = 300
_READ_CHUNK = 65536
_STDERR_LIMIT = 16384


class GifError(Exception):
    """Base class for GIF rendering failures."""


class GifTooLarge(GifError):
    """The rendered GIF exceeded the caller's byte limit."""


class GifRenderError(GifError):
    """ffprobe or ffmpeg could not produce a GIF."""

    def __init__(
        self, message: str = "GIF rendering failed", *, detail: str = ""
    ) -> None:
        super().__init__(message)
        self.detail = detail


class GifRenderer:
    """Renders one scene at a time, with bounded concurrency and runtime."""

    def __init__(
        self,
        *,
        timeout: float = 45.0,
        max_concurrent: int = 2,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
    ) -> None:
        self._timeout = timeout
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe

    async def render(
        self,
        video: Path,
        *,
        frame_start: int,
        frame_end: int,
        resolution: int,
        max_bytes: int,
    ) -> bytes:
        if frame_start < 0 or frame_end < frame_start:
            raise ValueError("invalid frame range")
        if resolution < 1:
            raise ValueError("invalid resolution")
        if max_bytes < 1:
            raise ValueError("invalid byte limit")

        async with self._semaphore:
            try:
                async with asyncio.timeout(self._timeout):
                    fps = await self._probe(video)
                    seek = frame_start / fps
                    frame_count = min(frame_end - frame_start + 1, _MAX_FRAMES)
                    return await self._encode(
                        video,
                        seek=seek,
                        frame_count=frame_count,
                        resolution=resolution,
                        max_bytes=max_bytes,
                    )
            except TimeoutError as exc:
                raise GifRenderError("GIF rendering timed out") from exc
            except OSError as exc:
                raise GifRenderError(detail=str(exc)) from exc

    async def _probe(self, video: Path) -> float:
        process = await asyncio.create_subprocess_exec(
            self._ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=r_frame_rate",
            "-of",
            "json",
            str(video),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, stderr = await process.communicate()
        finally:
            await _reap(process)

        detail = stderr.decode("utf-8", errors="replace")
        if process.returncode != 0:
            raise GifRenderError(detail=detail)

        try:
            payload = json.loads(stdout)
            rate = payload["streams"][0]["r_frame_rate"]
            numerator, denominator = rate.split("/")
            fps = float(numerator) / float(denominator)
        except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError):
            raise GifRenderError(detail=detail or "invalid frame rate") from None
        if not math.isfinite(fps) or fps <= 0:
            raise GifRenderError(detail=detail or "invalid frame rate")
        return fps

    async def _encode(
        self,
        video: Path,
        *,
        seek: float,
        frame_count: int,
        resolution: int,
        max_bytes: int,
    ) -> bytes:
        filter_graph = (
            f"[0:v]trim=start_frame=0:end_frame={frame_count},"
            f"scale=-1:{resolution},split=2[palette][video];"
            "[palette]palettegen=stats_mode=diff[paletteout];"
            "[video][paletteout]paletteuse="
            "dither=floyd_steinberg:diff_mode=rectangle[out]"
        )
        process = await asyncio.create_subprocess_exec(
            self._ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-ss",
            f"{seek:.6f}",
            "-i",
            str(video),
            "-filter_complex",
            filter_graph,
            "-map",
            "[out]",
            "-vframes",
            str(frame_count),
            "-an",
            "-f",
            "gif",
            "pipe:1",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_task = asyncio.create_task(_read_stdout(process.stdout, max_bytes))
        stderr_task = asyncio.create_task(_read_stderr(process.stderr))
        try:
            output = await stdout_task
            stderr = await stderr_task
            returncode = await process.wait()
        finally:
            await _reap(process, stdout_task, stderr_task)

        if returncode != 0:
            raise GifRenderError(
                detail=stderr.decode("utf-8", errors="replace"),
            )
        return output


async def _read_stdout(stream: asyncio.StreamReader, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await stream.read(_READ_CHUNK):
        total += len(chunk)
        if total > max_bytes:
            raise GifTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_stderr(stream: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while chunk := await stream.read(_READ_CHUNK):
        data.extend(chunk)
        if len(data) > _STDERR_LIMIT:
            del data[: len(data) - _STDERR_LIMIT]
    return bytes(data)


async def _reap(
    process: asyncio.subprocess.Process,
    *tasks: asyncio.Task[object],
) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if process.returncode is None:
        await process.wait()
