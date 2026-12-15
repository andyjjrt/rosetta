"""Tests for rosetta.chat.weftline using the real WeftlineClient against a fake WS server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import Request, Response, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from rosetta.chat.events import (
    Cancelled,
    Completed,
    Failed,
    RunEvent,
    TextPreview,
    ToolFinished,
    ToolStarted,
)
from rosetta.chat.pending import PendingRun, PendingStore
from rosetta.chat.weftline import (
    SUBSCRIPTION,
    AlreadyHandled,
    Busy,
    RunHandle,
    RunRequest,
    Unavailable,
    WeftlineRuns,
)

pytestmark = pytest.mark.anyio

TOKEN = "test-secret-token-123456"
AGENT = "rosetta-bot"


def _make_request(message_id: int = 1001, *, session: str = "1:2:3") -> RunRequest:
    return RunRequest(
        message_id=message_id,
        channel_id=2001,
        session=session,
        text="hello bot",
        context={
            "user_id": "3",
            "guild_id": "1",
            "channel_id": "2001",
            "message_id": str(message_id),
        },
        metadata={"channel_id": "2001", "message_id": str(message_id)},
    )


async def _collect(handle: RunHandle) -> list[RunEvent]:
    return [event async for event in handle]


class _RpcError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class FakeWeftlineServer:
    """In-process WebSocket server speaking the Weftline plugin protocol."""

    def __init__(self, expected_token: str = TOKEN) -> None:
        self.expected_token = expected_token
        self._server: Any = None
        self.url: str = ""

        self.connections: list[ServerConnection] = []
        self.subscribed_count = 0
        self._subscribed_event = asyncio.Event()

        self.next_cursor = 1
        self.acked_cursor = 0
        self.received_acks: list[int] = []
        self._ack_event = asyncio.Event()

        self.event_log: list[dict[str, Any]] = []
        self.runs: dict[str, dict[str, Any]] = {}
        self.request_ids: dict[str, str] = {}
        self.cancelled_runs: list[str] = []
        self._run_seq = 0

        self.on_run_start: (
            Callable[
                [ServerConnection, Any, dict[str, Any]],
                Awaitable[dict[str, Any] | None],
            ]
            | None
        ) = None
        self.on_ack: Callable[[dict[str, Any]], Awaitable[None]] | None = None

    async def __aenter__(self) -> FakeWeftlineServer:
        self._server = await serve(
            self._handle_conn,
            "127.0.0.1",
            0,
            process_request=self._process_request,
        )
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/plugin/v1"
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.drop_connections()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _process_request(
        self, connection: ServerConnection, request: Request
    ) -> Response | None:
        auth = request.headers.get("Authorization")
        if auth != f"Bearer {self.expected_token}":
            return connection.respond(HTTPStatus.UNAUTHORIZED, "unauthorized")
        return None

    async def _send(self, ws: ServerConnection, payload: dict[str, Any]) -> None:
        with contextlib.suppress(ConnectionClosed, OSError):
            await ws.send(json.dumps(payload, separators=(",", ":")))

    async def _send_result(
        self, ws: ServerConnection, req_id: Any, result: Any
    ) -> None:
        await self._send(ws, {"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _send_error(
        self, ws: ServerConnection, req_id: Any, code: str, message: str
    ) -> None:
        await self._send(
            ws,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": message, "data": {"code": code}},
            },
        )

    async def _handle_conn(self, ws: ServerConnection) -> None:
        self.connections.append(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                method = msg.get("method")
                req_id = msg.get("id")
                params = msg.get("params") or {}
                try:
                    if method == "initialize":
                        await self._send_result(
                            ws,
                            req_id,
                            {
                                "version": 1,
                                "plugin": "discord",
                                "agents": [AGENT],
                                "observe": [],
                                "permissions": ["trigger", "subscribe"],
                            },
                        )
                    elif method == "events.subscribe":
                        await self._send_result(
                            ws,
                            req_id,
                            {"name": params["name"], "cursor": self.acked_cursor},
                        )
                        for ev in list(self.event_log):
                            if ev["cursor"] > self.acked_cursor:
                                await self._send(
                                    ws,
                                    {"jsonrpc": "2.0", "method": "event", "params": ev},
                                )
                        self.subscribed_count += 1
                        self._subscribed_event.set()
                    elif method == "events.ack":
                        if self.on_ack is not None:
                            await self.on_ack(params)
                        cursor = int(params["cursor"])
                        self.received_acks.append(cursor)
                        if cursor > self.acked_cursor:
                            self.acked_cursor = cursor
                        self._ack_event.set()
                        await self._send_result(ws, req_id, {})
                    elif method == "run.start":
                        if self.on_run_start is not None:
                            custom = await self.on_run_start(ws, req_id, params)
                            if custom is None:
                                continue
                            await self._send_result(ws, req_id, custom)
                        else:
                            result = self.default_start_run(params)
                            await self._send_result(ws, req_id, result)
                    elif method == "run.get":
                        run_id = params["run_id"]
                        view = self.runs.get(run_id)
                        if view is None:
                            raise _RpcError("not_found", f"unknown run {run_id}")
                        await self._send_result(ws, req_id, view)
                    elif method == "run.cancel":
                        run_id = params["run_id"]
                        self.cancelled_runs.append(run_id)
                        if run_id in self.runs:
                            self.runs[run_id]["status"] = "cancelled"
                        await self._send_result(
                            ws, req_id, {"run_id": run_id, "status": "cancelled"}
                        )
                    else:
                        await self._send(
                            ws,
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": -32601,
                                    "message": "method not found",
                                },
                            },
                        )
                except _RpcError as exc:
                    await self._send_error(ws, req_id, exc.code, exc.message)
        except ConnectionClosed:
            pass
        finally:
            if ws in self.connections:
                self.connections.remove(ws)

    def default_start_run(self, params: dict[str, Any]) -> dict[str, Any]:
        req_id = params["request_id"]
        if req_id in self.request_ids:
            existing_id = self.request_ids[req_id]
            return {
                "run_id": existing_id,
                "status": self.runs[existing_id]["status"],
                "duplicate": True,
            }
        self._run_seq += 1
        run_id = f"run_{self._run_seq:02d}"
        self.request_ids[req_id] = run_id
        self.runs[run_id] = {
            "run_id": run_id,
            "status": "running",
            "agent": params["agent"],
            "session": f"discord/{params['session']}",
            "text": None,
            "error": None,
        }
        return {"run_id": run_id, "status": "running", "duplicate": False}

    def set_run_state(
        self,
        run_id: str,
        status: str,
        *,
        text: str | None = None,
        error: dict[str, str] | None = None,
    ) -> None:
        self.runs[run_id] = {
            "run_id": run_id,
            "status": status,
            "agent": AGENT,
            "session": "discord/1:2:3",
            "text": text,
            "error": error,
        }

    async def emit(
        self,
        event_type: str,
        run_id: str,
        data: dict[str, Any] | None = None,
        *,
        durable: bool = True,
        ws: ServerConnection | None = None,
    ) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "subscription": SUBSCRIPTION,
            "type": event_type,
            "time": "2026-12-13T00:00:00Z",
            "agent": AGENT,
            "session": "discord/1:2:3",
            "run_id": run_id,
            "data": data or {},
        }
        if durable:
            ev["cursor"] = self.next_cursor
            self.next_cursor += 1
            self.event_log.append(ev)
        targets = [ws] if ws is not None else list(self.connections)
        for conn in targets:
            await self._send(conn, {"jsonrpc": "2.0", "method": "event", "params": ev})
        return ev

    async def send_superseded(self, subscription: str = SUBSCRIPTION) -> None:
        for conn in list(self.connections):
            await self._send(
                conn,
                {
                    "jsonrpc": "2.0",
                    "method": "superseded",
                    "params": {"subscription": subscription},
                },
            )

    async def drop_connections(self) -> None:
        for conn in list(self.connections):
            with contextlib.suppress(Exception):
                await conn.close()
        self.connections.clear()

    def reset_database(self) -> None:
        self.event_log.clear()
        self.next_cursor = 1
        self.acked_cursor = 0
        self.runs.clear()
        self.request_ids.clear()

    async def wait_for_subscription(self, count: int = 1, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.subscribed_count < count:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for subscription count {count}")
            self._subscribed_event.clear()
            if self.subscribed_count >= count:
                return
            await asyncio.wait_for(self._subscribed_event.wait(), timeout=remaining)

    async def wait_for_ack(self, min_cursor: int, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.acked_cursor < min_cursor:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for ack >= {min_cursor}")
            self._ack_event.clear()
            if self.acked_cursor >= min_cursor:
                return
            await asyncio.wait_for(self._ack_event.wait(), timeout=remaining)


def _make_client(
    url: str,
    store: PendingStore,
    *,
    token: str = TOKEN,
    on_recovered: Callable[[PendingRun, RunHandle], Awaitable[None]] | None = None,
    on_fatal: Callable[[Exception], None] | None = None,
    connect_timeout: float = 0.5,
    request_timeout: float = 0.5,
    clock: Callable[[], float] | None = None,
) -> WeftlineRuns:
    async def _default_recovered(_rec: PendingRun, _handle: RunHandle) -> None:
        return None

    def _default_fatal(_exc: Exception) -> None:
        return None

    kwargs: dict[str, Any] = {
        "connect_timeout": connect_timeout,
        "request_timeout": request_timeout,
        "initial_backoff": 0.02,
        "max_backoff": 0.05,
    }
    if clock is not None:
        kwargs["clock"] = clock
    return WeftlineRuns(
        url,
        token,
        AGENT,
        store,
        on_recovered or _default_recovered,
        on_fatal or _default_fatal,
        **kwargs,
    )


async def test_events_before_start_reply_are_buffered_and_delivered(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:

        async def handle_start(
            ws: ServerConnection, req_id: Any, params: dict[str, Any]
        ) -> dict[str, Any] | None:
            result = server.default_start_run(params)
            run_id = result["run_id"]
            # Emit events BEFORE replying to run.start.
            await server.emit(
                "message.delta",
                run_id,
                {"message_id": "m1", "text": "Hi "},
                durable=False,
                ws=ws,
            )
            await server.emit(
                "message.completed",
                run_id,
                {"message_id": "m1", "text": "Hi there"},
                ws=ws,
            )
            await server.emit(
                "tool.started",
                run_id,
                {"call_id": "c1", "tool": "rosetta.music_search"},
                ws=ws,
            )
            await server.emit(
                "message.completed",
                run_id,
                {"message_id": "m2", "text": "Done!"},
                ws=ws,
            )
            await server.emit("run.completed", run_id, {"text": None}, ws=ws)
            await asyncio.sleep(0.02)
            return result

        server.on_run_start = handle_start

        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(101))
            events = await _collect(handle)
            await handle.finish()
        finally:
            await runs.aclose()

    assert events == [
        TextPreview(message_id="m1", text="Hi there"),
        ToolStarted(call_id="c1", tool="rosetta.music_search"),
        TextPreview(message_id="m2", text="Done!"),
        Completed(text="Done!"),
    ]
    assert await store.all() == []


async def test_slow_run_start_does_not_delay_another_run(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    release_slow = asyncio.Event()
    slow_started = asyncio.Event()

    async with FakeWeftlineServer() as server:

        async def handle_start(
            ws: ServerConnection, req_id: Any, params: dict[str, Any]
        ) -> dict[str, Any] | None:
            if params["request_id"] == "message-202":
                slow_started.set()
                await release_slow.wait()
            return server.default_start_run(params)

        server.on_run_start = handle_start

        runs = _make_client(server.url, store, request_timeout=2.0)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            fast_handle = await runs.run(_make_request(201, session="1:2:1"))
            assert fast_handle.run_id is not None

            slow_task = asyncio.create_task(
                runs.run(_make_request(202, session="1:2:2"))
            )
            await asyncio.wait_for(slow_started.wait(), timeout=1.0)

            # While slow run.start is blocked, fast run receives events immediately.
            await server.emit(
                "message.delta",
                fast_handle.run_id,
                {"message_id": "m1", "text": "fast"},
                durable=False,
            )
            await server.emit("run.completed", fast_handle.run_id, {"text": "fast"})
            fast_events = await asyncio.wait_for(_collect(fast_handle), timeout=0.5)
            await fast_handle.finish()

            release_slow.set()
            slow_handle = await asyncio.wait_for(slow_task, timeout=1.0)
            assert slow_handle.run_id is not None
            await server.emit("run.completed", slow_handle.run_id, {"text": "slow"})
            slow_events = await _collect(slow_handle)
            await slow_handle.finish()
        finally:
            await runs.aclose()

    assert fast_events == [
        TextPreview(message_id="m1", text="fast"),
        Completed(text="fast"),
    ]
    assert slow_events == [Completed(text="slow")]


async def test_busy_refusal_raises_busy_and_removes_pending(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:

        async def handle_start(
            _ws: ServerConnection, _req_id: Any, _params: dict[str, Any]
        ) -> dict[str, Any] | None:
            raise _RpcError("busy", "session is busy")

        server.on_run_start = handle_start
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            with pytest.raises(Busy):
                await runs.run(_make_request(301))
        finally:
            await runs.aclose()

    assert await store.all() == []


async def test_redelivered_message_raises_already_handled_and_preserves_pending(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            first = await runs.run(_make_request(401))
            assert first.run_id == "run_01"

            # Discord redelivers message 401 while first delivery is still active.
            with pytest.raises(AlreadyHandled):
                await runs.run(_make_request(401))

            # First delivery's pending record is untouched with its run_id intact.
            records = await store.all()
            assert len(records) == 1
            assert records[0].message_id == 401
            assert records[0].run_id == "run_01"

            await server.emit("run.completed", first.run_id, {"text": "ok"})
            assert await _collect(first) == [Completed(text="ok")]
            await first.finish()

            # Redelivery after first delivery finished also raises AlreadyHandled and leaves store empty.
            with pytest.raises(AlreadyHandled):
                await runs.run(_make_request(401))
        finally:
            await runs.aclose()

    assert await store.all() == []


async def test_retry_after_lost_reply_uses_duplicate_and_catches_up_via_run_get(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    attempts = 0

    async with FakeWeftlineServer() as server:

        async def handle_start(
            ws: ServerConnection, _req_id: Any, params: dict[str, Any]
        ) -> dict[str, Any] | None:
            nonlocal attempts
            attempts += 1
            result = server.default_start_run(params)
            if attempts == 1:
                # Core accepted and finished the run, then connection dropped before reply reached bot.
                server.set_run_state(result["run_id"], "completed", text="caught up!")
                await ws.close()
                return None
            return result

        server.on_run_start = handle_start
        runs = _make_client(server.url, store, connect_timeout=1.0, request_timeout=1.0)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(501))
            assert attempts == 2
            assert handle.run_id == "run_01"
            events = await _collect(handle)
            await handle.finish()
        finally:
            await runs.aclose()

    assert events == [Completed(text="caught up!")]
    assert await store.all() == []


async def test_reconnect_mid_run_deduplicates_replayed_events(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    drop_acks = True

    async with FakeWeftlineServer() as server:

        async def handle_ack(_params: dict[str, Any]) -> None:
            if drop_acks:
                raise _RpcError("internal", "ack temporarily failed")

        server.on_ack = handle_ack
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(601))
            assert handle.run_id is not None

            await server.emit(
                "message.completed", handle.run_id, {"message_id": "m0", "text": "wait"}
            )
            it = aiter(handle)
            first_ev = await asyncio.wait_for(anext(it), timeout=1.0)
            assert first_ev == TextPreview(message_id="m0", text="wait")

            # Disconnect while acks were failing so core replays cursor 1 on reconnect.
            drop_acks = False
            await server.drop_connections()
            await server.wait_for_subscription(2)

            await server.emit(
                "message.completed",
                handle.run_id,
                {"message_id": "m1", "text": "after reconnect"},
            )
            await server.emit(
                "run.completed", handle.run_id, {"text": "after reconnect"}
            )

            rest = [ev async for ev in it]
            await handle.finish()
        finally:
            await runs.aclose()

    assert rest == [
        TextPreview(message_id="m1", text="after reconnect"),
        Completed(text="after reconnect"),
    ]


async def test_run_finishing_while_disconnected_resolves_via_run_get(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(701))
            assert handle.run_id is not None

            await server.drop_connections()
            # Run finishes while disconnected (no event replayed, only run.get knows).
            server.set_run_state(handle.run_id, "completed", text="finished offline")

            await server.wait_for_subscription(2)
            events = await asyncio.wait_for(_collect(handle), timeout=1.0)
            await handle.finish()
        finally:
            await runs.aclose()

    assert events == [Completed(text="finished offline")]
    assert await store.all() == []


async def test_bot_restart_recovers_finished_running_unknown_idless_and_drops_stale(
    tmp_path: Path,
) -> None:
    now = 1_700_000_000.0
    path = tmp_path / "pending.json"
    seed = PendingStore(path)
    await seed.add(PendingRun(1, 10, 100, "run_finished", now - 60))
    await seed.add(PendingRun(2, 10, 101, "run_running", now - 60))
    await seed.add(PendingRun(3, 10, 102, "run_unknown", now - 60))
    await seed.add(PendingRun(4, 10, 103, None, now - 60))
    await seed.add(PendingRun(5, 10, 104, "run_stale", now - 25 * 3600))
    await seed.add(PendingRun(6, 10, 105, "run_failing_cb", now - 60))

    recovered: dict[int, list[RunEvent]] = {}
    recovered_counts: dict[int, int] = {}
    all_done = asyncio.Event()

    async def on_recovered(record: PendingRun, handle: RunHandle) -> None:
        recovered_counts[record.message_id] = (
            recovered_counts.get(record.message_id, 0) + 1
        )
        if record.message_id == 6:
            await handle.finish()
            raise RuntimeError("boom in one callback must not hurt others")
        recovered[record.message_id] = await _collect(handle)
        await handle.finish()
        if {1, 2, 3, 4} <= set(recovered):
            all_done.set()

    async with FakeWeftlineServer() as server:
        server.set_run_state("run_finished", "completed", text="done before restart")
        server.set_run_state("run_running", "running")
        server.set_run_state("run_failing_cb", "completed", text="ignored")
        # run_unknown is absent -> run.get returns not_found.

        fresh_store = PendingStore(path)
        runs = _make_client(
            server.url,
            fresh_store,
            on_recovered=on_recovered,
            clock=lambda: now,
        )
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            # Wait briefly for recovery to attach run_running, then emit its completion.
            for _ in range(50):
                if 2 in recovered_counts:
                    break
                await asyncio.sleep(0.01)
            await server.emit(
                "run.completed", "run_running", {"text": "finished after restart"}
            )
            await asyncio.wait_for(all_done.wait(), timeout=2.0)

            # Reconnect again: no record should be recovered a second time.
            await server.drop_connections()
            await server.wait_for_subscription(2)
            await asyncio.sleep(0.05)
        finally:
            await runs.aclose()

    assert recovered[1] == [Completed(text="done before restart")]
    assert recovered[2] == [Completed(text="finished after restart")]
    assert recovered[3] == [Failed()]
    assert recovered[4] == [Failed()]
    assert 5 not in recovered_counts
    assert all(count == 1 for count in recovered_counts.values())
    assert await PendingStore(path).all() == []


async def test_core_database_recreated_with_cursors_starting_from_1(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)

            # First run advances cursors well past 1.
            h1 = await runs.run(_make_request(801))
            assert h1.run_id is not None
            for i in range(5):
                await server.emit("tool.started", h1.run_id, {"tool": f"t{i}"})
            await server.emit("run.completed", h1.run_id, {"text": "first"})
            assert (await _collect(h1))[-1] == Completed(text="first")
            await h1.finish()
            await server.wait_for_ack(6)

            # Core DB is wiped and restarted: cursors start from 1 again!
            await server.drop_connections()
            server.reset_database()
            await server.wait_for_subscription(2)

            h2 = await runs.run(_make_request(802))
            assert h2.run_id is not None
            ev = await server.emit("run.completed", h2.run_id, {"text": "after reset"})
            assert ev["cursor"] == 1
            events2 = await asyncio.wait_for(_collect(h2), timeout=1.0)
            await h2.finish()
            await server.wait_for_ack(1)
        finally:
            await runs.aclose()

    assert events2 == [Completed(text="after reset")]


async def test_huge_delta_flood_with_slow_reader_coalesces(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(901))
            assert handle.run_id is not None

            # Flood 2000 deltas before the reader reads anything.
            for _ in range(2000):
                await server.emit(
                    "message.delta",
                    handle.run_id,
                    {"message_id": "m1", "text": "a"},
                    durable=False,
                )
            await server.emit("run.completed", handle.run_id, {"text": "a" * 2000})

            # Wait for all events to be routed while reader hasn't started yet.
            for _ in range(100):
                if handle._state.is_terminal:
                    break
                await asyncio.sleep(0.01)

            events = await _collect(handle)
            await handle.finish()
        finally:
            await runs.aclose()

    previews = [e for e in events if isinstance(e, TextPreview)]
    assert len(previews) == 1
    assert previews[0] == TextPreview(message_id="m1", text="a" * 2000)
    assert events[-1] == Completed(text="a" * 2000)


async def test_fatal_token_error_calls_on_fatal_once(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    fatal_calls: list[Exception] = []
    fatal_event = asyncio.Event()

    def on_fatal(exc: Exception) -> None:
        fatal_calls.append(exc)
        fatal_event.set()

    async with FakeWeftlineServer(expected_token="right-token") as server:
        runs = _make_client(server.url, store, token="wrong-token", on_fatal=on_fatal)
        await runs.start()
        try:
            await asyncio.wait_for(fatal_event.wait(), timeout=2.0)
            with pytest.raises(Unavailable):
                await runs.run(_make_request(1001))
        finally:
            await runs.aclose()

    assert len(fatal_calls) == 1


async def test_superseded_connection_calls_on_fatal_and_fails_live_streams(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    fatal_calls: list[Exception] = []
    fatal_event = asyncio.Event()

    def on_fatal(exc: Exception) -> None:
        fatal_calls.append(exc)
        fatal_event.set()

    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store, on_fatal=on_fatal)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            handle = await runs.run(_make_request(1101))
            await server.send_superseded()
            await asyncio.wait_for(fatal_event.wait(), timeout=2.0)
            events = await asyncio.wait_for(_collect(handle), timeout=1.0)
        finally:
            await runs.aclose()

    assert len(fatal_calls) == 1
    assert events == [Failed()]


async def test_aclose_neither_cancels_runs_nor_deletes_pending_records(
    tmp_path: Path,
) -> None:
    path = tmp_path / "pending.json"
    store = PendingStore(path)
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        await server.wait_for_subscription(1)
        handle = await runs.run(_make_request(1201))
        assert handle.run_id == "run_01"

        await runs.aclose()
        assert server.cancelled_runs == []

    reloaded = await PendingStore(path).all()
    assert len(reloaded) == 1
    assert reloaded[0].message_id == 1201
    assert reloaded[0].run_id == "run_01"


async def test_run_failed_logs_and_yields_failed_and_abandoned_stream_does_not_leak(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)

            h_fail = await runs.run(_make_request(1301, session="1:2:1"))
            assert h_fail.run_id is not None
            with caplog.at_level(logging.ERROR, logger="rosetta.chat.weftline"):
                await server.emit(
                    "run.failed",
                    h_fail.run_id,
                    {"code": "llm_error", "message": "upstream 502"},
                )
                events = await _collect(h_fail)
            await h_fail.finish()
            assert events == [Failed()]
            assert any(
                "llm_error" in rec.message and h_fail.run_id in rec.message
                for rec in caplog.records
            )

            # Abandoned stream: break early and finish -> no leaked live state.
            h_abandon = await runs.run(_make_request(1302, session="1:2:2"))
            assert h_abandon.run_id is not None
            await server.emit(
                "message.delta",
                h_abandon.run_id,
                {"message_id": "m1", "text": "partial"},
                durable=False,
            )
            async for ev in h_abandon:
                assert ev == TextPreview(message_id="m1", text="partial")
                await h_abandon.cancel()
                break
            await h_abandon.finish()
            assert h_abandon.run_id not in runs._live_runs
            assert h_abandon.run_id in server.cancelled_runs

            # run.cancelled yields Cancelled().
            h_cancel = await runs.run(_make_request(1303, session="1:2:3"))
            assert h_cancel.run_id is not None
            await server.emit("run.cancelled", h_cancel.run_id)
            assert await _collect(h_cancel) == [Cancelled()]
            await h_cancel.finish()
        finally:
            await runs.aclose()


async def test_unavailable_after_retry_removes_idless_record(tmp_path: Path) -> None:
    store = PendingStore(tmp_path / "pending.json")
    attempts = 0

    async with FakeWeftlineServer() as server:

        async def handle_start(
            ws: ServerConnection, _req_id: Any, _params: dict[str, Any]
        ) -> dict[str, Any] | None:
            nonlocal attempts
            attempts += 1
            await ws.close()
            return None

        server.on_run_start = handle_start
        runs = _make_client(server.url, store, connect_timeout=1.0, request_timeout=1.0)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            with pytest.raises(Unavailable):
                await runs.run(_make_request(1401))
        finally:
            await runs.aclose()

    assert attempts == 2
    assert await store.all() == []


async def test_unexpected_connection_error_is_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fatal_calls: list[Exception] = []
    fatal_event = asyncio.Event()

    def on_fatal(exc: Exception) -> None:
        fatal_calls.append(exc)
        fatal_event.set()

    runs = _make_client(
        "ws://127.0.0.1:1/plugin/v1",
        PendingStore(tmp_path / "pending.json"),
        on_fatal=on_fatal,
    )
    error = RuntimeError("client loop broke")

    async def broken_run() -> None:
        raise error

    monkeypatch.setattr(runs._client, "run", broken_run)
    await runs.start()
    try:
        await asyncio.wait_for(fatal_event.wait(), timeout=1.0)
        with pytest.raises(Unavailable):
            await runs.run(_make_request(1301))
    finally:
        await runs.aclose()

    assert fatal_calls == [error]


async def test_unexpected_start_error_forgets_the_pending_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    runs = _make_client("ws://127.0.0.1:1/plugin/v1", store)

    async def broken(**_kwargs: Any) -> None:
        raise RuntimeError("client bug")

    monkeypatch.setattr(runs._client, "wait_ready", broken)
    with pytest.raises(RuntimeError):
        await runs.run(_make_request(1401))

    assert await store.all() == []
    assert runs._current_process_messages == set()


async def test_failed_recovery_is_tried_again_after_a_reconnect(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    await store.add(PendingRun(1501, 1, 2, None, time.time()))
    attempts = 0

    async def on_recovered(_record: PendingRun, handle: RunHandle) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("Discord is not ready")
        await handle.finish()

    runs = _make_client("ws://127.0.0.1:1/x", store, on_recovered=on_recovered)
    for _ in range(2):
        await runs._recover()
        await asyncio.gather(*runs._recovered_tasks)

    assert attempts == 2
    assert await store.all() == []


async def test_tools_are_logged_without_their_contents(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    async with FakeWeftlineServer() as server:
        runs = _make_client(server.url, store)
        await runs.start()
        try:
            await server.wait_for_subscription(1)
            with caplog.at_level(logging.INFO, logger="rosetta.chat.weftline"):
                handle = await runs.run(_make_request(951))
                assert handle.run_id is not None
                call = {"call_id": "c1", "tool": "rosetta.music_search"}
                await server.emit(
                    "tool.started",
                    handle.run_id,
                    call | {"arguments": {"keyword": "SECRET"}},
                )
                await server.emit(
                    "tool.completed",
                    handle.run_id,
                    call
                    | {
                        "outcome": "ok",
                        "text": '{"ok": false, "code": "no_tracks_found", "message": "SECRET"}',
                    },
                )
                await server.emit("run.completed", handle.run_id, {"text": "SECRET"})
                assert await _collect(handle) == [
                    ToolStarted(
                        call_id="c1",
                        tool="rosetta.music_search",
                        arguments={"keyword": "SECRET"},
                    ),
                    ToolFinished(call_id="c1", ok=False, code="no_tracks_found"),
                    Completed(text="SECRET"),
                ]
                await handle.finish()
        finally:
            await runs.aclose()

    run = f"Run {handle.run_id}: "
    messages = [record.getMessage() for record in caplog.records]
    assert messages[0] == run + "started for message 951"
    assert messages[1] == run + "tool rosetta.music_search started"
    assert messages[2].startswith(
        run + "tool rosetta.music_search ended: ok, no_tracks_found ("
    )
    assert messages[3] == run + "completed"
    assert "SECRET" not in caplog.text
