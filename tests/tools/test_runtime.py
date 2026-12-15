"""Tests for McpRuntime startup, port conflict, idempotent shutdown, and on_failure."""

from __future__ import annotations

import asyncio
import signal
import socket

import pytest

from rosetta.tools.runtime import McpRuntime, McpRuntimeError
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
    make_mcp_settings,
)


@pytest.mark.anyio
async def test_runtime_port_already_taken_raises_and_leaks_no_task() -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    taken_port = blocker.getsockname()[1]

    failures: list[Exception] = []
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    runtime = McpRuntime(server, make_mcp_settings(port=taken_port), failures.append)

    try:
        tasks_before = set(asyncio.all_tasks())
        with pytest.raises(McpRuntimeError):
            await runtime.start()

        assert runtime._task is None
        assert set(asyncio.all_tasks()) == tasks_before
        assert failures == []

        # aclose after failed start is safe and does not trigger on_failure
        await runtime.aclose()
        assert failures == []
    finally:
        blocker.close()


@pytest.mark.anyio
async def test_runtime_aclose_is_idempotent_and_never_calls_on_failure() -> None:
    failures: list[Exception] = []
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    runtime = McpRuntime(server, make_mcp_settings(port=0), failures.append)

    await runtime.start()
    assert runtime.port > 0

    await runtime.aclose()
    await runtime.aclose()
    assert failures == []


@pytest.mark.anyio
async def test_runtime_calls_on_failure_once_when_server_dies_unexpectedly() -> None:
    failures: list[Exception] = []
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    runtime = McpRuntime(server, make_mcp_settings(port=0), failures.append)

    await runtime.start()
    try:
        assert runtime._uvicorn is not None
        # Simulate the server stopping on its own without aclose().
        runtime._uvicorn.should_exit = True
        for _ in range(50):
            if failures:
                break
            await asyncio.sleep(0.01)

        assert len(failures) == 1
        assert isinstance(failures[0], Exception)
    finally:
        await runtime.aclose()

    assert len(failures) == 1


@pytest.mark.anyio
async def test_runtime_leaves_signal_handlers_to_the_bot() -> None:
    watched = (signal.SIGINT, signal.SIGTERM)
    before = [signal.getsignal(number) for number in watched]
    server = build_server(
        FakeMusicService(),
        FakeMygoService(),
        FakeWorkspaceFiles(),
        FakeImageViewer(),
        FakeGuildReader(),
    )  # type: ignore[arg-type]
    runtime = McpRuntime(server, make_mcp_settings(port=0), lambda _exc: None)

    await runtime.start()
    try:
        assert [signal.getsignal(number) for number in watched] == before
    finally:
        await runtime.aclose()
