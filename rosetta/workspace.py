"""Move files between Discord messages and the model's workspace."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from enum import StrEnum
from typing import Final, Literal
from urllib.parse import unquote

import httpx
from discord.ext import commands
from pydantic import BaseModel, ConfigDict

from rosetta.answers import Answers
from rosetta.attachments import AttachmentError, read_attachment, resolve_channel
from rosetta.config import WorkspaceSettings

logger = logging.getLogger(__name__)

FILE_ID_PATTERN: Final = r"^file_[a-z2-7]{26}$"
_FILE_ID_RE: Final = re.compile(r"file_[a-z2-7]{26}", re.ASCII)
_FILENAME_RE: Final = re.compile(r"filename\*=UTF-8''([^;\s]+)")
_MAX_DEDUPE: Final = 1024
# One whole transfer. Below the 120 s tool timeout in weftline.yaml, so
# the model gets a real answer.
_TRANSFER_TIMEOUT: Final = 100.0


class WorkspaceErrorCode(StrEnum):
    UNAVAILABLE = "unavailable"
    FILE_NOT_FOUND = "file_not_found"
    TOO_LARGE = "too_large"
    SEND_FAILED = "send_failed"
    DOWNLOAD_FAILED = "download_failed"


class FileSent(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[True] = True
    already_sent: bool = False


class FileUploaded(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[True] = True
    file_id: str
    name: str
    size: int


class WorkspaceFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[False] = False
    code: WorkspaceErrorCode
    message: str


_MESSAGES: Final = {
    WorkspaceErrorCode.UNAVAILABLE: "Workspace files are unavailable.",
    WorkspaceErrorCode.FILE_NOT_FOUND: "File not found or expired.",
    WorkspaceErrorCode.TOO_LARGE: "The file is too large.",
    WorkspaceErrorCode.SEND_FAILED: "Could not send the file.",
    WorkspaceErrorCode.DOWNLOAD_FAILED: "Could not read the attachment.",
}


class _Refused(Exception):
    def __init__(self, code: WorkspaceErrorCode) -> None:
        super().__init__(code)
        self.code = code


class WorkspaceFiles:
    """Copies files between Discord and the staging area of the workspace server."""

    def __init__(
        self,
        bot: commands.Bot,
        settings: WorkspaceSettings,
        answers: Answers | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = _TRANSFER_TIMEOUT,
    ) -> None:
        self._bot = bot
        self._settings = settings
        self._answers = answers or Answers()
        self._transport = transport
        self._timeout = timeout
        # Also holds files that are being sent right now.
        self._sent: OrderedDict[tuple[int, str], None] = OrderedDict()

    async def send(
        self, *, guild_id: int, channel_id: int, message_id: int, file_id: str
    ) -> FileSent | WorkspaceFailure:
        key = (message_id, file_id)
        if key in self._sent:
            return FileSent(already_sent=True)
        self._sent[key] = None
        sent = False
        try:
            async with asyncio.timeout(self._timeout):
                await self._send_once(guild_id, channel_id, message_id, file_id)
            sent = True
        except _Refused as exc:
            return _failure(exc.code)
        except TimeoutError:
            logger.warning("Sending a workspace file timed out")
            return _failure(WorkspaceErrorCode.SEND_FAILED)
        finally:
            if not sent:
                self._sent.pop(key, None)
            while len(self._sent) > _MAX_DEDUPE:
                self._sent.popitem(last=False)
        return FileSent()

    async def _send_once(
        self, guild_id: int, channel_id: int, message_id: int, file_id: str
    ) -> None:
        self._require_token()
        # The ID becomes part of the URL.
        if _FILE_ID_RE.fullmatch(file_id) is None:
            raise _Refused(WorkspaceErrorCode.FILE_NOT_FOUND)
        channel = await resolve_channel(self._bot, guild_id, channel_id)
        if channel is None:
            raise _Refused(WorkspaceErrorCode.SEND_FAILED)

        name, data = await self._download(file_id, int(channel.guild.filesize_limit))
        if not await self._answers.add_file(channel, message_id, name, data):
            raise _Refused(WorkspaceErrorCode.SEND_FAILED)

    async def upload(
        self, *, guild_id: int, channel_id: int, attachment_id: str
    ) -> FileUploaded | WorkspaceFailure:
        """Stage an attachment of a message in this channel for the workspace."""
        try:
            async with asyncio.timeout(self._timeout):
                return await self._upload_once(guild_id, channel_id, attachment_id)
        except _Refused as exc:
            return _failure(exc.code)
        except TimeoutError:
            logger.warning("Uploading an attachment timed out")
            return _failure(WorkspaceErrorCode.UNAVAILABLE)

    async def _upload_once(
        self, guild_id: int, channel_id: int, attachment_id: str
    ) -> FileUploaded:
        self._require_token()
        try:
            name, data = await read_attachment(
                self._bot, guild_id, channel_id, attachment_id
            )
        except AttachmentError as exc:
            raise _Refused(WorkspaceErrorCode(exc.code.value)) from exc
        return await self._stage(name, data)

    async def _stage(self, name: str, data: bytes) -> FileUploaded:
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{self._settings.URL}/files", params={"name": name}, content=data
                )
                if response.status_code == 413:
                    raise _Refused(WorkspaceErrorCode.TOO_LARGE)
                response.raise_for_status()
                staged = response.json()
        except httpx.HTTPError as exc:
            logger.warning("Workspace file upload failed: %s", _reason(exc))
            raise _Refused(WorkspaceErrorCode.UNAVAILABLE) from exc
        return FileUploaded(
            file_id=staged["id"], name=staged["name"], size=staged["size"]
        )

    def _require_token(self) -> None:
        if self._settings.FILES_TOKEN is None:
            raise _Refused(WorkspaceErrorCode.UNAVAILABLE)

    def _client(self) -> httpx.AsyncClient:
        token = self._settings.FILES_TOKEN
        assert token is not None
        # Its address is local; never send the token through a proxy.
        return httpx.AsyncClient(
            transport=self._transport,
            timeout=30,
            trust_env=False,
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
        )

    async def _download(self, file_id: str, limit: int) -> tuple[str, bytes]:
        data = bytearray()
        try:
            async with (
                self._client() as client,
                client.stream(
                    "GET", f"{self._settings.URL}/files/{file_id}"
                ) as response,
            ):
                if response.status_code == 404:
                    raise _Refused(WorkspaceErrorCode.FILE_NOT_FOUND)
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > limit:
                        raise _Refused(WorkspaceErrorCode.TOO_LARGE)
                name = _filename(response.headers.get("Content-Disposition", ""))
        except httpx.HTTPError as exc:
            logger.warning("Workspace file download failed: %s", _reason(exc))
            raise _Refused(WorkspaceErrorCode.UNAVAILABLE) from exc
        return name, bytes(data)


def _reason(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _filename(disposition: str) -> str:
    # The workspace always adds the UTF-8 form and has already cleaned the name.
    match = _FILENAME_RE.search(disposition)
    return (unquote(match[1]) if match else "") or "file"


def _failure(code: WorkspaceErrorCode) -> WorkspaceFailure:
    return WorkspaceFailure(code=code, message=_MESSAGES[code])
