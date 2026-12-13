"""Discord cog that turns mentions and replies into Weftline runs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any, Final

import discord
from discord.ext import commands

from rosetta.chat.message import parse_message
from rosetta.chat.pending import PendingRun
from rosetta.chat.render import (
    DISCORD_ERRORS,
    FAILED_REPLY,
    PLACEHOLDER,
    RenderRejected,
    error_label,
    render,
)
from rosetta.chat.weftline import (
    AlreadyHandled,
    Busy,
    RunHandle,
    RunRequest,
    Unavailable,
    WeftlineRuns,
)
from rosetta.settings.policy import GuildPolicyStore

logger = logging.getLogger(__name__)

BUSY_REPLY: Final = "Still answering your previous message. Please wait a moment."
RESET_REPLY: Final = (
    "Started a new conversation. I no longer remember our earlier messages here."
)
RESET_OWNER_ONLY_REPLY: Final = "Only the bot's owner can reset a conversation."
# The whole message has to be one of these, so ordinary sentences never match.
RESET_WORDS: Final = frozenset(
    {
        "reset",
        "new chat",
        "重置",
        "重設",
        "重置對話",
        "重設對話",
        "清除對話",
        "清空對話",
        "新對話",
    }
)
UNAVAILABLE_REPLY: Final = "Not available right now. Please try again later."


class _ChannelGone(Exception):
    pass


class _ChannelUnavailable(Exception):
    pass


class ChatCog(commands.Cog):
    """Routes allowed Discord mentions to Weftline and renders streamed answers."""

    def __init__(
        self,
        bot: commands.Bot,
        policies: GuildPolicyStore,
        *,
        edit_interval: float = 1.0,
        recovery_retry_delay: float = 1.0,
        recovery_max_attempts: int = 3,
    ) -> None:
        self._bot = bot
        self._policies = policies
        self._edit_interval = edit_interval
        self._recovery_retry_delay = recovery_retry_delay
        self._recovery_max_attempts = max(1, recovery_max_attempts)
        self._runs: WeftlineRuns | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    def attach(self, runs: WeftlineRuns) -> None:
        """Attach the Weftline client after constructing the cog."""
        self._runs = runs

    async def _run_tracked(self, coro: Coroutine[Any, Any, None]) -> None:
        if self._closing:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            await task
        except asyncio.CancelledError:
            if not self._closing:
                raise

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if self._closing:
            return
        await self._run_tracked(self._handle_message(message))

    async def on_recovered(self, record: PendingRun, handle: RunHandle) -> None:
        if self._closing:
            return
        await self._run_tracked(self._handle_recovered(record, handle))

    async def aclose(self) -> None:
        """Cancel and await all tracked tasks without cancelling Weftline runs."""
        self._closing = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _handle_message(self, message: discord.Message) -> None:
        bot_user = self._bot.user
        if bot_user is None:
            return

        parsed = parse_message(message, bot_user.id)
        if parsed is None:
            return

        if not await self._policies.allows(parsed.guild_id, parsed.policy_channel_id):
            return

        try:
            preview = await message.reply(
                PLACEHOLDER,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except DISCORD_ERRORS as exc:
            logger.warning(
                "Failed to send placeholder reply (channel_id=%s): %s",
                parsed.channel_id,
                error_label(exc),
            )
            return

        if self._runs is None:
            logger.warning(
                "Weftline client not attached; refusing message_id=%s",
                parsed.message_id,
            )
            await self._safe_edit(preview, UNAVAILABLE_REPLY)
            return

        if parsed.text.casefold().strip(" .!。！") in RESET_WORDS:
            await self._safe_edit(
                preview, await self._reset(message.author, parsed.session)
            )
            return

        request = RunRequest(
            message_id=parsed.message_id,
            channel_id=parsed.channel_id,
            preview_id=preview.id,
            session=parsed.session,
            text=parsed.text,
            context=parsed.context,
            metadata=parsed.metadata,
        )

        try:
            handle = await self._runs.run(request)
        except Busy:
            await self._safe_edit(preview, BUSY_REPLY)
            return
        except AlreadyHandled:
            await self._safe_delete(preview)
            return
        except Unavailable:
            logger.warning("Weftline unavailable for message_id=%s", parsed.message_id)
            await self._safe_edit(preview, UNAVAILABLE_REPLY)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Unexpected error starting run for message_id=%s", parsed.message_id
            )
            await self._safe_edit(preview, UNAVAILABLE_REPLY)
            return

        await self._render_and_finish(preview, handle)

    async def _reset(self, author: discord.abc.User, session: str) -> str:
        assert self._runs is not None
        try:
            if not await self._bot.is_owner(author):
                return RESET_OWNER_ONLY_REPLY
            await self._runs.reset_session(session)
        except Busy:
            return BUSY_REPLY
        except Unavailable:
            return UNAVAILABLE_REPLY
        except Exception:
            logger.exception("Unexpected error resetting a conversation")
            return UNAVAILABLE_REPLY
        return RESET_REPLY

    async def _handle_recovered(self, record: PendingRun, handle: RunHandle) -> None:
        await self._bot.wait_until_ready()
        try:
            channel = await self._resolve_channel(record.channel_id)
        except _ChannelGone:
            await handle.cancel()
            await handle.finish()
            return
        except _ChannelUnavailable:
            await handle.finish()
            return

        if not hasattr(channel, "get_partial_message"):
            logger.warning(
                "Recovered channel %s is not messageable; abandoning message_id=%s",
                record.channel_id,
                record.message_id,
            )
            await handle.cancel()
            await handle.finish()
            return

        preview = channel.get_partial_message(record.preview_id)
        await self._render_and_finish(preview, handle)

    async def _resolve_channel(self, channel_id: int) -> Any:
        channel = self._bot.get_channel(channel_id)
        if channel is not None:
            return channel

        for attempt in range(self._recovery_max_attempts):
            try:
                return await self._bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden) as exc:
                logger.warning(
                    "Recovered channel %s is gone or forbidden (status=%s)",
                    channel_id,
                    exc.status,
                )
                raise _ChannelGone from exc
            except DISCORD_ERRORS as exc:
                if attempt + 1 < self._recovery_max_attempts:
                    logger.warning(
                        "Transient Discord error fetching channel %s; retrying: %s",
                        channel_id,
                        error_label(exc),
                    )
                    if self._recovery_retry_delay > 0:
                        await asyncio.sleep(self._recovery_retry_delay)
                    continue
                logger.warning(
                    "Giving up fetching recovered channel %s after %s attempts: %s",
                    channel_id,
                    self._recovery_max_attempts,
                    error_label(exc),
                )
                raise _ChannelUnavailable from exc

        raise _ChannelUnavailable

    async def _render_and_finish(
        self,
        preview: discord.Message | discord.PartialMessage,
        handle: RunHandle,
    ) -> None:
        try:
            await render(preview, handle, edit_interval=self._edit_interval)
        except RenderRejected:
            await handle.cancel()
            await handle.finish()
        except asyncio.CancelledError:
            if self._closing:
                # Shutting down: leave the run and pending record intact for next start.
                raise
            await handle.cancel()
            await handle.finish()
            raise
        except Exception:
            logger.exception("Unexpected error rendering run %s", handle.run_id)
            await self._safe_edit(preview, FAILED_REPLY)
            await handle.cancel()
            await handle.finish()
        else:
            await handle.finish()

    async def _safe_edit(
        self,
        preview: discord.Message | discord.PartialMessage,
        content: str,
    ) -> None:
        try:
            await preview.edit(
                content=content,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except DISCORD_ERRORS as exc:
            logger.warning("Failed to edit placeholder: %s", error_label(exc))

    async def _safe_delete(
        self,
        preview: discord.Message | discord.PartialMessage,
    ) -> None:
        try:
            await preview.delete()
        except DISCORD_ERRORS as exc:
            logger.warning("Failed to delete placeholder: %s", error_label(exc))
