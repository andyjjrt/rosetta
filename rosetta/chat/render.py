"""Render streaming run events into Discord messages."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from typing import Final, assert_never

import aiohttp
import anyio
import discord

from rosetta.answers import Answer
from rosetta.chat.events import (
    Cancelled,
    Completed,
    Failed,
    RunEvent,
    TextPreview,
    ToolFinished,
    ToolStarted,
)
from rosetta.chat.steps import Steps

DISCORD_MESSAGE_LIMIT: Final = 2000
FINAL_CHUNK_LIMIT: Final = 1900
EMPTY_REPLY: Final = "No response."
FAILED_REPLY: Final = "Something went wrong. Please try again."
CANCELLED_REPLY: Final = "Cancelled."

_FENCE_OPEN_RE: Final = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\n]*)$")

# discord.py lets connection errors through as they are. A short network failure
# must not be treated as a refusal.
DISCORD_ERRORS: Final = (
    discord.HTTPException,
    aiohttp.ClientError,
    OSError,
    TimeoutError,
)
_DELIVERY_ATTEMPTS: Final = 4

logger = logging.getLogger(__name__)


class RenderRejected(Exception):
    """Discord refused an edit or follow-up send."""


@dataclass(slots=True)
class _RenderState:
    message_id: str | None = None
    text: str = ""
    steps: Steps = field(default_factory=Steps)
    last_shown: str | None = None
    last_edit_at: float | None = None
    dirty: bool = False


async def render(
    preview: Answer,
    events: AsyncIterable[RunEvent],
    *,
    edit_interval: float = 1.0,
) -> None:
    iterator = aiter(events)
    aclose = getattr(events, "aclose", None)
    if aclose is None and iterator is not events:
        aclose = getattr(iterator, "aclose", None)

    state = _RenderState()
    started_at = anyio.current_time()
    terminal: Completed | Failed | Cancelled | None = None
    reader_error: Exception | None = None
    update_event = anyio.Event()
    done_event = anyio.Event()

    async def _reader() -> None:
        nonlocal terminal, reader_error
        try:
            async for event in iterator:
                match event:
                    case TextPreview(message_id=message_id, text=text):
                        state.message_id = message_id
                        state.text = text
                        state.dirty = True
                        update_event.set()
                    case ToolStarted(call_id=call_id, tool=tool, arguments=arguments):
                        if state.steps.start(call_id, tool, arguments):
                            state.dirty = True
                            update_event.set()
                    case ToolFinished(call_id=call_id, ok=ok, code=code):
                        if state.steps.finish(call_id, ok, code):
                            state.dirty = True
                            update_event.set()
                    case Completed() | Failed() | Cancelled():
                        terminal = event
                        break
                    case unreachable:
                        assert_never(unreachable)
        except Exception as exc:
            reader_error = exc
        finally:
            done_event.set()
            update_event.set()

    async def _flusher() -> None:
        nonlocal update_event
        while True:
            if done_event.is_set():
                return
            if not state.dirty:
                waiter = update_event
                await waiter.wait()
                update_event = anyio.Event()
                continue

            if state.last_edit_at is not None and edit_interval > 0:
                remaining = (state.last_edit_at + edit_interval) - anyio.current_time()
                if remaining > 0:
                    with anyio.move_on_after(remaining):
                        await done_event.wait()
                    if done_event.is_set():
                        return

            if done_event.is_set():
                return

            state.dirty = False
            content = _format_preview(state)
            if not content or content == state.last_shown:
                continue

            ok = await _edit_preview(preview, content)
            state.last_edit_at = anyio.current_time()
            if ok:
                state.last_shown = content

    try:
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(_flusher)
                await _reader()
        except* RenderRejected as exc_group:
            raise exc_group.exceptions[0] from None

        if reader_error is not None:
            raise reader_error

        summary = state.steps.summary(anyio.current_time() - started_at)
        chunks = _final_chunks(terminal, summary)
        await _deliver_final(preview, chunks, state.last_shown, edit_interval)
    finally:
        if callable(aclose):
            await _close_stream(aclose)


def _format_preview(state: _RenderState) -> str:
    steps = str(state.steps)
    if not steps:
        return state.text[-DISCORD_MESSAGE_LIMIT:]
    text = state.text[-(DISCORD_MESSAGE_LIMIT - len(steps) - 2) :]
    return f"{steps}\n\n{text}" if text.strip() else steps


def _final_chunks(
    terminal: Completed | Failed | Cancelled | None, summary: str
) -> list[str]:
    match terminal:
        case Completed(text=text):
            answer = text if text is not None and text.strip() else EMPTY_REPLY
        case Cancelled():
            answer = CANCELLED_REPLY
        case Failed() | None:
            answer = FAILED_REPLY
        case unreachable:
            assert_never(unreachable)
    return split_message(
        f"{summary}\n\n{answer}" if summary else answer, FINAL_CHUNK_LIMIT
    )


async def _deliver_final(
    preview: Answer,
    chunks: list[str],
    last_shown: str | None,
    retry_delay: float,
) -> None:
    first, *rest = chunks
    if first != last_shown:
        await _call_with_retry(
            lambda: preview.edit(
                content=first,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
            operation="edit final response",
            retry_delay=retry_delay,
        )
    for chunk in rest:
        await _call_with_retry(
            lambda text=chunk: preview.channel.send(
                content=text,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
            operation="send follow-up chunk",
            retry_delay=retry_delay,
        )


async def _edit_preview(preview: Answer, content: str) -> bool:
    try:
        await preview.edit(
            content=content,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.NotFound, discord.Forbidden) as exc:
        logger.warning("Discord rejected preview edit (status=%s)", exc.status)
        raise RenderRejected("Discord rejected preview edit") from exc
    except DISCORD_ERRORS as exc:
        logger.warning("Transient Discord error on preview edit: %s", error_label(exc))
        return False
    return True


async def _call_with_retry(
    call,
    *,
    operation: str,
    retry_delay: float,
) -> None:
    for attempt in range(1, _DELIVERY_ATTEMPTS + 1):
        try:
            await call()
            return
        except (discord.NotFound, discord.Forbidden) as exc:
            logger.warning("Discord rejected %s (status=%s)", operation, exc.status)
            raise RenderRejected(f"Discord rejected {operation}") from exc
        except DISCORD_ERRORS as exc:
            logger.warning(
                "Discord error on %s, attempt %d of %d: %s",
                operation,
                attempt,
                _DELIVERY_ATTEMPTS,
                error_label(exc),
            )
            if attempt == _DELIVERY_ATTEMPTS:
                raise RenderRejected(f"Discord rejected {operation}") from exc
            await anyio.sleep(retry_delay)
            retry_delay *= 2


def error_label(exc: BaseException) -> str:
    """Describe a Discord failure without its text, which may quote the message."""
    status = getattr(exc, "status", None)
    name = type(exc).__name__
    return name if status is None else f"{name} (status={status})"


async def _close_stream(aclose) -> None:
    with anyio.CancelScope(shield=True):
        try:
            await aclose()
        except (OSError, RuntimeError) as exc:
            logger.warning("Event stream cleanup failed: %s", type(exc).__name__)
            if sys.exception() is None:
                raise


def split_message(text: str, limit: int = FINAL_CHUNK_LIMIT) -> list[str]:
    """Split text into Discord-sized chunks, preserving fenced code blocks."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut, sep_len = _choose_split(remaining, limit)
        head = remaining[:cut]
        tail = remaining[cut + sep_len :]

        open_fence = _fence_state_at(head)
        if open_fence is not None:
            fence_str, lang = open_fence
            chunk = f"{head}\n{fence_str}"
            if not tail.strip():
                chunks.append(chunk)
                remaining = ""
                break
            reopen = f"{fence_str}{lang}\n"
            # Guard against an absurdly long info string preventing forward progress.
            if len(reopen) + len(fence_str) + 1 >= limit:
                reopen = f"{fence_str}\n"
            remaining = f"{reopen}{tail}"
        else:
            chunk = head
            remaining = tail

        chunks.append(chunk)
        if not remaining.strip():
            break

    if remaining and (remaining.strip() or not chunks):
        chunks.append(remaining)
    return chunks


