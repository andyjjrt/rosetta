"""Unit tests for rosetta.music.nodes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from rosetta.config import GolalinkSettings
from rosetta.music.nodes import NodeManager, parse_node_endpoints


@dataclass
class _StubNode:
    _identifier: str
    host: str
    port: int
    secure: bool
    fallback: bool
    _available: bool = True
    _session_id: str | None = "sess-ok"
    health_score: float = 100.0
    disconnected: bool = False
    _players: dict[int, Any] = field(default_factory=dict)

    async def disconnect(self) -> None:
        self.disconnected = True
        self._available = False


class _StubBot:
    def __init__(self) -> None:
        self.ready = asyncio.Event()

    async def wait_until_ready(self) -> None:
        await self.ready.wait()


def test_parse_node_endpoints_http_and_https() -> None:
    endpoints = parse_node_endpoints(
        ["http://127.0.0.1:2333", "https://golalink.example.com:443"]
    )
    assert len(endpoints) == 2
    assert endpoints[0].host == "127.0.0.1"
    assert endpoints[0].port == 2333
    assert endpoints[0].secure is False
    assert endpoints[1].host == "golalink.example.com"
    assert endpoints[1].port == 443
    assert endpoints[1].secure is True


@pytest.mark.anyio
async def test_node_manager_connects_all_with_fallback_and_retries_bad_node() -> None:
    bot = _StubBot()
    settings = GolalinkSettings(
        _env_file=None,  # type: ignore[call-arg]
        URLS=["http://127.0.0.1:2333", "https://node2.local:2334"],
        PASSWORD="secret",
    )

    attempts: dict[str, int] = {}
    created: dict[str, _StubNode] = {}
    sessions: list[Any] = []

    class _FakePool:
        _nodes: dict[str, _StubNode] = {}

        @classmethod
        async def create_node(
            cls,
            *,
            bot: Any,
            host: str,
            port: int,
            password: str,
            identifier: str,
            secure: bool,
            fallback: bool,
            session: Any,
            logger: Any = None,
        ) -> _StubNode:
            sessions.append(session)
            attempts[identifier] = attempts.get(identifier, 0) + 1
            if identifier == "golalink-1" and attempts[identifier] < 2:
                raise ConnectionRefusedError("node 1 not up yet")
            node = _StubNode(
                _identifier=identifier,
                host=host,
                port=port,
                secure=secure,
                fallback=fallback,
            )
            cls._nodes[identifier] = node
            created[identifier] = node
            return node

    manager = NodeManager(
        bot,
        settings,
        pool_cls=_FakePool,
        retry_base=0.01,
        retry_max=0.05,
    )
    manager.start()
    # Nothing connected before bot is ready.
    await asyncio.sleep(0.01)
    assert created == {}

    bot.ready.set()
    for _ in range(50):
        if len(created) == 2:
            break
        await asyncio.sleep(0.01)

    assert set(created) == {"golalink-1", "golalink-2"}
    assert created["golalink-1"].secure is False
    assert created["golalink-1"].fallback is True
    assert created["golalink-2"].secure is True
    assert created["golalink-2"].fallback is True
    assert attempts["golalink-1"] == 2
    assert attempts["golalink-2"] == 1
    assert manager.get_available_node() is not None

    # The failed attempt must not leak its HTTP session.
    assert sorted(session.closed for session in sessions) == [False, False, True]
    for session in sessions:
        await session.close()

    # Idempotent aclose
    await manager.aclose()
    await manager.aclose()
    assert created["golalink-1"].disconnected is True
    assert created["golalink-2"].disconnected is True
