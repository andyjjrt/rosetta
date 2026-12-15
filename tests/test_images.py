"""Pictures for the model: fetched from Discord, checked, and made smaller."""

from __future__ import annotations

import io
import json
import random
from typing import Any

import pytest
from mcp.types import ImageContent, TextContent
from PIL import Image

from rosetta.attachments import ATTACHMENT_LIMIT
from rosetta.images import ImageErrorCode, ImageFailure, ImageViewer, Picture
from rosetta.tools.server import build_server
from tests.mygo.helpers import FakeBot
from tests.test_workspace import FakeAttachment, SourceChannel
from tests.tools.fakes import (
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
)

pytestmark = pytest.mark.anyio


def encoded(image: Image.Image, kind: str, **options: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, kind, **options)
    return buffer.getvalue()


async def view(
    data: bytes, *, size: int | None = None, attachment: str = "att_500_1"
) -> Picture | ImageFailure:
    channel = SourceChannel(FakeAttachment("picture", data, size=size))
    return await ImageViewer(FakeBot(channel)).view(  # type: ignore[arg-type]
        guild_id=1, channel_id=10, attachment_id=attachment
    )


async def opened(data: bytes) -> tuple[Picture, Image.Image]:
    picture = await view(data)
    assert isinstance(picture, Picture)
    image = Image.open(io.BytesIO(picture.data))
    assert image.size == (picture.width, picture.height)
    assert image.get_format_mimetype() == picture.mime_type
    return picture, image


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP", "GIF"])
async def test_large_picture_is_scaled_down(kind: str) -> None:
    picture, image = await opened(encoded(Image.new("RGB", (3136, 1000), "red"), kind))
    assert image.size == (1568, 500)
    assert picture.frames == 1


async def test_transparent_parts_become_white() -> None:
    _, image = await opened(encoded(Image.new("RGBA", (4, 4), (0, 0, 0, 0)), "PNG"))
    assert image.convert("RGB").getpixel((0, 0)) == (255, 255, 255)


async def test_detailed_picture_is_sent_as_jpeg() -> None:
    noise = Image.frombytes("RGB", (900, 900), random.Random(1).randbytes(2_430_000))
    picture, _ = await opened(encoded(noise, "PNG"))
    assert picture.mime_type == "image/jpeg"
    assert len(picture.data) < 5 * 1024 * 1024


@pytest.mark.parametrize("kind", ["GIF", "WEBP"])
async def test_animation_becomes_a_grid_from_first_to_last_frame(kind: str) -> None:
    frames = [Image.new("RGB", (40, 30), (n * 20, 0, 0)) for n in range(12)]
    options = {"lossless": True} if kind == "WEBP" else {}
    data = encoded(
        frames[0], kind, save_all=True, append_images=frames[1:], duration=50, **options
    )

    picture, image = await opened(data)

    assert picture.frames == 6
    assert image.size == (3 * 44 - 4, 2 * 34 - 4)
    rgb = image.convert("RGB")
    first, last = rgb.getpixel((5, 5)), rgb.getpixel((2 * 44 + 5, 34 + 5))
    assert isinstance(first, tuple) and isinstance(last, tuple)
    assert first[0] < 5
    assert last[0] > 210


async def test_refusals() -> None:
    png = encoded(Image.new("RGB", (4, 4)), "PNG")
    huge = encoded(Image.new("1", (8000, 6000)), "PNG")
    bomb = encoded(Image.new("1", (20000, 10000)), "PNG")
    noise = Image.frombytes("RGB", (90, 90), random.Random(1).randbytes(24300))
    cases = [
        (await view(b"%PDF-1.7"), ImageErrorCode.NOT_AN_IMAGE),
        (await view(encoded(noise, "PNG")[:5000]), ImageErrorCode.NOT_AN_IMAGE),
        (await view(encoded(noise, "TIFF")), ImageErrorCode.NOT_AN_IMAGE),
        (await view(huge), ImageErrorCode.TOO_LARGE),
        (await view(bomb), ImageErrorCode.TOO_LARGE),
        (await view(png, size=ATTACHMENT_LIMIT + 1), ImageErrorCode.TOO_LARGE),
        (await view(png, attachment="att_500_2"), ImageErrorCode.FILE_NOT_FOUND),
        (await view(png, attachment="att_501_1"), ImageErrorCode.FILE_NOT_FOUND),
    ]
    for result, code in cases:
        assert isinstance(result, ImageFailure), code
        assert result.code is code


async def test_tool_returns_the_picture_or_the_reason() -> None:
    images = FakeImageViewer()
    server = build_server(
        FakeMusicService(),  # type: ignore[arg-type]
        FakeMygoService(),  # type: ignore[arg-type]
        FakeWorkspaceFiles(),  # type: ignore[arg-type]
        images,  # type: ignore[arg-type]
        FakeGuildReader(),  # type: ignore[arg-type]
    )
    arguments = {"attachment_id": "att_500_1", "guild_id": "1", "channel_id": "10"}

    content: Any = await server.call_tool("image_view", arguments)
    text, image = content
    assert isinstance(text, TextContent) and isinstance(image, ImageContent)
    assert "3 frames" in json.loads(text.text)["note"]
    assert images.calls == [
        {"guild_id": 1, "channel_id": 10, "attachment_id": "att_500_1"}
    ]

    images.failure = ImageFailure(code=ImageErrorCode.NOT_AN_IMAGE, message="No.")
    content = await server.call_tool("image_view", arguments)
    assert [json.loads(part.text) for part in content] == [
        {"ok": False, "code": "not_an_image", "message": "No."}
    ]
