"""Full-stack tests with the real Weftline container and the bot's real MCP tools."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from weftline_plugin import FatalError

from rosetta.chat.cog import BUSY_REPLY, RESET_REPLY
from rosetta.chat.pending import PendingStore
from rosetta.chat.render import FAILED_REPLY
from rosetta.chat.weftline import WeftlineRuns
from rosetta.music.models import ErrorCode, Failure
from tests.integration.support import (
    CHANNEL_ID,
    REPO_ROOT,
    USER_ID,
    VOICE_CHANNEL_ID,
    WEFTLINE_IMAGE,
    BotSession,
    Chunk,
    FakeLLM,
    FatalRecorder,
    bot_session,
    docker_skip_reason,
    environment,
    has_tool_result,
    last_user_text,
    text_reply,
    tool_call_reply,
    tool_result_texts,
    wait_for_pending_empty,
    wait_for_tools,
)

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

_SKIP_REASON = docker_skip_reason()
if _SKIP_REASON is not None:
    pytest.skip(
        f"integration tests need Docker and {WEFTLINE_IMAGE}: {_SKIP_REASON}",
        allow_module_level=True,
    )

EXPECTED_TOOL_NAMES = {
    "skills__view",
    "rosetta__music_search",
    "rosetta__music_play",
    "rosetta__music_skip",
    "rosetta__music_stop",
    "rosetta__music_shuffle",
    "rosetta__music_set_loop",
    "rosetta__music_remove",
    "rosetta__music_move",
    "rosetta__music_queue",
    "rosetta__discord_read_messages",
    "rosetta__discord_search_messages",
    "rosetta__discord_server_info",
    "rosetta__mygo_search",
    "rosetta__mygo_send",
    "rosetta__image_view",
    "rosetta__workspace_upload",
    "rosetta__workspace_send",
}
BOUND_NAMES = {"user_id", "guild_id", "channel_id", "message_id", "voice_channel_id"}
WRONG_TOKEN = "wrong-weftline-token-0123456789abcdef"


async def test_mention_streams_answer_and_clears_pending(tmp_path: Path) -> None:
    gate = asyncio.Event()
    holder: dict[str, FakeLLM] = {}

    async def handler(_body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        return holder["llm"].held_reply("Hello ", "from Weftline", gate)

    async with environment(tmp_path, handler) as env:
        holder["llm"] = env.llm
        async with bot_session(env) as session:
            message = session.new_message("say hello")
            task = asyncio.create_task(session.handle(message))
            await env.llm.wait_for_requests(1, 10)
            await message.wait_for_preview()
            assert message.preview is not None
            await message.preview.wait_for(
                lambda preview: any("Hello" in text for text in preview.edits),
                10,
            )
            gate.set()
            await asyncio.wait_for(task, 10)

            assert message.preview.edits[-1] == "Hello from Weftline"
            assert await PendingStore(session.pending_path).all() == []
            assert session.fatal.exceptions == []


async def test_model_sees_exactly_the_bots_tools_without_bound_names(
    tmp_path: Path,
) -> None:
    async def handler(_body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        return text_reply("tools probe")

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            tools = await wait_for_tools(session)
            names = {tool["function"]["name"] for tool in tools}
            assert names == EXPECTED_TOOL_NAMES

            for tool in tools:
                function = tool["function"]
                parameters = function.get("parameters") or {}
                properties = set((parameters.get("properties") or {}).keys())
                assert properties.isdisjoint(BOUND_NAMES), (
                    f"{function['name']} leaks bound parameters: "
                    f"{properties & BOUND_NAMES}"
                )

            assert session.fatal.exceptions == []


async def test_model_is_offered_the_skills_and_can_read_one(tmp_path: Path) -> None:
    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "SKILL_MARKER" not in last_user_text(body):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("read")
        return tool_call_reply("skills__view", {"name": "mygo-gif"})

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            tools = {
                tool["function"]["name"]: tool for tool in await wait_for_tools(session)
            }
            catalog = tools["skills__view"]["function"]["description"]
            assert "- music: " in catalog
            assert "- mygo-gif: " in catalog

            await session.handle(session.new_message("SKILL_MARKER"))

            results = "\n".join(tool_result_texts(env.llm.requests[-1]))
            assert "# MyGO scene GIFs" in results


async def test_music_play_receives_author_ids_not_model_ids(tmp_path: Path) -> None:
    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "PLAY_MARKER" not in last_user_text(body):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("played")
        return tool_call_reply(
            "rosetta__music_play",
            {
                "url": "https://example.com/song",
                "user_id": "111",
                "voice_channel_id": "222",
            },
        )

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            await wait_for_tools(session)
            message = session.new_message(
                "PLAY_MARKER https://example.com/song",
                voice_channel_id=VOICE_CHANNEL_ID,
            )
            await session.handle(message)

            plays = [arguments for name, arguments in env.music.calls if name == "play"]
            assert len(plays) == 1
            call = plays[0]
            assert call["user_id"] == USER_ID
            assert call["voice_channel_id"] == VOICE_CHANNEL_ID
            assert call["user_id"] != 111
            assert call["voice_channel_id"] != 222
            assert message.preview is not None
            assert message.preview.edits[-1].startswith("-# 🔧 1 tool call · ")
            assert message.preview.edits[-1].endswith("s\n\nplayed")
            assert session.fatal.exceptions == []


async def test_voice_channel_missing_does_not_call_music_and_reports_context_error(
    tmp_path: Path,
) -> None:
    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "NOVOICE_MARKER" not in last_user_text(body):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("need voice")
        return tool_call_reply(
            "rosetta__music_play",
            {"url": "https://example.com/song", "user_id": "111"},
        )

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            await wait_for_tools(session)
            message = session.new_message("NOVOICE_MARKER https://example.com/song")
            await session.handle(message)

            assert not [
                arguments for name, arguments in env.music.calls if name == "play"
            ]

            phrase = "missing required context key: discord.voice_channel_id"
            skill = (REPO_ROOT / "weftline/skills/music/SKILL.md").read_text(
                encoding="utf-8"
            )
            assert phrase in skill

            results = tool_result_texts(env.llm.requests[-1])
            assert any(phrase in text for text in results)
            assert message.preview is not None
            assert message.preview.edits[-1] == "need voice"
            assert session.fatal.exceptions == []


async def test_message_search_gets_the_asker_from_the_bot(tmp_path: Path) -> None:
    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "SEARCH_MARKER" not in last_user_text(body):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("nothing")
        return tool_call_reply(
            "rosetta__discord_search_messages",
            {"query": "lunch", "user_id": "111", "channel_id": "222"},
        )

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            await wait_for_tools(session)
            message = session.new_message("SEARCH_MARKER")
            await session.handle(message)

            [(name, call)] = env.guild.calls
            assert name == "search"
            assert call["query"] == "lunch"
            # They decide what the member may read, so the model must not choose them.
            assert call["user_id"] == USER_ID
            assert call["channel_id"] == CHANNEL_ID
            assert message.preview is not None
            assert message.preview.edits[-1].startswith("-# 🔧 1 tool call · ")
            assert message.preview.edits[-1].endswith("s\n\nnothing")


async def test_music_failure_code_reaches_model_and_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="rosetta.chat.weftline")

    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "FAILURE_MARKER" not in last_user_text(body):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("search failed")
        return tool_call_reply(
            "rosetta__music_search",
            {"keyword": "haruhikage"},
        )

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            await wait_for_tools(session)
            env.music.failure = Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="backend down",
            )
            message = session.new_message("FAILURE_MARKER haruhikage")
            await session.handle(message)

            results = "\n".join(tool_result_texts(env.llm.requests[-1]))
            assert re.search(r'"ok"\s*:\s*false', results)
            assert "backend_unavailable" in results
            assert message.preview is not None
            assert message.preview.edits[-1].startswith(
                "-# 🔧 1 tool call (1 failed) · "
            )
            assert message.preview.edits[-1].endswith("s\n\nsearch failed")
            assert message.preview.edits[0].startswith("-# 🔎 Searching for music")
            assert "music_search ended: ok, backend_unavailable (" in caplog.text
            assert session.fatal.exceptions == []


async def test_busy_same_user_and_parallel_different_users(tmp_path: Path) -> None:
    gate = asyncio.Event()
    holder: dict[str, FakeLLM] = {}

    async def handler(_body: dict[str, Any], index: int) -> AsyncIterator[Chunk]:
        if index == 0:
            return holder["llm"].held_reply("", "first answer", gate)
        return text_reply(f"answer {index}")

    async with environment(tmp_path, handler) as env:
        holder["llm"] = env.llm
        async with bot_session(env) as session:
            first = session.new_message("first")
            task = asyncio.create_task(session.handle(first))
            await env.llm.wait_for_requests(1, 10)
            assert first.preview is None

            second = session.new_message("second")
            await session.handle(second)
            assert second.preview is not None
            assert BUSY_REPLY in second.preview.edits

            gate.set()
            await asyncio.wait_for(task, 10)
            assert first.preview is not None
            assert first.preview.edits[-1] == "first answer"

            alice = session.new_message("hello alice", user_id=USER_ID + 1)
            bob = session.new_message("hello bob", user_id=USER_ID + 2)
            await asyncio.gather(session.handle(alice), session.handle(bob))
            assert alice.preview is not None
            assert bob.preview is not None
            assert alice.preview.edits[-1].startswith("answer")
            assert bob.preview.edits[-1].startswith("answer")

            assert await PendingStore(session.pending_path).all() == []
            assert session.fatal.exceptions == []


async def test_bot_restart_recovers_into_the_same_answer(tmp_path: Path) -> None:
    gate = asyncio.Event()
    holder: dict[str, FakeLLM] = {}
    final = "final after bot restart"

    async def handler(_body: dict[str, Any], index: int) -> AsyncIterator[Chunk]:
        if index == 0:
            return holder["llm"].held_reply("final after bot ", "restart", gate)
        return text_reply(final)

    async with environment(tmp_path, handler) as env:
        holder["llm"] = env.llm
        first = BotSession(env)
        await first.start()
        try:
            message = first.new_message("restart me")
            task = asyncio.create_task(first.handle(message))
            await env.llm.wait_for_requests(1, 10)
            await message.wait_for_preview()
            assert message.preview is not None
            await message.preview.wait_for(
                lambda preview: any(
                    "final after bot " in text for text in preview.edits
                ),
                10,
            )
            assert len(await PendingStore(first.pending_path).all()) == 1

            await first.close()
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, 2)

            second = BotSession(
                env,
                bot=first.bot,
                channel=first.channel,
                pending_path=first.pending_path,
            )
            await second.start()
            try:
                gate.set()
                await message.preview.wait_for(
                    lambda preview: any(text == final for text in preview.edits),
                    20,
                )
                assert message.preview.edits.count(final) == 1
                await wait_for_pending_empty(second.pending_path)
                assert second.fatal.exceptions == []
            finally:
                await second.close()

            assert first.fatal.exceptions == []
        finally:
            await first.close()


async def test_core_restart_still_ends_the_answer(tmp_path: Path) -> None:
    gate = asyncio.Event()
    holder: dict[str, FakeLLM] = {}
    final = "final after core restart"

    async def handler(_body: dict[str, Any], index: int) -> AsyncIterator[Chunk]:
        if index == 0:
            return holder["llm"].held_reply("final after core ", "restart", gate)
        return text_reply(final)

    async with environment(tmp_path, handler) as env:
        holder["llm"] = env.llm
        async with bot_session(env) as session:
            message = session.new_message("core restart")
            task = asyncio.create_task(session.handle(message))
            await env.llm.wait_for_requests(1, 10)
            await message.wait_for_preview()
            assert message.preview is not None
            await message.preview.wait_for(
                lambda preview: any(
                    "final after core " in text for text in preview.edits
                ),
                10,
            )

            await env.core.restart()
            gate.set()
            try:
                await message.preview.wait_for(
                    lambda preview: any(
                        text in {final, FAILED_REPLY} for text in preview.edits
                    ),
                    20,
                )
            except TimeoutError:
                pytest.fail(f"run did not end after core restart:\n{env.core.logs()}")

            assert message.preview.edits[-1] in {final, FAILED_REPLY}
            await asyncio.wait_for(task, 10)
            assert await PendingStore(session.pending_path).all() == []
            assert session.fatal.exceptions == []


async def test_wrong_plugin_token_calls_on_fatal(tmp_path: Path) -> None:
    async def handler(_body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        return text_reply("unused")

    async def noop_recovered(_record: Any, _handle: Any) -> None:
        return None

    async with environment(tmp_path, handler) as env:
        fatal = FatalRecorder()
        runs = WeftlineRuns(
            env.core.ws_url,
            WRONG_TOKEN,
            "rosetta-bot",
            PendingStore(env.tmp_path / "wrong-token-pending.json"),
            noop_recovered,
            fatal,
        )
        await runs.start()
        try:
            await asyncio.wait_for(fatal.event.wait(), 10)
        finally:
            await runs.aclose()

        assert fatal.exceptions
        assert isinstance(fatal.exceptions[0], FatalError)


async def test_mcp_starting_after_core_becomes_available(tmp_path: Path) -> None:
    async def handler(_body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        return text_reply("no tools yet")

    async with environment(tmp_path, handler, start_mcp=False) as env:
        async with bot_session(env) as session:
            first = session.new_message("before mcp")
            await session.handle(first)
            first_tools = env.llm.requests[-1].get("tools") or []
            names = {tool["function"]["name"] for tool in first_tools}
            assert names == {"skills__view"}

            await env.start_mcp()
            tools = await wait_for_tools(session)
            assert len(tools) == 18
            assert env.mcp_failures == []
            assert session.fatal.exceptions == []


async def test_reset_makes_the_model_forget_only_that_member(tmp_path: Path) -> None:
    gate = asyncio.Event()
    holder: dict[str, FakeLLM] = {}

    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if last_user_text(body) == "HOLD":
            return holder["llm"].held_reply("", "done", gate)
        return text_reply("ok")

    async with environment(tmp_path, handler) as env:
        holder["llm"] = env.llm
        async with bot_session(env) as session:

            async def say(text: str, user_id: int = USER_ID) -> str:
                message = session.new_message(text, user_id=user_id)
                await session.handle(message)
                assert message.preview is not None
                return message.preview.edits[-1]

            # Nothing was said yet: there is simply nothing to forget.
            assert await say("reset") == RESET_REPLY

            await say("SECRET_ONE")
            await say("SECRET_TWO", USER_ID + 1)
            await say("before reset")
            assert "SECRET_ONE" in str(env.llm.requests[-1]["messages"])

            assert await say("reset") == RESET_REPLY
            await say("after reset")
            sent = str(env.llm.requests[-1]["messages"])
            assert "SECRET_ONE" not in sent
            assert "before reset" not in sent

            await say("other member", USER_ID + 1)
            assert "SECRET_TWO" in str(env.llm.requests[-1]["messages"])

            held = asyncio.create_task(say("HOLD"))
            await env.llm.wait_for_requests(len(env.llm.requests) + 1, 10)
            assert await say("reset") == BUSY_REPLY
            gate.set()
            await held
            assert session.fatal.exceptions == []


async def test_model_sees_the_picture_that_image_view_returns(tmp_path: Path) -> None:
    async def handler(body: dict[str, Any], _index: int) -> AsyncIterator[Chunk]:
        if "IMAGE_MARKER" not in str(body["messages"]):
            return text_reply("probe")
        if has_tool_result(body):
            return text_reply("seen")
        return tool_call_reply("rosetta__image_view", {"attachment_id": "att_1_1"})

    async with environment(tmp_path, handler) as env:
        async with bot_session(env) as session:
            await wait_for_tools(session)
            await session.handle(session.new_message("IMAGE_MARKER"))

            parts = [
                part
                for message in env.llm.requests[-1]["messages"]
                if isinstance(message.get("content"), list)
                for part in message["content"]
            ]
            urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
            assert len(urls) == 1
            assert urls[0].startswith("data:image/png;base64,")
