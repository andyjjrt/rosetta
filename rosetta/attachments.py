"""Files on Discord messages: IDs, contents, and the channel to post in."""

from __future__ import annotations

import logging
import re
from enum import StrEnum
from typing import Any, Final

import aiohttp
import discord
from discord.ext import commands

logger = logging.getLogger(__name__)

# Message ID and the position of the attachment on it. The model copies this, so it
# has only one long number in it.
ATTACHMENT_ID_PATTERN: Final = r"^att_[0-9]{1,20}_[0-9]{1,2}$"
_ATTACHMENT_ID_RE: Final = re.compile(ATTACHMENT_ID_PATTERN[1:-1], re.ASCII)
# The whole file is held in memory on its way.
ATTACHMENT_LIMIT: Final = 25 * 1024 * 1024


class AttachmentErrorCode(StrEnum):
    FILE_NOT_FOUND = "file_not_found"
    TOO_LARGE = "too_large"
    DOWNLOAD_FAILED = "download_failed"


class AttachmentError(Exception):
    def __init__(self, code: AttachmentErrorCode) -> None:
        super().__init__(code)
        self.code = code


def attachments_of(message: Any) -> list[discord.Attachment]:
    """Return the attachments of a message, including those it forwards."""
    found = list(getattr(message, "attachments", None) or ())
    for snapshot in getattr(message, "message_snapshots", None) or ():
        found.extend(snapshot.attachments)
    return found


def attachment_id(message_id: int, index: int) -> str:
    return f"att_{message_id}_{index + 1}"


def parse_attachment_id(value: str) -> tuple[int, int]:
    """Return message ID and index of an ID that matches the pattern."""
    _, message_id, position = value.split("_")
    return int(message_id), int(position) - 1


async def resolve_channel(
    bot: commands.Bot, guild_id: int, channel_id: int
) -> Any | None:
    """Return the channel if it is in this guild and can take messages."""
    channel: Any = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.DiscordException, OSError):
            logger.warning("The channel for a file could not be fetched", exc_info=True)
            return None

    guild = getattr(channel, "guild", None)
    if getattr(guild, "id", None) != guild_id:
        return None
    if not hasattr(channel, "send"):
        return None
    return channel


async def read_attachment(
    bot: commands.Bot, guild_id: int, channel_id: int, attachment_id: str
) -> tuple[str, bytes]:
    """Return name and contents of an attachment in this channel."""
    if _ATTACHMENT_ID_RE.fullmatch(attachment_id) is None:
        raise AttachmentError(AttachmentErrorCode.FILE_NOT_FOUND)
    message_id, index = parse_attachment_id(attachment_id)
    channel = await resolve_channel(bot, guild_id, channel_id)
    if channel is None:
        raise AttachmentError(AttachmentErrorCode.DOWNLOAD_FAILED)
    try:
        # Only from this channel, whose messages the member can read anyway.
        message = await channel.fetch_message(message_id)
        found = attachments_of(message)
        if not 0 <= index < len(found):
            raise AttachmentError(AttachmentErrorCode.FILE_NOT_FOUND)
        attachment = found[index]
        if attachment.size > ATTACHMENT_LIMIT:
            raise AttachmentError(AttachmentErrorCode.TOO_LARGE)
        return attachment.filename, await attachment.read()
    except discord.NotFound as exc:
        raise AttachmentError(AttachmentErrorCode.FILE_NOT_FOUND) from exc
    except (discord.DiscordException, aiohttp.ClientError, OSError) as exc:
        logger.warning("An attachment could not be read", exc_info=True)
        raise AttachmentError(AttachmentErrorCode.DOWNLOAD_FAILED) from exc
