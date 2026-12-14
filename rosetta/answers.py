"""The bot's answer to a message: created on first use, then edited.

Until there is text or a file to show, members only see the typing indicator. The
text comes from the chat cog and files come from the tools, at the same time, so
both go through here and end up on one message.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Final
from weakref import WeakValueDictionary

import aiohttp
import discord

from rosetta.chat.pending import PendingStore

logger = logging.getLogger(__name__)

# Discord's limit for one message.
_MAX_ATTACHMENTS: Final = 10


class Answers:
    """Finds or creates the one message that answers a member's message."""

    def __init__(self, store: PendingStore | None = None) -> None:
        # Remembers the answer of each active run, also across a restart.
        self._store = store
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def open(self, channel: Any, message_id: int) -> Answer:
        return Answer(self, channel, message_id)

    async def add_file(
        self, channel: Any, message_id: int, filename: str, data: bytes
    ) -> bool:
        """Put a file on the answer, or in a separate reply if it cannot go there.

        Return whether Discord took it.
        """

        def file() -> discord.File:
            return discord.File(io.BytesIO(data), filename=filename)

        try:
            # An edit replaces the whole list of attachments, so two at once would
            # lose a file. Edits of only the text leave the list alone.
            async with self.lock(message_id):
                answer_id = await self.find(message_id)
                if answer_id is None:
                    sent = await reply(channel, message_id, file=file())
                    await self.remember(message_id, sent.id)
                elif not await _attach(channel, answer_id, file()):
                    await reply(channel, message_id, file=file())
        except (discord.DiscordException, aiohttp.ClientError, OSError):
            logger.warning("A file could not be sent", exc_info=True)
            return False
        return True

    def lock(self, message_id: int) -> asyncio.Lock:
        return self._locks.setdefault(message_id, asyncio.Lock())

    async def find(self, message_id: int) -> int | None:
        return None if self._store is None else await self._store.preview_id(message_id)

    async def remember(self, message_id: int, answer_id: int) -> None:
        if self._store is not None:
            await self._store.set_preview_id(message_id, answer_id)


class Answer:
    """The answer to one message. The first edit creates it."""

    def __init__(self, answers: Answers, channel: Any, message_id: int) -> None:
        self._answers = answers
        self._message_id = message_id
        self._id: int | None = None
        self.channel = channel

    async def exists(self) -> bool:
        return (
            self._id is not None
            or await self._answers.find(self._message_id) is not None
        )

    async def edit(
        self, *, content: str, allowed_mentions: discord.AllowedMentions
    ) -> None:
        if self._id is None:
            async with self._answers.lock(self._message_id):
                self._id = await self._answers.find(self._message_id)
                if self._id is None:
                    # The nonce keeps a retry after an unclear failure from
                    # posting a second answer.
                    sent = await reply(
                        self.channel,
                        self._message_id,
                        content=content,
                        nonce=self._message_id,
                    )
                    self._id = sent.id
                    await self._answers.remember(self._message_id, sent.id)
                    return
        await self.channel.get_partial_message(self._id).edit(
            content=content, allowed_mentions=allowed_mentions
        )


async def reply(channel: Any, message_id: int, **content: Any) -> Any:
    """Reply without pinging anyone, also if the message was deleted."""
    return await channel.send(
        **content,
        reference=discord.MessageReference(
            message_id=message_id,
            channel_id=channel.id,
            guild_id=channel.guild.id,
            fail_if_not_exists=False,
        ),
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _attach(channel: Any, answer_id: int, file: discord.File) -> bool:
    """Add the file to a message. Return False if it is certainly not there."""
    try:
        answer = await channel.fetch_message(answer_id)
    except (discord.DiscordException, aiohttp.ClientError, OSError):
        logger.warning("The answer for a file could not be read", exc_info=True)
        return False
    if len(answer.attachments) >= _MAX_ATTACHMENTS:
        return False
    try:
        await answer.edit(
            attachments=[*answer.attachments, file],
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        # After a server error the file may be there; do not post it twice.
        if exc.status >= 500:
            raise
        logger.warning("Discord refused a file on the answer", exc_info=True)
        return False
    return True