def _fence_state_at(text: str) -> tuple[str, str] | None:
    open_fence: tuple[str, str] | None = None
    for line in text.splitlines():
        if open_fence is None:
            match = _FENCE_OPEN_RE.match(line)
            if match is not None:
                fence, info = match.group(1), match.group(2).strip()
                if fence[0] == "`" and "`" in info:
                    continue
                open_fence = (fence, info)
        else:
            fence = open_fence[0]
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence)
                and set(stripped.rstrip()) == {fence[0]}
            ):
                open_fence = None
    return open_fence


def _fits_with_fence(head: str, limit: int) -> bool:
    open_fence = _fence_state_at(head)
    if open_fence is None:
        return len(head) <= limit
    return len(head) + len(open_fence[0]) + 1 <= limit


def _ends_with_empty_fence(head: str) -> bool:
    """True when the last line of head itself opened a still-open fence."""
    if _fence_state_at(head) is None:
        return False
    if "\n" not in head:
        return True
    before_last, _ = head.rsplit("\n", 1)
    return _fence_state_at(before_last) is None


def _choose_split(text: str, limit: int) -> tuple[int, int]:
    # Try paragraph ("\n\n"), line ("\n"), then word (" " / "\t") boundaries.
    for sep in ("\n\n", "\n"):
        search_end = min(len(text), limit + len(sep))
        pos = text.rfind(sep, 0, search_end)
        while pos > 0:
            head = text[:pos]
            if (
                head.strip()
                and _fits_with_fence(head, limit)
                and not _ends_with_empty_fence(head)
            ):
                return pos, len(sep)
            pos = text.rfind(sep, 0, pos)

    # Word boundary: last space or tab whose head fits.
    pos = min(len(text) - 1, limit)
    while pos > 0:
        if text[pos] in (" ", "\t"):
            head = text[:pos]
            if head.strip() and _fits_with_fence(head, limit):
                return pos, 1
        pos -= 1

    # Hard cut: back off only as much as needed to close an open fence.
    cut = limit
    while cut > 1 and not _fits_with_fence(text[:cut], limit):
        cut -= 1
    return cut, 0
