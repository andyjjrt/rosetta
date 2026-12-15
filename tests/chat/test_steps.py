"""Tests for the lines that show members what the model does."""

from __future__ import annotations

from typing import Any

import pytest

from rosetta.chat.steps import Steps


def _line(tool: str, arguments: dict[str, Any]) -> str:
    steps = Steps()
    steps.start("c1", tool, arguments)
    return str(steps)


@pytest.mark.parametrize("name", ["command", "code"])
def test_both_workspace_versions_show_what_runs(name: str) -> None:
    assert _line("workspace.run", {name: "import os\n\nprint(1)"}) == (
        "-# 💻 Running code: `import os print(1)`…"
    )


def test_only_chosen_arguments_are_shown() -> None:
    line = _line(
        "rosetta.music_play",
        {"url": "haruhikage", "user_id": "123", "voice_channel_id": "456"},
    )
    assert line == "-# 🎵 Adding to the queue: `haruhikage`…"
    assert _line("rosetta.music_skip", {"user_id": "123"}) == "-# ⏭️ Skipping the track…"
    assert _line("new.tool", {"secret": "x"}) == "-# 🔧 Using a tool…"


def test_an_argument_cannot_leave_its_code_span() -> None:
    line = _line("browser.type", {"text": "a` @everyone\n# big\u202e ```"})
    assert line == "-# ⌨️ Typing on the page: `a' @everyone # big '''`…"


def test_long_blank_and_odd_arguments() -> None:
    assert _line("browser.open", {"url": "x" * 500}).count("x") == 79
    for value in ("", " \n", None, 5):
        assert _line("browser.open", {"url": value}) == "-# 🌐 Opening a web page…"


def test_summary_counts_calls_and_time() -> None:
    steps = Steps()
    steps.start("c0", "skills.view", {})
    assert steps.summary(3) == ""
    steps.start("c1", "rosetta.music_queue", {})
    steps.finish("c1", True)
    assert steps.summary(2.34) == "-# 🔧 1 tool call · 2.3s"
    steps.start("c2", "rosetta.music_skip", {})
    steps.finish("c2", False, "not_playing")
    assert steps.summary(9.96) == "-# 🔧 2 tool calls (1 failed) · 10s"
    assert steps.summary(59.7) == "-# 🔧 2 tool calls (1 failed) · 1m 0s"
    assert steps.summary(125) == "-# 🔧 2 tool calls (1 failed) · 2m 5s"
