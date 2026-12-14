"""Discord cog that turns mentions and replies into Weftline runs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Coroutine
from typing import Any, Final

import discord
from discord.ext import commands

from rosetta.answers import Answer, Answers
from rosetta.chat.message import parse_message
from rosetta.chat.pending import PendingRun
from rosetta.chat.render import (
    DISCORD_ERRORS,
    FAILED_REPLY,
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
        answers: Answers | None = None,
        *,
        edit_interval: float = 1.0,
        typing_interval: float = 8.0,
        recovery_retry_delay: float = 1.0,
        recovery_max_attempts: int = 3,
    ) -> None:
        self._bot = bot
        self._policies = policies
        self._answers = answers or Answers()
        self._edit_interval = edit_interval
        # Discord shows the indicator for 10 seconds.
        self._typing_interval = typing_interval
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

        answer = self._answers.open(message.channel, parsed.message_id)
        if self._runs is None:
            logger.warning(
                "Weftline client not attached; refusing message_id=%s",
                parsed.message_id,
            )
            await self._say(answer, UNAVAILABLE_REPLY)
            return

        if parsed.text.casefold().strip(" .!。！") in RESET_WORDS:
            await self._say(answer, await self._reset(message.author, parsed.session))
            return

        request = RunRequest(
            message_id=parsed.message_id,
            channel_id=parsed.channel_id,
            session=parsed.session,
            text=parsed.text,
            context=parsed.context,
            metadata=parsed.metadata,
        )

        # Without permission to write here, a run would act but could not answer.
        if not await self._type(message.channel):
            return
        async with self._typing(answer):
            handle = await self._start_run(self._runs, request, answer)
            if handle is not None:
                await self._render_and_finish(answer, handle)

    async def _start_run(
        self, runs: WeftlineRuns, request: RunRequest, answer: Answer
    ) -> RunHandle | None:
        """Start the run, or tell the member why there is none."""
        try:
            return await runs.run(request)
        except Busy:
            await self._say(answer, BUSY_REPLY)
        except AlreadyHandled:
            pass
        except Unavailable:
            logger.warning("Weftline unavailable for message_id=%s", request.message_id)
            await self._say(answer, UNAVAILABLE_REPLY)
        except Exception:
            logger.exception(
                "Unexpected error starting run for message_id=%s", request.message_id
            )
            await self._say(answer, UNAVAILABLE_REPLY)
        return None

    async def _type(self, channel: Any) -> bool:
        """Show the typing indicator. Return False if the bot may not write here."""
        try:
            await channel.typing()
        except discord.Forbidden as exc:
            logger.warning(
                "May not write in channel_id=%s: %s", channel.id, error_label(exc)
            )
            return False
        except DISCORD_ERRORS as exc:
            logger.debug("Typing indicator failed: %s", error_label(exc))
        return True

    @contextlib.asynccontextmanager
    async def _typing(self, answer: Answer) -> AsyncIterator[None]:
        """Keep the typing indicator on until the answer appears."""

        async def keep_typing() -> None:
            while True:
                await asyncio.sleep(self._typing_interval)
                # Only a new message ends the indicator. Once the answer is there,
                # its last edit would leave the bot "typing" for seconds.
                if await answer.exists() or not await self._type(answer.channel):
                    return

        task = asyncio.create_task(keep_typing())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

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

        answer = self._answers.open(channel, record.message_id)
        if record.preview_id is None:
            await self._type(channel)
        async with self._typing(answer):
            await self._render_and_finish(answer, handle)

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
        answer: Answer,
        handle: RunHandle,
    ) -> None:
        try:
            await render(answer, handle, edit_interval=self._edit_interval)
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
            await self._say(answer, FAILED_REPLY)
            await handle.cancel()
            await handle.finish()
        else:
            await handle.finish()

    async def _say(self, answer: Answer, content: str) -> None:
        try:
            await answer.edit(
                content=content,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except DISCORD_ERRORS as exc:
            logger.warning("Failed to send a reply: %s", error_label(exc))
