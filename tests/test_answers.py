"""Where a file ends up: on the bot's answer, or in a separate reply."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from rosetta.answers import Answers
from rosetta.chat.pending import PendingRun, PendingStore
from tests.mygo.helpers import FakeChannel

pytestmark = pytest.mark.anyio


def http_error(status: int) -> discord.HTTPException:
    response: Any = SimpleNamespace(status=status, reason="error")
    return discord.HTTPException(response, "error")


class AnswerChannel(FakeChannel):
    """A channel whose message 900 is the bot's answer to message 100."""

    def __init__(self) -> None:
        super().__init__()
        self.files: list[Any] = []
        self.edits: list[dict[str, Any]] = []
        self.fetch_error: Exception | None = None
        self.edit_error: Exception | None = None

    async def fetch_message(self, message_id: int) -> Any:
        assert message_id == 900
        if self.fetch_error is not None:
            raise self.fetch_error
        await asyncio.sleep(0)
        return SimpleNamespace(attachments=list(self.files), edit=self._edit)

    async def _edit(self, **kwargs: Any) -> None:
        await asyncio.sleep(0)
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append(kwargs)
        self.files = kwargs["attachments"]


async def make(tmp_path: Path, answer_id: int | None = 900) -> Answers:
    """The state while the bot is answering message 100."""
    store = PendingStore(tmp_path / "pending.json")
    await store.add(PendingRun(100, 10, answer_id, "run", 0.0))
    return Answers(store)


async def test_files_sent_together_all_stay_on_the_answer(tmp_path: Path) -> None:
    channel, answers = AnswerChannel(), await make(tmp_path)

    results = await asyncio.gather(
        *(answers.add_file(channel, 100, f"{n}.png", b"data") for n in range(3))
    )

    assert results == [True] * 3
    assert [file.filename for file in channel.files] == ["0.png", "1.png", "2.png"]
    assert channel.sent == []
    for edit in channel.edits:
        # The answer's text is streamed separately and must not be touched.
        assert edit.keys() == {"attachments", "allowed_mentions"}
        assert (
            edit["allowed_mentions"].to_dict()
            == discord.AllowedMentions.none().to_dict()
        )


@pytest.mark.parametrize("case", ["finished", "full", "gone", "refused"])
async def test_falls_back_to_a_reply(case: str, tmp_path: Path) -> None:
    channel = AnswerChannel()
    if case == "full":
        channel.files = [object()] * 10
    elif case == "gone":
        channel.fetch_error = http_error(404)
    elif case == "refused":
        channel.edit_error = http_error(400)
    message_id = 101 if case == "finished" else 100

    answers = await make(tmp_path)
    assert await answers.add_file(channel, message_id, "a.png", b"data")

    assert channel.edits == []
    assert channel.sent[0]["reference"].message_id == message_id
    assert channel.sent[0]["file"].fp.read() == b"data"


async def test_an_unclear_failure_does_not_post_twice(tmp_path: Path) -> None:
    answers = await make(tmp_path)
    for error in (http_error(500), OSError("connection lost")):
        channel = AnswerChannel()
        channel.edit_error = error
        assert not await answers.add_file(channel, 100, "a.png", b"data")
        assert channel.sent == []


class NewAnswerChannel(FakeChannel):
    """A channel without an answer yet; the first send creates message 999."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def send(self, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return await super().send(**kwargs)

    async def fetch_message(self, message_id: int) -> Any:
        assert message_id == 999

        async def edit(**kwargs: Any) -> None:
            self.sent.append(kwargs)

        return SimpleNamespace(attachments=[], edit=edit)

    def get_partial_message(self, message_id: int) -> Any:
        assert message_id == 999

        async def edit(*, content: str, allowed_mentions: Any) -> None:
            self.texts.append(content)

        return SimpleNamespace(edit=edit)


@pytest.mark.parametrize("file_first", [True, False])
async def test_text_and_file_at_the_same_time_make_one_answer(
    file_first: bool, tmp_path: Path
) -> None:
    channel, answers = NewAnswerChannel(), await make(tmp_path, None)
    answer = answers.open(channel, 100)
    assert not await answer.exists()

    text = answer.edit(content="hi", allowed_mentions=discord.AllowedMentions.none())
    file = answers.add_file(channel, 100, "a.png", b"data")
    await asyncio.gather(*((file, text) if file_first else (text, file)))

    assert await answer.exists()
    created = [message for message in channel.sent if "reference" in message]
    assert len(created) == 1
    assert created[0]["reference"].message_id == 100
    if file_first:
        assert created[0]["file"].filename == "a.png"
        assert channel.texts == ["hi"]
    else:
        assert created[0]["content"] == "hi"
        assert channel.sent[1]["attachments"][0].filename == "a.png"
