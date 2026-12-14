"""Workspace file delivery against a faked workspace server and channel."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import discord
import httpx
import pytest
from pydantic import SecretStr

from rosetta.attachments import ATTACHMENT_LIMIT
from rosetta.config import WorkspaceSettings
from rosetta.workspace import (
    FileSent,
    FileUploaded,
    WorkspaceErrorCode,
    WorkspaceFailure,
    WorkspaceFiles,
)
from tests.mygo.helpers import FakeBot, FakeChannel

pytestmark = pytest.mark.anyio

FILE_ID = "file_" + "a" * 26
TOKEN = "files-token-0123456789"
DISPOSITION = "attachment; filename=\"__.png\"; filename*=UTF-8''%E5%9C%96%E8%A1%A8.png"


class FakeServer:
    def __init__(self, status: int = 200, content: bytes = b"\x89PNG") -> None:
        self.status = status
        self.content = content
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status == 0:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(
            self.status,
            content=self.content,
            headers={"Content-Disposition": DISPOSITION},
        )


def make(
    server: FakeServer, channel: FakeChannel | None = None, *, token: str | None = TOKEN
) -> WorkspaceFiles:
    settings = WorkspaceSettings(
        _env_file=None,  # type: ignore[call-arg]
        URL="http://workspace.test:8001/",
        FILES_TOKEN=SecretStr(token) if token is not None else None,
    )
    return WorkspaceFiles(
        FakeBot(channel or FakeChannel()),  # type: ignore[arg-type]
        settings,
        transport=httpx.MockTransport(server),
    )


async def send(files: WorkspaceFiles, **changes: Any) -> FileSent | WorkspaceFailure:
    request: dict[str, Any] = {
        "guild_id": 1,
        "channel_id": 10,
        "message_id": 100,
        "file_id": FILE_ID,
    }
    return await files.send(**(request | changes))


def code(result: FileSent | FileUploaded | WorkspaceFailure) -> WorkspaceErrorCode:
    assert isinstance(result, WorkspaceFailure)
    return result.code


async def test_posts_the_file_as_a_reply_without_pings() -> None:
    server, channel = FakeServer(), FakeChannel()

    assert await send(make(server, channel)) == FileSent()

    request = server.requests[0]
    assert str(request.url) == f"http://workspace.test:8001/files/{FILE_ID}"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    message = channel.sent[0]
    assert message["file"].filename == "圖表.png"
    assert message["file"].fp.read() == b"\x89PNG"
    assert message["reference"].message_id == 100
    assert message["mention_author"] is False
    assert (
        message["allowed_mentions"].to_dict()
        == discord.AllowedMentions.none().to_dict()
    )


async def test_a_repeat_does_not_post_twice_but_a_failure_can_be_retried() -> None:
    channel = FakeChannel()
    channel.failures.append(discord.DiscordException("refused"))
    files = make(FakeServer(), channel)

    assert code(await send(files)) is WorkspaceErrorCode.SEND_FAILED
    assert await send(files) == FileSent()
    assert await send(files) == FileSent(already_sent=True)
    assert len(channel.sent) == 1


async def test_size_limit_of_the_server() -> None:
    channel = FakeChannel(filesize_limit=4)
    assert await send(make(FakeServer(content=b"1234"), channel)) == FileSent()

    channel = FakeChannel(filesize_limit=3)
    files = make(FakeServer(content=b"1234"), channel)
    assert code(await send(files)) is WorkspaceErrorCode.TOO_LARGE
    assert channel.sent == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, WorkspaceErrorCode.FILE_NOT_FOUND),
        (401, WorkspaceErrorCode.UNAVAILABLE),
        (500, WorkspaceErrorCode.UNAVAILABLE),
        (302, WorkspaceErrorCode.UNAVAILABLE),
        (0, WorkspaceErrorCode.UNAVAILABLE),
    ],
)
async def test_workspace_errors(status: int, expected: WorkspaceErrorCode) -> None:
    channel = FakeChannel()
    assert code(await send(make(FakeServer(status), channel))) is expected
    assert channel.sent == []


async def test_refuses_before_contacting_the_workspace() -> None:
    server = FakeServer()

    off = make(server, token=" ")
    assert code(await send(off)) is WorkspaceErrorCode.UNAVAILABLE
    for bad in ("../mcp", FILE_ID + "/..", FILE_ID + "\n", "file_" + "A" * 26):
        result = await send(make(server), file_id=bad)
        assert code(result) is WorkspaceErrorCode.FILE_NOT_FOUND
    other_guild = await send(make(server), guild_id=2)
    assert code(other_guild) is WorkspaceErrorCode.SEND_FAILED
    assert server.requests == []


class FakeAttachment:
    def __init__(self, name: str, data: bytes, *, size: int | None = None) -> None:
        self.filename = name
        self.size = len(data) if size is None else size
        self._data = data
        self.error: Exception | None = None

    async def read(self) -> bytes:
        if self.error is not None:
            raise self.error
        return self._data


class SourceChannel(FakeChannel):
    """A channel with one message, 500, that has the given attachments."""

    def __init__(self, *attachments: FakeAttachment) -> None:
        super().__init__()
        self.message = SimpleNamespace(
            attachments=list(attachments[:1]),
            # The rest came with a forwarded message.
            message_snapshots=[SimpleNamespace(attachments=list(attachments[1:]))],
        )

    async def fetch_message(self, message_id: int) -> Any:
        if message_id != 500:
            response: Any = SimpleNamespace(status=404, reason="Not Found")
            raise discord.NotFound(response, "unknown message")
        return self.message


class StagingServer:
    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {
            "id": FILE_ID,
            "name": request.url.params["name"],
            "size": len(request.content),
            "expires_at": "2027-01-01T00:00:00Z",
        }
        return httpx.Response(self.status, json=body)


async def upload(
    server: Any, channel: FakeChannel, attachment_id: str = "att_500_1"
) -> FileUploaded | WorkspaceFailure:
    return await make(server, channel).upload(
        guild_id=1, channel_id=10, attachment_id=attachment_id
    )


async def test_upload_stages_the_chosen_attachment() -> None:
    server = StagingServer()
    channel = SourceChannel(
        FakeAttachment("a.csv", b"1,2"), FakeAttachment("銷售 & b.csv", b"3,4,5")
    )

    result = await upload(server, channel, "att_500_2")

    assert result == FileUploaded(file_id=FILE_ID, name="銷售 & b.csv", size=5)
    request = server.requests[0]
    assert (request.method, request.url.path) == ("POST", "/files")
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.content == b"3,4,5"


async def test_upload_refuses_unknown_and_large_attachments() -> None:
    server = StagingServer()
    channel = SourceChannel(FakeAttachment("a.csv", b"1", size=ATTACHMENT_LIMIT + 1))

    assert code(await upload(server, channel)) is WorkspaceErrorCode.TOO_LARGE
    for bad in ("att_500_0", "att_500_2", "att_501_1", "att_500", "500_1", "att_x_1"):
        result = await upload(server, channel, bad)
        assert code(result) is WorkspaceErrorCode.FILE_NOT_FOUND
    assert server.requests == []


async def test_upload_failures() -> None:
    channel = SourceChannel(FakeAttachment("a.csv", b"1"))
    too_large = await upload(StagingServer(413), channel)
    assert code(too_large) is WorkspaceErrorCode.TOO_LARGE
    assert code(await upload(StagingServer(507), channel)) is (
        WorkspaceErrorCode.UNAVAILABLE
    )

    channel.message.attachments[0].error = discord.DiscordException("cdn")
    server = StagingServer()
    assert code(await upload(server, channel)) is WorkspaceErrorCode.DOWNLOAD_FAILED
    assert server.requests == []
