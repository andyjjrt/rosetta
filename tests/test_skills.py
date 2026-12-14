"""The skills in weftline/skills: valid, and in step with the bot's tools."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from rosetta.music.models import ErrorCode
from rosetta.mygo.service import MygoErrorCode
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
)

WEFTLINE = Path(__file__).resolve().parent.parent / "weftline"
SKILLS = WEFTLINE / "skills"


def test_the_server_accepts_every_skill() -> None:
    spec = importlib.util.spec_from_file_location(
        "skills_server", WEFTLINE / "plugins" / "skills.py"
    )
    assert spec is not None and spec.loader is not None
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    assert server.scan_skills(SKILLS).keys() == {"music", "mygo-gif"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("skill", "prefix", "codes"),
    [("music", "music_", ErrorCode), ("mygo-gif", "mygo_", MygoErrorCode)],
)
async def test_skill_covers_its_tools_and_codes(
    skill: str, prefix: str, codes: type[ErrorCode] | type[MygoErrorCode]
) -> None:
    text = (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")
    server = build_server(
        FakeMusicService(), FakeMygoService(), FakeWorkspaceFiles(), FakeImageViewer()
    )  # type: ignore[arg-type]
    tools = {tool.name for tool in await server.list_tools()}

    named = set(re.findall(r"`rosetta__(\w+)", text))
    assert named == {name for name in tools if name.startswith(prefix)}
    described = set(re.findall(r"^- `(\w+)`: ", text.split("## Error codes")[1], re.M))
    assert described == {code.value for code in codes}
