"""Tests for rosetta.chat.cog."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import discord
import pytest

from rosetta.chat.cog import (
    BUSY_REPLY,
    RESET_OWNER_ONLY_REPLY,
    RESET_REPLY,
    UNAVAILABLE_REPLY,
    ChatCog,
)
from rosetta.chat.events import Completed, RunEvent, TextPreview
from rosetta.chat.pending import PendingRun
from rosetta.chat.render import FAILED_REPLY, PLACEHOLDER
from rosetta.chat.weftline import AlreadyHandled, Busy, RunRequest, Unavailable

pytestmark = pytest.mark.anyio

BOT_ID = 999999


class _FakeResponse:
    def __init__(self, status: int, reason: str = "error") -> None:
        self.status = status
        self.reason = reason


def _http_exc(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(_FakeResponse(status), f"http {status}")


def _assert_no_mentions(mentions: discord.AllowedMentions | None) -> None:
    assert mentions is not None
    assert mentions.to_dict() == discord.AllowedMentions.none().to_dict()


@dataclass
class _FakeChannel:
    id: int
    parent: Any = None
    sent: list[tuple[str, discord.AllowedMentions | None]] = field(default_factory=list)
    partial_messages: dict[int, _FakePreview] = field(default_factory=dict)

    async def send(
        self,
        content: str = "",
        *,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> _FakePreview:
        self.sent.append((content, allowed_mentions))
        return _FakePreview(id=8000 + len(self.sent), channel=self)

    def get_partial_message(self, message_id: int) -> _FakePreview:
        preview = self.partial_messages.get(message_id)
        if preview is None:
            preview = _FakePreview(id=message_id, channel=self)
            self.partial_messages[message_id] = preview
        return preview


@dataclass
class _FakePreview:
    id: int
    channel: _FakeChannel
    edits: list[tuple[str, discord.AllowedMentions | None]] = field(
        default_factory=list
    )
    deleted: bool = False
    edit_error: Exception | None = None
    delete_error: Exception | None = None

    async def edit(
        self,
        *,
        content: str,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append((content, allowed_mentions))

    async def delete(self) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


@dataclass
class _FakeGuild:
    id: int


@dataclass
class _FakeVoiceState:
    channel: Any


@dataclass
class _FakeAuthor:
    id: int
    bot: bool = False
    voice: _FakeVoiceState | None = None


@dataclass
class _FakeMessage:
    id: int
    content: str
    guild: _FakeGuild | None
    channel: _FakeChannel
    author: _FakeAuthor
    webhook_id: int | None = None
    reference: Any = None
    reply_error: Exception | None = None
    replies: list[tuple[str, bool, discord.AllowedMentions | None]] = field(
        default_factory=list
    )
    preview: _FakePreview | None = None

    async def reply(
        self,
        content: str,
        *,
        mention_author: bool = True,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> _FakePreview:
        if self.reply_error is not None:
            raise self.reply_error
        self.replies.append((content, mention_author, allowed_mentions))
        if self.preview is None:
            self.preview = _FakePreview(id=5000 + self.id, channel=self.channel)
        return self.preview


class _FakeBot:
    def __init__(self, user_id: int | None = BOT_ID) -> None:
        self.user = _FakeAuthor(id=user_id, bot=True) if user_id is not None else None
        self.ready = asyncio.Event()
        self.ready.set()
        self.cached_channels: dict[int, Any] = {}
        self.fetch_results: list[Any] = []
        self.fetch_calls: list[int] = []

    async def is_owner(self, user: Any) -> bool:
        return user.id == 30

    async def wait_until_ready(self) -> None:
        await self.ready.wait()

    def get_channel(self, channel_id: int) -> Any:
        return self.cached_channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> Any:
        self.fetch_calls.append(channel_id)
        if not self.fetch_results:
            raise _http_exc(discord.NotFound, 404)
        result = self.fetch_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class _FakePolicyStore:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[int, int]] = []

    async def allows(self, guild_id: int, channel_id: int) -> bool:
        self.calls.append((guild_id, channel_id))
        return self.allowed


class _FakeHandle:
    def __init__(
        self,
        events: list[RunEvent] | None = None,
        *,
        run_id: str | None = "run_01",
        stream_factory: Any = None,
    ) -> None:
        self.run_id = run_id
        self._events = events if events is not None else [Completed(text="hello")]
        self._stream_factory = stream_factory
        self.cancelled = False
        self.finished = False
        self.order: list[str] = []

    def __aiter__(self) -> AsyncIterator[RunEvent]:
        if self._stream_factory is not None:
            return self._stream_factory()
        return self._default_stream()

    async def _default_stream(self) -> AsyncIterator[RunEvent]:
        for event in self._events:
            yield event

    async def cancel(self) -> None:
        self.cancelled = True
        self.order.append("cancel")

    async def finish(self) -> None:
        self.finished = True
        self.order.append("finish")


class _FakeRuns:
    def __init__(self, handler: Any = None) -> None:
        self.requests: list[RunRequest] = []
        self.resets: list[str] = []
        self.reset_error: Exception | None = None
        self._handler = handler

    async def reset_session(self, session: str) -> None:
        self.resets.append(session)
        if self.reset_error is not None:
            raise self.reset_error

    async def run(self, request: RunRequest) -> _FakeHandle:
        self.requests.append(request)
        if self._handler is not None:
            result = await self._handler(request)
            return result
        return _FakeHandle()


def _make_message(
    *,
    message_id: int = 101,
    content: str = f"<@{BOT_ID}> hi there",
    guild_id: int | None = 10,
    channel_id: int = 20,
    parent_channel_id: int | None = None,
    author_id: int = 30,
    author_bot: bool = False,
    voice_channel_id: int | None = None,
) -> _FakeMessage:
    parent = (
        _FakeChannel(id=parent_channel_id) if parent_channel_id is not None else None
    )
    channel = _FakeChannel(id=channel_id, parent=parent)
    voice = (
        _FakeVoiceState(channel=_FakeChannel(id=voice_channel_id))
        if voice_channel_id is not None
        else None
    )
    return _FakeMessage(
        id=message_id,
        content=content,
        guild=_FakeGuild(id=guild_id) if guild_id is not None else None,
        channel=channel,
        author=_FakeAuthor(id=author_id, bot=author_bot, voice=voice),
    )


async def test_non_bot_messages_never_call_policy_store() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    runs = _FakeRuns()
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    # Plain message without mention, DM, and bot author.
    for msg in (
        _make_message(content="just chatting"),
        _make_message(guild_id=None),
        _make_message(author_bot=True),
    ):
        await cog.on_message(msg)  # type: ignore[arg-type]
        assert msg.replies == []

    assert policies.calls == []
    assert runs.requests == []


async def test_disallowed_channel_stays_silent() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=False)
    runs = _FakeRuns()
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    msg = _make_message()
    await cog.on_message(msg)  # type: ignore[arg-type]

    assert policies.calls == [(10, 20)]
    assert msg.replies == []
    assert runs.requests == []


async def test_happy_path_context_strings_and_thread_policy() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    handle = _FakeHandle([TextPreview("m1", "hi"), Completed(text="final answer")])

    async def start(_req: RunRequest) -> _FakeHandle:
        return handle

    runs = _FakeRuns(start)
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    # Thread (id=200) under parent channel (id=20), user NOT in voice.
    msg = _make_message(
        message_id=501,
        guild_id=10,
        channel_id=200,
        parent_channel_id=20,
        author_id=30,
        voice_channel_id=None,
    )
    await cog.on_message(msg)  # type: ignore[arg-type]

    # Policy checked with parent channel ID, run uses thread's own ID.
    assert policies.calls == [(10, 20)]
    assert len(runs.requests) == 1
    req = runs.requests[0]
    assert req.channel_id == 200
    assert req.session == "10:200:30"
    assert req.metadata == {"channel_id": "200", "message_id": "501"}
    assert all(isinstance(v, str) for v in req.context.values())
    assert "voice_channel_id" not in req.context
    assert req.context == {
        "user_id": "30",
        "guild_id": "10",
        "channel_id": "200",
        "message_id": "501",
    }

    assert len(msg.replies) == 1
    assert msg.replies[0][:2] == (PLACEHOLDER, False)
    _assert_no_mentions(msg.replies[0][2])
    assert msg.preview is not None
    assert msg.preview.edits[-1][0] == "final answer"
    _assert_no_mentions(msg.preview.edits[-1][1])
    assert handle.finished is True
    assert handle.cancelled is False

    # User IN voice includes string voice_channel_id.
    msg_voice = _make_message(message_id=502, voice_channel_id=777)
    await cog.on_message(msg_voice)  # type: ignore[arg-type]
    assert runs.requests[1].context["voice_channel_id"] == "777"
    assert all(isinstance(v, str) for v in runs.requests[1].context.values())


async def test_placeholder_reply_refused_stops_without_starting_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    runs = _FakeRuns()
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    msg = _make_message(content=f"<@{BOT_ID}> super-secret-user-text")
    msg.reply_error = _http_exc(discord.Forbidden, 403)

    with caplog.at_level(logging.WARNING, logger="rosetta.chat.cog"):
        await cog.on_message(msg)  # type: ignore[arg-type]

    assert runs.requests == []
    assert all("super-secret-user-text" not in rec.message for rec in caplog.records)


async def test_run_errors_busy_already_handled_unavailable_unattached_and_unexpected() -> (
    None
):
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]

    # 1. No runs attached yet.
    msg_unattached = _make_message(message_id=1)
    await cog.on_message(msg_unattached)  # type: ignore[arg-type]
    assert msg_unattached.preview is not None
    assert [c for c, _ in msg_unattached.preview.edits] == [UNAVAILABLE_REPLY]
    _assert_no_mentions(msg_unattached.preview.edits[0][1])

    # 2. Busy.
    async def raise_busy(_req: RunRequest) -> _FakeHandle:
        raise Busy

    cog.attach(_FakeRuns(raise_busy))  # type: ignore[arg-type]
    msg_busy = _make_message(message_id=2)
    await cog.on_message(msg_busy)  # type: ignore[arg-type]
    assert msg_busy.preview is not None
    assert [c for c, _ in msg_busy.preview.edits] == [BUSY_REPLY]
    _assert_no_mentions(msg_busy.preview.edits[0][1])

    # 3. AlreadyHandled -> deletes placeholder.
    async def raise_dup(_req: RunRequest) -> _FakeHandle:
        raise AlreadyHandled

    cog.attach(_FakeRuns(raise_dup))  # type: ignore[arg-type]
    msg_dup = _make_message(message_id=3)
    await cog.on_message(msg_dup)  # type: ignore[arg-type]
    assert msg_dup.preview is not None
    assert msg_dup.preview.deleted is True
    assert msg_dup.preview.edits == []

    # 4. Unavailable.
    async def raise_unavail(_req: RunRequest) -> _FakeHandle:
        raise Unavailable("down")

    cog.attach(_FakeRuns(raise_unavail))  # type: ignore[arg-type]
    msg_unavail = _make_message(message_id=4)
    await cog.on_message(msg_unavail)  # type: ignore[arg-type]
    assert msg_unavail.preview is not None
    assert [c for c, _ in msg_unavail.preview.edits] == [UNAVAILABLE_REPLY]
    _assert_no_mentions(msg_unavail.preview.edits[0][1])

    # 5. Unexpected error + edit failure does not raise out of listener.
    async def raise_boom(_req: RunRequest) -> _FakeHandle:
        raise RuntimeError("surprise")

    cog.attach(_FakeRuns(raise_boom))  # type: ignore[arg-type]
    msg_boom = _make_message(message_id=5)
    msg_boom.preview = _FakePreview(id=5005, channel=msg_boom.channel)
    msg_boom.preview.edit_error = _http_exc(discord.HTTPException, 500)
    await cog.on_message(msg_boom)  # type: ignore[arg-type]


async def test_render_rejected_cancels_and_finishes() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    handle = _FakeHandle([Completed(text="answer")])

    async def start(_req: RunRequest) -> _FakeHandle:
        return handle

    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(_FakeRuns(start))  # type: ignore[arg-type]

    msg = _make_message(message_id=601)
    msg.preview = _FakePreview(id=5601, channel=msg.channel)
    msg.preview.edit_error = _http_exc(discord.NotFound, 404)

    await cog.on_message(msg)  # type: ignore[arg-type]
    assert handle.order == ["cancel", "finish"]


async def test_network_failure_while_reporting_an_error_still_finishes() -> None:
    async def broken_stream() -> AsyncIterator[RunEvent]:
        raise RuntimeError("stream exploded")
        yield Completed(text="never")  # pragma: no cover

    handle = _FakeHandle(stream_factory=broken_stream)

    async def start(_req: RunRequest) -> _FakeHandle:
        return handle

    cog = ChatCog(_FakeBot(), _FakePolicyStore(allowed=True), edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(_FakeRuns(start))  # type: ignore[arg-type]
    msg = _make_message(message_id=603)
    msg.preview = _FakePreview(id=5603, channel=msg.channel)
    msg.preview.edit_error = OSError("network is down")

    await cog.on_message(msg)  # type: ignore[arg-type]

    assert handle.order == ["cancel", "finish"]


async def test_unexpected_render_error_edits_failed_cancels_and_finishes() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)

    async def broken_stream() -> AsyncIterator[RunEvent]:
        raise RuntimeError("stream exploded")
        yield Completed(text="never")  # pragma: no cover

    handle = _FakeHandle(stream_factory=broken_stream)

    async def start(_req: RunRequest) -> _FakeHandle:
        return handle

    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(_FakeRuns(start))  # type: ignore[arg-type]

    msg = _make_message(message_id=602)
    await cog.on_message(msg)  # type: ignore[arg-type]

    assert msg.preview is not None
    assert [c for c, _ in msg.preview.edits] == [FAILED_REPLY]
    _assert_no_mentions(msg.preview.edits[0][1])
    assert handle.order == ["cancel", "finish"]


async def test_two_users_do_not_block_each_other() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    release_first = asyncio.Event()
    first_started = asyncio.Event()

    async def slow_stream() -> AsyncIterator[RunEvent]:
        first_started.set()
        await release_first.wait()
        yield Completed(text="first done")

    handles: dict[int, _FakeHandle] = {
        701: _FakeHandle(stream_factory=slow_stream, run_id="run_1"),
        702: _FakeHandle([Completed(text="second done")], run_id="run_2"),
    }

    async def start(req: RunRequest) -> _FakeHandle:
        return handles[req.message_id]

    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(_FakeRuns(start))  # type: ignore[arg-type]

    m1 = _make_message(message_id=701, author_id=1)
    m2 = _make_message(message_id=702, author_id=2)

    t1 = asyncio.create_task(cog.on_message(m1))  # type: ignore[arg-type]
    await asyncio.wait_for(first_started.wait(), timeout=1.0)

    # Second user finishes while first user is still streaming.
    await asyncio.wait_for(cog.on_message(m2), timeout=1.0)  # type: ignore[arg-type]
    assert m2.preview is not None
    assert [c for c, _ in m2.preview.edits] == ["second done"]
    _assert_no_mentions(m2.preview.edits[0][1])
    assert handles[702].finished is True
    assert handles[701].finished is False

    release_first.set()
    await asyncio.wait_for(t1, timeout=1.0)
    assert m1.preview is not None
    assert [c for c, _ in m1.preview.edits] == ["first done"]
    _assert_no_mentions(m1.preview.edits[0][1])
    assert handles[701].finished is True


async def test_shutdown_mid_render_calls_neither_cancel_nor_finish_and_ignores_new_messages() -> (
    None
):
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    in_render = asyncio.Event()

    async def hanging_stream() -> AsyncIterator[RunEvent]:
        in_render.set()
        await asyncio.Event().wait()
        yield Completed(text="never")  # pragma: no cover

    handle = _FakeHandle(stream_factory=hanging_stream)

    async def start(_req: RunRequest) -> _FakeHandle:
        return handle

    runs = _FakeRuns(start)
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    msg = _make_message(message_id=801)
    task = asyncio.create_task(cog.on_message(msg))  # type: ignore[arg-type]
    await asyncio.wait_for(in_render.wait(), timeout=1.0)

    await cog.aclose()
    await cog.aclose()  # idempotent
    await asyncio.wait_for(task, timeout=1.0)

    assert handle.cancelled is False
    assert handle.finished is False

    # Messages arriving after aclose are ignored.
    after_msg = _make_message(message_id=802)
    await cog.on_message(after_msg)  # type: ignore[arg-type]
    assert after_msg.replies == []
    assert len(runs.requests) == 1


async def test_on_recovered_waits_for_ready_fetches_channel_and_renders() -> None:
    bot = _FakeBot()
    bot.ready.clear()
    policies = _FakePolicyStore(allowed=True)
    cog = ChatCog(
        bot,  # type: ignore[arg-type]
        policies,  # type: ignore[arg-type]
        edit_interval=0.0,
        recovery_retry_delay=0.01,
        recovery_max_attempts=3,
    )

    thread_channel = _FakeChannel(id=9001, parent=_FakeChannel(id=20))
    # First fetch fails transiently (503), second succeeds with the thread channel.
    bot.fetch_results = [_http_exc(discord.HTTPException, 503), thread_channel]

    record = PendingRun(
        message_id=901,
        channel_id=9001,
        preview_id=9901,
        run_id="run_rec",
        created_at=100.0,
    )
    handle = _FakeHandle([Completed(text="recovered reply")], run_id="run_rec")

    rec_task = asyncio.create_task(cog.on_recovered(record, handle))  # type: ignore[arg-type]
    await asyncio.sleep(0.02)
    assert bot.fetch_calls == []  # still waiting for bot.wait_until_ready()

    bot.ready.set()
    await asyncio.wait_for(rec_task, timeout=1.0)

    assert bot.fetch_calls == [9001, 9001]
    preview = thread_channel.partial_messages[9901]
    assert [c for c, _ in preview.edits] == ["recovered reply"]
    _assert_no_mentions(preview.edits[0][1])
    assert handle.finished is True
    assert handle.cancelled is False


async def test_on_recovered_channel_gone_or_forbidden_cancels_and_finishes() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    cog = ChatCog(
        bot,  # type: ignore[arg-type]
        policies,  # type: ignore[arg-type]
        edit_interval=0.0,
        recovery_retry_delay=0.0,
    )

    for exc in (_http_exc(discord.NotFound, 404), _http_exc(discord.Forbidden, 403)):
        bot.fetch_results = [exc]
        handle = _FakeHandle(run_id="run_gone")
        record = PendingRun(1, 555, 666, "run_gone", 100.0)
        await cog.on_recovered(record, handle)  # type: ignore[arg-type]
        assert handle.order == ["cancel", "finish"]


async def test_on_recovered_exhausted_transient_errors_finishes() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    cog = ChatCog(
        bot,  # type: ignore[arg-type]
        policies,  # type: ignore[arg-type]
        edit_interval=0.0,
        recovery_retry_delay=0.01,
        recovery_max_attempts=3,
    )
    bot.fetch_results = [
        _http_exc(discord.HTTPException, 502),
        _http_exc(discord.HTTPException, 502),
        _http_exc(discord.HTTPException, 502),
    ]
    handle = _FakeHandle(run_id="run_flaky")
    record = PendingRun(2, 777, 888, "run_flaky", 100.0)

    await cog.on_recovered(record, handle)  # type: ignore[arg-type]

    assert bot.fetch_calls == [777, 777, 777]
    assert handle.finished is True
    assert handle.cancelled is False


async def test_on_recovered_uses_cached_channel_and_handles_render_rejected() -> None:
    bot = _FakeBot()
    policies = _FakePolicyStore(allowed=True)
    cog = ChatCog(bot, policies, edit_interval=0.0)  # type: ignore[arg-type]

    cached = _FakeChannel(id=3001)
    preview = cached.get_partial_message(3999)
    preview.edit_error = _http_exc(discord.NotFound, 404)
    bot.cached_channels[3001] = cached

    handle = _FakeHandle([Completed(text="lost preview")], run_id="run_rej")
    record = PendingRun(3, 3001, 3999, "run_rej", 100.0)
    await cog.on_recovered(record, handle)  # type: ignore[arg-type]

    assert bot.fetch_calls == []
    assert handle.order == ["cancel", "finish"]


@pytest.mark.parametrize("word", ["reset", "Reset.", "重置對話", "清除對話！"])
async def test_reset_word_starts_a_new_conversation(word: str) -> None:
    runs = _FakeRuns()
    cog = ChatCog(_FakeBot(), _FakePolicyStore(allowed=True), edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    message = _make_message(content=f"<@{BOT_ID}> {word}")
    await cog.on_message(message)  # type: ignore[arg-type]

    assert runs.resets == ["10:20:30"]
    assert runs.requests == []
    assert message.preview is not None
    assert [text for text, _ in message.preview.edits] == [RESET_REPLY]
    _assert_no_mentions(message.preview.edits[0][1])


async def test_sentence_with_reset_goes_to_the_model() -> None:
    runs = _FakeRuns()
    cog = ChatCog(_FakeBot(), _FakePolicyStore(allowed=True), edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    await cog.on_message(  # type: ignore[arg-type]
        _make_message(content=f"<@{BOT_ID}> how do I reset my router?")
    )

    assert runs.resets == []
    assert len(runs.requests) == 1


@pytest.mark.parametrize(
    ("error", "reply"),
    [
        (Busy(), BUSY_REPLY),
        (Unavailable(), UNAVAILABLE_REPLY),
        (RuntimeError("bug"), UNAVAILABLE_REPLY),
    ],
)
async def test_failed_reset_is_not_reported_as_done(
    error: Exception, reply: str
) -> None:
    runs = _FakeRuns()
    runs.reset_error = error
    cog = ChatCog(_FakeBot(), _FakePolicyStore(allowed=True), edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    message = _make_message(content=f"<@{BOT_ID}> reset")
    await cog.on_message(message)  # type: ignore[arg-type]

    assert message.preview is not None
    assert [text for text, _ in message.preview.edits] == [reply]


async def test_only_the_bot_owner_can_reset() -> None:
    runs = _FakeRuns()
    cog = ChatCog(_FakeBot(), _FakePolicyStore(allowed=True), edit_interval=0.0)  # type: ignore[arg-type]
    cog.attach(runs)  # type: ignore[arg-type]

    message = _make_message(content=f"<@{BOT_ID}> reset", author_id=31)
    await cog.on_message(message)  # type: ignore[arg-type]

    assert runs.resets == []
    assert runs.requests == []
    assert message.preview is not None
    assert [text for text, _ in message.preview.edits] == [RESET_OWNER_ONLY_REPLY]
