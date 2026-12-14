"""Shows the model a picture from a Discord message."""

from __future__ import annotations

import asyncio
import io
import logging
import warnings
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Literal

from discord.ext import commands
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict

from rosetta.attachments import AttachmentError, read_attachment

logger = logging.getLogger(__name__)

_FORMATS: Final = ("PNG", "JPEG", "WEBP", "GIF")
_MAX_PIXELS: Final = 40_000_000
_LONG_SIDE: Final = 1568
# Frames of an animation, side by side in one picture.
_MAX_FRAMES: Final = 6
_COLUMNS: Final = 3
_FRAME_SIDE: Final = 512
# Reaching a frame means decoding all before it, so a long animation is cut off.
_ANIMATION_PIXELS: Final = 400_000_000
# Weftline takes 5 MiB per image and 12 MiB per request. Larger PNGs become JPEG.
_PNG_LIMIT: Final = 1024 * 1024
# Below the 60 s tool timeout in weftline.yaml.
_TIMEOUT: Final = 50.0


class ImageErrorCode(StrEnum):
    FILE_NOT_FOUND = "file_not_found"
    TOO_LARGE = "too_large"
    DOWNLOAD_FAILED = "download_failed"
    NOT_AN_IMAGE = "not_an_image"


class ImageFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[False] = False
    code: ImageErrorCode
    message: str


@dataclass(frozen=True, slots=True)
class Picture:
    data: bytes
    mime_type: str
    width: int
    height: int
    # More than one: an animation, shown as a grid of this many frames.
    frames: int = 1


_MESSAGES: Final = {
    ImageErrorCode.FILE_NOT_FOUND: "File not found or expired.",
    ImageErrorCode.TOO_LARGE: "The picture is too large.",
    ImageErrorCode.DOWNLOAD_FAILED: "Could not read the attachment.",
    ImageErrorCode.NOT_AN_IMAGE: "Not a PNG, JPEG, WebP, or GIF picture.",
}


class ImageViewer:
    def __init__(self, bot: commands.Bot, *, timeout: float = _TIMEOUT) -> None:
        self._bot = bot
        self._timeout = timeout
        self._slots = asyncio.Semaphore(2)

    async def view(
        self, *, guild_id: int, channel_id: int, attachment_id: str
    ) -> Picture | ImageFailure:
        """Return an attachment of this channel, made small enough for the model."""
        try:
            async with asyncio.timeout(self._timeout), self._slots:
                _, data = await read_attachment(
                    self._bot, guild_id, channel_id, attachment_id
                )
                return await asyncio.to_thread(prepare, data)
        except AttachmentError as exc:
            return _failure(ImageErrorCode(exc.code.value))
        except TimeoutError:
            logger.warning("Reading a picture timed out")
            return _failure(ImageErrorCode.DOWNLOAD_FAILED)
        except _TooLarge:
            return _failure(ImageErrorCode.TOO_LARGE)
        except _NotAnImage:
            return _failure(ImageErrorCode.NOT_AN_IMAGE)


class _TooLarge(Exception):
    pass


class _NotAnImage(Exception):
    pass


def prepare(data: bytes) -> Picture:
    """Decode an untrusted picture and encode it again, smaller."""
    try:
        with warnings.catch_warnings():
            # The size is checked below, before anything is decoded.
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data), formats=_FORMATS)
        with source:
            if source.width * source.height > _MAX_PIXELS:
                raise _TooLarge
            count = getattr(source, "n_frames", 1)
            if count > 1:
                return _encode(*_grid(source, count))
            picture = _flatten(ImageOps.exif_transpose(source))
            picture.thumbnail((_LONG_SIDE, _LONG_SIDE), Image.Resampling.LANCZOS)
            return _encode(picture, 1)
    except Image.DecompressionBombError as exc:
        raise _TooLarge from exc
    # Damaged files raise nearly anything from the format plugins.
    except (OSError, ValueError, SyntaxError, EOFError, TypeError) as exc:
        raise _NotAnImage from exc


def _grid(source: Image.Image, count: int) -> tuple[Image.Image, int]:
    """Put evenly spaced frames side by side, in reading order."""
    count = max(1, min(count, _ANIMATION_PIXELS // (source.width * source.height)))
    wanted = min(count, _MAX_FRAMES)
    last = max(wanted - 1, 1)
    frames = []
    for number in range(wanted):
        source.seek(number * (count - 1) // last)
        frame = _flatten(source)
        frame.thumbnail((_FRAME_SIDE, _FRAME_SIDE), Image.Resampling.LANCZOS)
        frames.append(frame)

    gap = 4
    width, height = frames[0].size
    columns = min(wanted, _COLUMNS)
    rows = -(-wanted // columns)
    grid = Image.new(
        "RGB",
        (columns * (width + gap) - gap, rows * (height + gap) - gap),
        "white",
    )
    for number, frame in enumerate(frames):
        row, column = divmod(number, columns)
        grid.paste(frame, (column * (width + gap), row * (height + gap)))
    return grid, wanted


def _flatten(image: Any) -> Image.Image:
    """Return an RGB copy, with white behind transparent parts."""
    rgba = image.convert("RGBA")
    flat = Image.new("RGB", rgba.size, "white")
    flat.paste(rgba, mask=rgba.getchannel("A"))
    return flat


def _encode(image: Image.Image, frames: int) -> Picture:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    mime_type = "image/png"
    if buffer.tell() > _PNG_LIMIT:
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=85)
        mime_type = "image/jpeg"
    return Picture(buffer.getvalue(), mime_type, image.width, image.height, frames)


def _failure(code: ImageErrorCode) -> ImageFailure:
    return ImageFailure(code=code, message=_MESSAGES[code])
