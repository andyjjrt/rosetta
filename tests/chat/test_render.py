"""Tests for streaming run rendering into Discord messages."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import aiohttp
import anyio
import discord
import pytest

from rosetta.chat.events import (
    Cancelled,
    Completed,
    Failed,
    RunEvent,
    TextPreview,
    ToolFinished,
    ToolStarted,
)
from rosetta.chat.render import (
    CANCELLED_REPLY,
    DISCORD_MESSAGE_LIMIT,
    EMPTY_REPLY,
    FAILED_REPLY,
    FINAL_CHUNK_LIMIT,
    RenderRejected,
    render,
    split_message,
)

pytestmark = pytest.mark.anyio


@dataclass(slots=True)
class FakeHTTPResponse:
    status: int
    reason: str = "error"


def make_http_error(status: int) -> discord.HTTPException:
    resp = FakeHTTPResponse(status=status)
    if status == 404:
        return discord.NotFound(resp, "not found")  # type: ignore[arg-type]
    if status == 403:
        return discord.Forbidden(resp, "forbidden")  # type: ignore[arg-type]
    return discord.HTTPException(resp, "server error")  # type: ignore[arg-type]


def is_mentions_none(mentions: discord.AllowedMentions) -> bool:
    return (
        not mentions.everyone
        and not mentions.users
        and not mentions.roles
        and not mentions.replied_user
    )


@dataclass(slots=True)
class CallRecord:
    content: str
    allowed_mentions: discord.AllowedMentions
    at: float


@dataclass(slots=True)
class FakeChannel:
    sends: list[CallRecord] = field(default_factory=list)
    send_errors: list[Exception] = field(default_factory=list)

    async def send(
        self,
        *,
        content: str,
        allowed_mentions: discord.AllowedMentions,
    ) -> None:
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.sends.append(
            CallRecord(
                content=content,
                allowed_mentions=allowed_mentions,
                at=anyio.current_time(),
            )
        )


@dataclass(slots=True)
class FakePreview:
    channel: FakeChannel = field(default_factory=FakeChannel)
    edits: list[CallRecord] = field(default_factory=list)
    edit_errors: list[Exception] = field(default_factory=list)

    async def edit(
        self,
        *,
        content: str,
        allowed_mentions: discord.AllowedMentions,
    ) -> None:
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        self.edits.append(
            CallRecord(
                content=content,
                allowed_mentions=allowed_mentions,
                at=anyio.current_time(),
            )
        )


class ControlledStream:
    def __init__(self, items: list[RunEvent | float]) -> None:
        self._items = list(items)
        self.close_calls = 0

    def __aiter__(self) -> AsyncIterator[RunEvent]:
        return self

    async def __anext__(self) -> RunEvent:
        while self._items:
            item = self._items.pop(0)
            if isinstance(item, float):
                await anyio.sleep(item)
                continue
            return item
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.close_calls += 1


class PlainAsyncIterable:
    """AsyncIterable without an aclose method."""

    def __init__(self, events: list[RunEvent]) -> None:
        self._events = events

    def __aiter__(self) -> AsyncIterator[RunEvent]:
        events = list(self._events)

        class _Iter:
            def __aiter__(self) -> AsyncIterator[RunEvent]:
                return self

            async def __anext__(self) -> RunEvent:
                if not events:
                    raise StopAsyncIteration
                return events.pop(0)

        return _Iter()


async def test_throttling_newest_state_wins_and_final_not_delayed() -> None:
    preview = FakePreview()
    stream = ControlledStream(
        [
            TextPreview("m1", "first"),
            0.01,  # allow flusher to edit "first"
            TextPreview("m1", "second"),
            TextPreview("m1", "third"),
            0.01,  # still well within 5.0s edit_interval
            Completed("final @everyone"),
        ]
    )

    start = anyio.current_time()
    await render(preview, stream, edit_interval=5.0)
    elapsed = anyio.current_time() - start

    # Must not wait for the 5.0s preview interval to read/deliver the final event.
    assert elapsed < 0.2
    assert [e.content for e in preview.edits] == ["first", "final @everyone"]
    assert all(is_mentions_none(e.allowed_mentions) for e in preview.edits)
    assert preview.channel.sends == []
    assert stream.close_calls == 1


async def test_throttled_preview_flushes_newest_after_interval() -> None:
    preview = FakePreview()
    stream = ControlledStream(
        [
            TextPreview("m1", "one"),
            0.01,
            TextPreview("m1", "two"),
            TextPreview("m1", "three"),
            0.06,  # wait past 0.03s interval so "three" flushes while idle
            Completed("three"),
        ]
    )

    await render(preview, stream, edit_interval=0.03)

    # "two" was coalesced into "three"; "Completed('three')" did not re-edit unchanged preview.
    assert [e.content for e in preview.edits] == ["one", "three"]
    assert preview.edits[1].at - preview.edits[0].at >= 0.025
    assert stream.close_calls == 1


async def test_steps_collapse_when_the_answer_is_done() -> None:
    preview = FakePreview()
    stream = ControlledStream(
        [
            ToolStarted("c0", "skills.view"),
            0.02,
            ToolFinished("c0", True),
            0.02,
            ToolStarted("c1", "rosetta.mygo_search", {"text": "why"}),
            0.02,
            ToolFinished("c1", True),
            0.02,
            TextPreview("m1", "Found it"),
            0.02,
            ToolStarted("c2", "rosetta.mygo_send"),
            0.02,
            ToolFinished("c2", False, "not_found"),
            0.02,
            TextPreview("m2", "Sorry"),
            0.02,
            Completed("Sorry, no."),
        ]
    )

    await render(preview, stream, edit_interval=0.001)

    found = "-# 🔎 Looking for the scene: `why` ✓"
    failed = f"{found}\n-# 🎞️ Making the GIF ✗ not found"
    shown = [re.sub(r"\d\.\ds", "0.0s", edit.content) for edit in preview.edits]
    assert shown == [
        "-# 🔎 Looking for the scene: `why`…",
        found,
        f"{found}\n\nFound it",
        f"{found}\n-# 🎞️ Making the GIF…\n\nFound it",
        f"{failed}\n\nFound it",
        f"{failed}\n\nSorry",
        "-# 🔧 2 tool calls (1 failed) · 0.0s\n\nSorry, no.",
    ]


async def test_steps_stay_within_the_message_limit() -> None:
    preview = FakePreview()
    calls = [ToolStarted(f"c{n}", "unknown.tool") for n in range(50)]
    stream = ControlledStream(
        [TextPreview("m1", "A" * 3000), *calls, 0.02, Completed("done")]
    )
    await render(preview, stream, edit_interval=0.001)
    assert len(preview.edits[0].content) == DISCORD_MESSAGE_LIMIT
    assert preview.edits[0].content.count("Using a tool") == 6
    assert "-# +44 earlier\n" in preview.edits[0].content
    assert preview.edits[-1].content.endswith("\n\ndone")


@pytest.mark.parametrize(
    ("terminal", "expected"),
    [(Failed(), FAILED_REPLY), (Cancelled(), CANCELLED_REPLY)],
)
async def test_steps_collapse_when_the_run_does_not_complete(
    terminal: RunEvent, expected: str
) -> None:
    preview = FakePreview()
    stream = ControlledStream([ToolStarted("c1", "rosetta.music_queue"), terminal])
    await render(preview, stream, edit_interval=0.001)
    assert preview.edits[-1].content == f"-# 🔧 1 tool call · 0.0s\n\n{expected}"


async def test_long_answer_with_steps_is_split_within_the_limit() -> None:
    preview = FakePreview()
    calls = [
        ToolStarted(f"c{n}", "workspace.run", {"code": "x" * 500}) for n in range(9)
    ]
    stream = ControlledStream([*calls, Completed("word " * 700)])
    await render(preview, stream, edit_interval=0.001)
    chunks = [call.content for call in preview.edits[-1:] + preview.channel.sends]
    assert len(chunks) > 1
    assert all(len(chunk) <= FINAL_CHUNK_LIMIT for chunk in chunks)
    assert "".join(chunks).count("word") == 700


async def test_preview_over_discord_limit_shows_tail() -> None:
    long_text = "A" * 500 + "B" * 2000
    preview = FakePreview()
    stream = ControlledStream([TextPreview("m1", long_text), 0.01, Completed("done")])

    await render(preview, stream, edit_interval=0.01)

    assert len(preview.edits[0].content) == DISCORD_MESSAGE_LIMIT
    assert preview.edits[0].content == "B" * 2000
    assert preview.edits[1].content == "done"


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([Completed(None)], EMPTY_REPLY),
        ([Completed("")], EMPTY_REPLY),
        ([Completed("   \n\t  ")], EMPTY_REPLY),
        ([Failed()], FAILED_REPLY),
        ([Cancelled()], CANCELLED_REPLY),
        ([], FAILED_REPLY),
    ],
)
async def test_terminal_states_and_missing_terminal(
    events: list[RunEvent], expected: str
) -> None:
    preview = FakePreview()
    stream = ControlledStream(events)

    await render(preview, stream, edit_interval=0.01)

    assert [e.content for e in preview.edits] == [expected]
    assert preview.channel.sends == []
    assert stream.close_calls == 1


async def test_multi_chunk_final_edits_preview_and_sends_rest_without_mentions() -> (
    None
):
    part1 = "hello @everyone " + "a" * 1850
    part2 = "second @here " + "b" * 1880
    part3 = "third <@12345>"
    final_text = f"{part1}\n\n{part2}\n\n{part3}"
    preview = FakePreview()
    stream = ControlledStream([Completed(final_text)])

    await render(preview, stream, edit_interval=0.01)

    all_calls = preview.edits + preview.channel.sends
    assert len(preview.edits) == 1
    assert len(preview.channel.sends) == 2
    assert [c.content for c in all_calls] == [part1, part2, part3]
    assert all(len(c.content) <= FINAL_CHUNK_LIMIT for c in all_calls)
    assert all(is_mentions_none(c.allowed_mentions) for c in all_calls)


@pytest.mark.parametrize("status", [404, 403])
async def test_preview_not_found_or_forbidden_raises_render_rejected_at_once(
    status: int,
) -> None:
    preview = FakePreview(edit_errors=[make_http_error(status)])
    stream = ControlledStream(
        [TextPreview("m1", "hi"), 0.05, Completed("never reached")]
    )

    with pytest.raises(RenderRejected):
        await render(preview, stream, edit_interval=0.01)

    assert stream.close_calls == 1
    assert preview.channel.sends == []


async def test_preview_transient_http_error_logs_and_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    preview = FakePreview(edit_errors=[make_http_error(500)])
    stream = ControlledStream(
        [
            TextPreview("m1", "first attempt fails"),
            0.03,
            TextPreview("m1", "second attempt works"),
            0.03,
            Completed("final answer"),
        ]
    )

    with caplog.at_level("WARNING", logger="rosetta.chat.render"):
        await render(preview, stream, edit_interval=0.01)

    assert [e.content for e in preview.edits] == [
        "second attempt works",
        "final answer",
    ]
    assert any("500" in rec.message for rec in caplog.records)
    # User/model text must never appear in logs.
    assert all("first attempt fails" not in rec.message for rec in caplog.records)
    assert stream.close_calls == 1


async def test_short_network_failure_does_not_stop_the_answer() -> None:
    preview = FakePreview(
        edit_errors=[aiohttp.ServerDisconnectedError(), OSError("down"), TimeoutError()]
    )
    stream = ControlledStream([TextPreview("m1", "partial"), 0.02, Completed("final")])

    await render(preview, stream, edit_interval=0.01)

    assert [e.content for e in preview.edits] == ["final"]


async def test_final_edit_retries_then_succeeds() -> None:
    preview = FakePreview(edit_errors=[make_http_error(503) for _ in range(3)])
    stream = ControlledStream([Completed("recovered")])

    await render(preview, stream, edit_interval=0.01)

    assert [e.content for e in preview.edits] == ["recovered"]
    assert stream.close_calls == 1


async def test_final_edit_that_keeps_failing_raises_render_rejected() -> None:
    preview = FakePreview(edit_errors=[make_http_error(500) for _ in range(4)])
    stream = ControlledStream([Completed("boom")])

    with pytest.raises(RenderRejected):
        await render(preview, stream, edit_interval=0.01)

    assert stream.close_calls == 1


async def test_followup_send_retries_and_gives_up() -> None:
    text = ("a" * 1850) + "\n\n" + ("b" * 200)
    channel = FakeChannel(send_errors=[make_http_error(502)])
    preview = FakePreview(channel=channel)
    await render(preview, ControlledStream([Completed(text)]), edit_interval=0.01)
    assert len(channel.sends) == 1

    failing_channel = FakeChannel(send_errors=[make_http_error(502) for _ in range(4)])
    failing_preview = FakePreview(channel=failing_channel)
    with pytest.raises(RenderRejected):
        await render(
            failing_preview, ControlledStream([Completed(text)]), edit_interval=0.01
        )


async def test_plain_async_iterable_without_aclose_works() -> None:
    preview = FakePreview()
    await render(preview, PlainAsyncIterable([Completed("ok")]), edit_interval=0.01)
    assert [e.content for e in preview.edits] == ["ok"]


async def test_cancellation_closes_stream_exactly_once() -> None:
    preview = FakePreview()
    started = anyio.Event()

    class BlockingStream:
        close_calls = 0

        def __aiter__(self) -> AsyncIterator[RunEvent]:
            return self

        async def __anext__(self) -> RunEvent:
            if not started.is_set():
                started.set()
                return TextPreview("m1", "partial")
            await anyio.sleep(10)
            return Completed("never")

        async def aclose(self) -> None:
            self.close_calls += 1

    stream = BlockingStream()
    async with anyio.create_task_group() as tg:
        tg.start_soon(render, preview, stream)
        await started.wait()
        await anyio.sleep(0.01)
        tg.cancel_scope.cancel()

    assert stream.close_calls == 1


# --- split_message unit tests ---


def test_split_prefers_paragraph_then_line_then_word_and_preserves_text() -> None:
    # Paragraph preference
    text_para = ("a" * 60) + "\n\n" + ("b" * 30) + "\n" + ("c" * 30)
    chunks = split_message(text_para, limit=80)
    assert chunks == ["a" * 60, ("b" * 30) + "\n" + ("c" * 30)]

    # Line preference when no paragraph boundary fits
    text_line = ("a" * 50) + "\n" + ("b" * 40) + " " + ("c" * 10)
    chunks = split_message(text_line, limit=80)
    assert chunks == ["a" * 50, ("b" * 40) + " " + ("c" * 10)]

    # Word preference when no newline fits
    text_word = " ".join(["word"] * 25)
    chunks = split_message(text_word, limit=40)
    assert all(len(c) <= 40 for c in chunks)
    assert re.sub(r"\s+", "", "".join(chunks)) == re.sub(r"\s+", "", text_word)

    # Hard cut when a single word exceeds the limit
    huge = "z" * 100
    chunks = split_message(huge, limit=40)
    assert chunks == ["z" * 40, "z" * 40, "z" * 20]
    assert "".join(chunks) == huge


def test_split_code_fence_with_language_closes_and_reopens_within_limit() -> None:
    lines = [f"print({i})" for i in range(40)]
    text = "Intro:\n```python\n" + "\n".join(lines) + "\n```\nOutro"

    chunks = split_message(text, limit=120)

    assert len(chunks) > 1
    assert all(len(c) <= 120 for c in chunks)
    # First chunk opens ```python and closes with ```
    assert "```python\n" in chunks[0]
    assert chunks[0].endswith("\n```")
    # Middle chunks reopen with ```python and close with ```
    for mid in chunks[1:-1]:
        assert mid.startswith("```python\n")
        assert mid.endswith("\n```")
    # Final chunk reopens ```python and ends with Outro
    assert chunks[-1].startswith("```python\n")
    assert chunks[-1].endswith("Outro")
    # Every code line survived intact
    joined = "\n".join(chunks)
    for line in lines:
        assert line in joined


def test_split_code_fence_without_language_closes_and_reopens_within_limit() -> None:
    lines = [f"line_{i:02d}" for i in range(30)]
    text = "```\n" + "\n".join(lines) + "\n```"

    chunks = split_message(text, limit=80)

    assert len(chunks) > 1
    assert all(len(c) <= 80 for c in chunks)
    for chunk in chunks:
        assert chunk.startswith("```\n")
        assert chunk.endswith("\n```")
    joined = "\n".join(chunks)
    for line in lines:
        assert line in joined


def test_split_hard_cut_inside_code_fence_terminates_and_stays_in_limit() -> None:
    payload = "x" * 200
    text = f"```python\n{payload}\n```"

    chunks = split_message(text, limit=60)

    assert len(chunks) > 1
    assert all(len(c) <= 60 for c in chunks)
    assert all(c.startswith("```python\n") for c in chunks)
    assert all(c.endswith("\n```") for c in chunks)
    reconstructed = "".join(
        c.removeprefix("```python\n").removesuffix("\n```") for c in chunks
    )
    assert reconstructed == payload
