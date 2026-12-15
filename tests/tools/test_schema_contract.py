"""Verify weftline/weftline.yaml tool names and binds match the live FastMCP schema."""

from __future__ import annotations

import importlib.util
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from rosetta.chat.steps import TOOL_DETAILS, TOOL_LABELS
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WEFTLINE_YAML = REPO_ROOT / "weftline" / "weftline.yaml"

# Binding contract table from contracts.md
EXPECTED_CONTRACTS_BINDS: dict[str, set[str]] = {
    "music_search": set(),
    "music_play": {"user_id", "voice_channel_id"},
    "music_skip": {"user_id", "voice_channel_id"},
    "music_stop": {"user_id", "voice_channel_id"},
    "music_shuffle": {"user_id", "voice_channel_id"},
    "music_set_loop": {"user_id", "voice_channel_id"},
    "music_remove": {"user_id", "voice_channel_id"},
    "music_move": {"user_id", "voice_channel_id"},
    "music_queue": {"guild_id"},
    "discord_read_messages": {"user_id", "guild_id", "channel_id", "message_id"},
    "discord_search_messages": {"user_id", "guild_id", "channel_id", "message_id"},
    "discord_server_info": {"guild_id"},
    "mygo_search": set(),
    "mygo_send": {"guild_id", "channel_id", "message_id"},
    "image_view": {"guild_id", "channel_id"},
    "workspace_upload": {"guild_id", "channel_id"},
    "workspace_send": {"guild_id", "channel_id", "message_id"},
}


def validate_weftline_config_against_tools(
    config: dict[str, Any],
    live_tools: dict[str, dict[str, Any]],
) -> None:
    agent_tools: dict[str, Any] = config["agents"]["rosetta-bot"]["tools"]
    configured_rosetta: dict[str, dict[str, Any]] = {}
    for full_name, entry in agent_tools.items():
        if full_name.startswith("rosetta."):
            configured_rosetta[full_name.removeprefix("rosetta.")] = entry or {}

    configured_names = set(configured_rosetta)
    live_names = set(live_tools)

    missing_on_server = configured_names - live_names
    assert not missing_on_server, (
        f"Configured in weftline.yaml but missing on server: {missing_on_server}"
    )

    missing_in_config = live_names - configured_names
    assert not missing_in_config, (
        f"Exposed by server but missing in weftline.yaml: {missing_in_config}"
    )

    assert live_names == set(EXPECTED_CONTRACTS_BINDS)

    for tool_name, entry in configured_rosetta.items():
        schema = live_tools[tool_name]
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        binds = set((entry.get("bind") or {}).keys())

        # Every bound name in weftline.yaml must exist in the tool's schema (else Weftline drops the tool).
        unknown_binds = binds - set(properties)
        assert not unknown_binds, (
            f"Tool {tool_name} has bind keys absent from schema: {unknown_binds}"
        )

        # Every bound name from contracts.md must be bound in weftline.yaml and required in schema.
        expected_binds = EXPECTED_CONTRACTS_BINDS[tool_name]
        assert binds == expected_binds, (
            f"Tool {tool_name} binds {binds} != expected contract binds {expected_binds}"
        )
        for bound_name in expected_binds:
            assert bound_name in required, (
                f"Bound arg {bound_name} on {tool_name} must be required"
            )
            desc = str(properties[bound_name].get("description", "")).lower()
            assert "bot" in desc, (
                f"Bound arg {bound_name} on {tool_name} should note bot fills it in"
            )


@pytest.mark.anyio
async def test_weftline_yaml_matches_live_mcp_schema() -> None:
    config = yaml.safe_load(WEFTLINE_YAML.read_text(encoding="utf-8"))
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    tools = await server.list_tools()
    live_tools = {tool.name: tool.inputSchema for tool in tools}

    validate_weftline_config_against_tools(config, live_tools)


@pytest.mark.anyio
async def test_schema_guard_fails_when_bind_is_renamed() -> None:
    config = yaml.safe_load(WEFTLINE_YAML.read_text(encoding="utf-8"))
    mutated = deepcopy(config)
    play_binds = mutated["agents"]["rosetta-bot"]["tools"]["rosetta.music_play"]["bind"]
    play_binds["wrong_user_id"] = play_binds.pop("user_id")

    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    tools = await server.list_tools()
    live_tools = {tool.name: tool.inputSchema for tool in tools}

    with pytest.raises(AssertionError, match="wrong_user_id"):
        validate_weftline_config_against_tools(mutated, live_tools)


def test_workspace_session_is_bound_by_core() -> None:
    config = yaml.safe_load(WEFTLINE_YAML.read_text(encoding="utf-8"))
    tools = config["agents"]["rosetta-bot"]["tools"]
    workspace = {name for name in tools if name.startswith("workspace.")}

    assert workspace == {
        "workspace.run",
        "workspace.view",
        "workspace.import",
        "workspace.export",
    }
    # It decides whose files the model sees, so the model must not choose it.
    for name in workspace:
        assert tools[name]["bind"] == {"session_id": "core.session_id"}


@pytest.mark.anyio
async def test_browser_tools_match_the_shipped_server() -> None:
    spec = importlib.util.spec_from_file_location(
        "browser_server", WEFTLINE_YAML.parent / "plugins" / "browser.py"
    )
    assert spec is not None and spec.loader is not None
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    live = {f"browser.{t.name}": t.inputSchema for t in await server.mcp.list_tools()}

    config = yaml.safe_load(WEFTLINE_YAML.read_text(encoding="utf-8"))
    tools = config["agents"]["rosetta-bot"]["tools"]
    assert live.keys() == {name for name in tools if name.startswith("browser.")}
    # It decides whose cookies and tabs are used.
    for name, schema in live.items():
        assert tools[name]["bind"] == {"session_id": "core.session_id"}
        assert "session_id" in schema["required"]


def test_members_see_a_label_for_every_tool() -> None:
    config = yaml.safe_load(WEFTLINE_YAML.read_text(encoding="utf-8"))
    tools = config["agents"]["rosetta-bot"]["tools"]
    assert TOOL_LABELS.keys() == tools.keys()
    # What the bot or core fills in is not for members.
    assert TOOL_DETAILS.keys() <= tools.keys()
    for name, arguments in TOOL_DETAILS.items():
        assert tools[name].get("bind", {}).keys().isdisjoint(arguments)


@pytest.mark.anyio
async def test_shown_arguments_exist_in_the_bots_tools() -> None:
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    for tool in await server.list_tools():
        shown = TOOL_DETAILS.get(f"rosetta.{tool.name}", ())
        assert set(shown) <= tool.inputSchema["properties"].keys()
