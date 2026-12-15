"""Weftline core client: per-run event streams, retry, and restart recovery."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from weftline_plugin import ConnectionLost, FatalError, WeftlineClient, WeftlineError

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

logger = logging.getLogger(__name__)

# Weftline stores a subscription with its filter and refuses the same name with
# another filter, which stops the bot. Change the name whenever the filter changes.
SUBSCRIPTION = "replies"
SUBSCRIPTION_FILTER: dict[str, Any] = {
    "origin": "self",
    "types": ["run.*", "message.*", "tool.*"],
}
SOFTWARE = "rosetta"

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_MAX_QUEUED_ITEMS = 128

type _RawEvent = dict[str, Any]
type _TerminalEvent = Completed | Failed | Cancelled


@dataclass(frozen=True, slots=True)
class RunRequest:
    message_id: int
    channel_id: int
    session: str
    text: str
    context: dict[str, str]
    metadata: dict[str, str]


class Busy(Exception):
    pass


class AlreadyHandled(Exception):
    pass


class Unavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _ActivePreview:
    message_id: str


type _QueueItem = _ActivePreview | TextPreview | ToolStarted | ToolFinished


def _refusal_code(text: Any) -> str | None:
    """Return the code of a result like {"ok": false, "code": "not_playing"}."""
    if not isinstance(text, str):
        return None
    try:
        result = json.loads(text)
    except ValueError:
        return None
    if not isinstance(result, dict) or result.get("ok") is not False:
        return None
    code = result.get("code")
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code):
        return code
    return "refused"


class _RunState:
    """Coalesced event state for one run with per-run cursor deduplication."""

    def __init__(self, run_id: str | None) -> None:
        self.run_id = run_id
        self._items: deque[_QueueItem] = deque()
        self._active_msg_id: str | None = None
        self._active_chunks: list[str] = []
        self._completed_msg_ids: set[str] = set()
        self._last_completed_text: str | None = None
        self._last_cursor: int | None = None
        self._terminal: _TerminalEvent | None = None
        self._tool_starts: dict[str, float] = {}
        self._wakeup = asyncio.Event()

    @property
    def is_terminal(self) -> bool:
        return self._terminal is not None

    def _enqueue(self, item: _QueueItem) -> None:
        if len(self._items) >= _MAX_QUEUED_ITEMS:
            self._items.popleft()
        self._items.append(item)

    def _freeze_active(self) -> None:
        if self._active_msg_id is None:
            return
        msg_id = self._active_msg_id
        text = "".join(self._active_chunks)
        for idx in range(len(self._items) - 1, -1, -1):
            item = self._items[idx]
            if isinstance(item, _ActivePreview) and item.message_id == msg_id:
                self._items[idx] = TextPreview(message_id=msg_id, text=text)
                break
        self._active_msg_id = None
        self._active_chunks = []

    def _ensure_active_slot(self, msg_id: str) -> None:
        if (
            self._items
            and isinstance(self._items[-1], _ActivePreview)
            and self._items[-1].message_id == msg_id
        ):
            return
        self._enqueue(_ActivePreview(message_id=msg_id))

    def _set_terminal(self, event: _TerminalEvent) -> None:
        if self._terminal is not None:
            return
        self._terminal = event
        self._wakeup.set()
        logger.info("Run %s: %s", self.run_id, type(event).__name__.lower())

    def fail(self) -> None:
        self._set_terminal(Failed())

    def resolve_from_run_get(self, view: dict[str, Any]) -> bool:
        """Apply a terminal run.get snapshot. Returns True if the run is terminal."""
        status = view.get("status")
        if status == "completed":
            text = view.get("text")
            final_text = text if isinstance(text, str) else self._last_completed_text
            self._set_terminal(Completed(text=final_text))
            return True
        if status == "failed":
            error = view.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            logger.error(
                "Weftline run failed: run_id=%s code=%s message=%s",
                self.run_id,
                code,
                message,
            )
            self._set_terminal(Failed())
            return True
        if status == "cancelled":
            self._set_terminal(Cancelled())
            return True
        return False

    def ingest(self, event: _RawEvent) -> None:
        if self._terminal is not None:
            return

        cursor = event.get("cursor")
        if isinstance(cursor, int) and not isinstance(cursor, bool):
            if self._last_cursor is not None and cursor <= self._last_cursor:
                return
            self._last_cursor = cursor

        event_type = event.get("type")
        data = event.get("data")
        data = data if isinstance(data, dict) else {}

        if event_type == "message.delta":
            msg_id = data.get("message_id")
            chunk = data.get("text")
            if not isinstance(msg_id, str) or not isinstance(chunk, str):
                return
            if msg_id in self._completed_msg_ids:
                return
            if msg_id != self._active_msg_id:
                self._freeze_active()
                self._active_msg_id = msg_id
                self._active_chunks = [chunk]
            else:
                self._active_chunks.append(chunk)
            self._ensure_active_slot(msg_id)
            self._wakeup.set()
            return

        if event_type == "message.completed":
            msg_id = data.get("message_id")
            text = data.get("text")
            if not isinstance(msg_id, str) or not isinstance(text, str):
                return
            self._completed_msg_ids.add(msg_id)
            self._last_completed_text = text
            if msg_id != self._active_msg_id:
                self._freeze_active()
                self._active_msg_id = msg_id
            self._active_chunks = [text]
            self._ensure_active_slot(msg_id)
            self._wakeup.set()
            return

        if event_type == "tool.started":
            call_id, tool = str(data.get("call_id")), str(data.get("tool"))
            self._tool_starts[call_id] = time.monotonic()
            logger.info("Run %s: tool %s started", self.run_id, tool)
            arguments = data.get("arguments")
            self._enqueue(
                ToolStarted(
                    call_id=call_id,
                    tool=tool,
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )
            self._wakeup.set()
            return

        if event_type == "tool.completed":
            # Log only the outcome: arguments and results can hold what members wrote.
            call_id, outcome = str(data.get("call_id")), str(data.get("outcome"))
            refusal = _refusal_code(data.get("text"))
            started = self._tool_starts.pop(call_id, None)
            logger.info(
                "Run %s: tool %s ended: %s%s",
                self.run_id,
                data.get("tool"),
                outcome if refusal is None else f"{outcome}, {refusal}",
                "" if started is None else f" ({time.monotonic() - started:.1f}s)",
            )
            self._enqueue(
                ToolFinished(
                    call_id=call_id,
                    ok=outcome == "ok" and refusal is None,
                    code=refusal,
                )
            )
            self._wakeup.set()
            return

        if event_type == "run.completed":
            text = data.get("text")
            final_text = text if isinstance(text, str) else self._last_completed_text
            self._set_terminal(Completed(text=final_text))
            return

        if event_type == "run.failed":
            logger.error(
                "Weftline run failed: run_id=%s code=%s message=%s",
                self.run_id,
                data.get("code"),
                data.get("message"),
            )
            self._set_terminal(Failed())
            return

        if event_type == "run.cancelled":
            self._set_terminal(Cancelled())
            return

    def pop_next(self) -> RunEvent | None:
        if self._items:
            item = self._items.popleft()
            if isinstance(item, _ActivePreview):
                text = "".join(self._active_chunks)
                self._active_chunks = [text]
                return TextPreview(message_id=item.message_id, text=text)
            return item
        return self._terminal

    async def wait_next(self) -> RunEvent:
        while True:
            event = self.pop_next()
            if event is not None:
                return event
            self._wakeup.clear()
            # Re-check after clearing so a concurrent ingest is never missed.
            event = self.pop_next()
            if event is not None:
                return event
            await self._wakeup.wait()


@dataclass(slots=True)
class _EarlyRun:
    state: _RunState
    expires_at: float


class RunHandle:
    """Consumer handle for one live or recovered Weftline run."""

    def __init__(
        self,
        *,
        run_id: str | None,
        message_id: int,
        state: _RunState,
        owner: WeftlineRuns,
    ) -> None:
        self.run_id = run_id
        self._message_id = message_id
        self._state = state
        self._owner = owner
        self._finished = False

    def __aiter__(self) -> AsyncIterator[RunEvent]:
        return self._stream()

    async def _stream(self) -> AsyncIterator[RunEvent]:
        try:
            while True:
                event = await self._state.wait_next()
                yield event
                if isinstance(event, (Completed, Failed, Cancelled)):
                    return
        finally:
            self._owner._detach(self.run_id, self._state)

    async def cancel(self) -> None:
        if self.run_id is None:
            return
        await self._owner._cancel(self.run_id)

    async def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._owner._detach(self.run_id, self._state)
        self._owner._current_process_messages.discard(self._message_id)
        await self._owner._pending.remove(self._message_id)


class WeftlineRuns:
    """Single WebSocket connection to Weftline core with per-run streams and recovery."""

    def __init__(
        self,
        url: str,
        token: str,
        agent: str,
        pending: PendingStore,
        on_recovered: Callable[[PendingRun, RunHandle], Awaitable[None]],
        on_fatal: Callable[[Exception], None],
        *,
        connect_timeout: float = 10.0,
        request_timeout: float = 10.0,
        initial_backoff: float = 0.5,
        max_backoff: float = 30.0,
        early_buffer_max_runs: int = 128,
        early_buffer_ttl: float = 60.0,
        pending_max_age: float = 24 * 3600.0,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._agent = agent
        self._pending = pending
        self._on_recovered = on_recovered
        self._on_fatal = on_fatal
        self._connect_timeout = connect_timeout
        self._request_timeout = request_timeout
        self._early_buffer_max_runs = early_buffer_max_runs
        self._early_buffer_ttl = early_buffer_ttl
        self._pending_max_age = pending_max_age
        self._clock = clock
        self._monotonic = monotonic

        self._client = WeftlineClient(
            url,
            token,
            SOFTWARE,
            on_event=self._on_event,
            on_ready=self._on_ready,
            initial_backoff=initial_backoff,
            max_backoff=max_backoff,
            request_timeout=request_timeout,
        )

        self._live_runs: dict[str, _RunState] = {}
        self._early_runs: OrderedDict[str, _EarlyRun] = OrderedDict()
        self._current_process_messages: set[int] = set()
        self._recovered_messages: set[int] = set()

        self._conn_epoch = 0
        self._ack_latest: tuple[int, int] | None = None
        self._ack_sent: tuple[int, int] | None = None
        self._ack_event = asyncio.Event()

        self._serve_task: asyncio.Task[None] | None = None
        self._ack_task: asyncio.Task[None] | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._recovered_tasks: set[asyncio.Task[None]] = set()
        self._fatal: Exception | None = None
        self._fatal_called = False
        self._closing = False

    async def start(self) -> None:
        """Start connecting in the background and return immediately."""
        if self._serve_task is not None:
            return
        await self._client.subscribe(SUBSCRIPTION, SUBSCRIPTION_FILTER)
        self._ack_task = asyncio.create_task(self._ack_loop())
        self._serve_task = asyncio.create_task(self._serve())

    async def _serve(self) -> None:
        try:
            await self._client.run()
        except Exception as exc:
            # FatalError is a refusal by core. Anything else is a bug in the client
            # loop, and the bot would otherwise stay online but deaf.
            self._fatal = exc
            logger.error(
                "Weftline connection stopped permanently: %s",
                exc,
                exc_info=not isinstance(exc, FatalError),
            )
            self._fail_all_live()
            if not self._fatal_called:
                self._fatal_called = True
                try:
                    self._on_fatal(exc)
                except Exception:
                    logger.exception("on_fatal callback failed")

    def _fail_all_live(self) -> None:
        states = list(self._live_runs.values())
        self._live_runs.clear()
        for state in states:
            state.fail()

    def _detach(self, run_id: str | None, state: _RunState) -> None:
        if run_id is not None and self._live_runs.get(run_id) is state:
            self._live_runs.pop(run_id, None)

    async def _cancel(self, run_id: str) -> None:
        try:
            await self._client.request(
                "run.cancel",
                {"run_id": run_id},
                timeout=self._request_timeout,
            )
        except (ConnectionLost, TimeoutError, WeftlineError) as exc:
            logger.warning("Failed to cancel run %s: %s", run_id, exc)

    def _purge_expired_early(self, now: float) -> None:
        expired = [
            run_id
            for run_id, entry in self._early_runs.items()
            if entry.expires_at <= now
        ]
        for run_id in expired:
            self._early_runs.pop(run_id, None)

    def _get_or_create_early(self, run_id: str) -> _RunState:
        now = self._monotonic()
        self._purge_expired_early(now)
        entry = self._early_runs.get(run_id)
        if entry is not None:
            entry.expires_at = now + self._early_buffer_ttl
            self._early_runs.move_to_end(run_id)
            return entry.state
        while len(self._early_runs) >= self._early_buffer_max_runs:
            self._early_runs.popitem(last=False)
        state = _RunState(run_id)
        self._early_runs[run_id] = _EarlyRun(
            state=state,
            expires_at=now + self._early_buffer_ttl,
        )
        return state

    def _attach_run(self, run_id: str) -> _RunState:
        now = self._monotonic()
        early = self._early_runs.pop(run_id, None)
        if early is not None and early.expires_at > now:
            state = early.state
        else:
            state = _RunState(run_id)
        if not state.is_terminal:
            self._live_runs[run_id] = state
        return state

    async def _on_event(self, event: _RawEvent) -> None:
        """Route one event without awaiting anything."""
        cursor = event.get("cursor")
        if isinstance(cursor, int) and not isinstance(cursor, bool):
            epoch = self._conn_epoch
            if (
                self._ack_latest is None
                or self._ack_latest[0] != epoch
                or cursor > self._ack_latest[1]
            ):
                self._ack_latest = (epoch, cursor)
                self._ack_event.set()

        run_id = event.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return

        state = self._live_runs.get(run_id)
        if state is not None:
            state.ingest(event)
            if state.is_terminal:
                self._live_runs.pop(run_id, None)
            return

        early_state = self._get_or_create_early(run_id)
        early_state.ingest(event)

    async def _ack_loop(self) -> None:
        while not self._closing:
            await self._ack_event.wait()
            self._ack_event.clear()
            target = self._ack_latest
            if target is None or target == self._ack_sent:
                continue
            epoch, cursor = target
            if epoch != self._conn_epoch:
                continue
            try:
                await self._client.ack(SUBSCRIPTION, cursor)
            except (ConnectionLost, TimeoutError, WeftlineError) as exc:
                logger.debug("Ack failed for cursor %s: %s", cursor, exc)
            else:
                self._ack_sent = target

    async def _on_ready(self) -> None:
        self._conn_epoch += 1
        self._ack_latest = None
        if self._recovery_task is not None and not self._recovery_task.done():
            self._recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recovery_task
        self._recovery_task = asyncio.create_task(self._recover())

    async def _recover(self) -> None:
        records = await self._pending.all()
        now = self._clock()
        checked_run_ids: set[str] = set()

        for record in records:
            if now - record.created_at > self._pending_max_age:
                await self._pending.remove(record.message_id)
                continue

            if record.message_id in self._current_process_messages:
                continue

            if record.message_id in self._recovered_messages:
                continue

            if record.run_id is None:
                state = _RunState(None)
                state.fail()
                self._recovered_messages.add(record.message_id)
                self._spawn_recovered(record, state)
                continue

            run_id = record.run_id
            checked_run_ids.add(run_id)
            try:
                view = await self._client.request(
                    "run.get",
                    {"run_id": run_id},
                    timeout=self._request_timeout,
                )
            except WeftlineError as exc:
                if exc.code == "not_found":
                    state = _RunState(run_id)
                    state.fail()
                    self._recovered_messages.add(record.message_id)
                    self._spawn_recovered(record, state)
                else:
                    logger.warning(
                        "run.get failed during recovery for %s: %s", run_id, exc
                    )
                continue
            except (ConnectionLost, TimeoutError) as exc:
                logger.warning(
                    "run.get interrupted during recovery for %s: %s", run_id, exc
                )
                return

            view_dict = view if isinstance(view, dict) else {}
            status = view_dict.get("status")
            if status in _TERMINAL_STATUSES:
                early = self._early_runs.pop(run_id, None)
                state = _RunState(run_id)
                if early is not None and early.state._last_completed_text is not None:
                    state._last_completed_text = early.state._last_completed_text
                state.resolve_from_run_get(view_dict)
                self._recovered_messages.add(record.message_id)
                self._spawn_recovered(record, state)
            else:
                state = self._attach_run(run_id)
                self._recovered_messages.add(record.message_id)
                self._current_process_messages.add(record.message_id)
                self._spawn_recovered(record, state)

        for run_id in list(self._live_runs.keys()):
            if run_id in checked_run_ids:
                continue
            state = self._live_runs.get(run_id)
            if state is None or state.is_terminal:
                continue
            try:
                view = await self._client.request(
                    "run.get",
                    {"run_id": run_id},
                    timeout=self._request_timeout,
                )
            except WeftlineError as exc:
                if exc.code == "not_found":
                    state.fail()
                    self._live_runs.pop(run_id, None)
                else:
                    logger.warning("run.get failed for live run %s: %s", run_id, exc)
                continue
            except (ConnectionLost, TimeoutError) as exc:
                logger.warning("run.get interrupted for live run %s: %s", run_id, exc)
                return

            view_dict = view if isinstance(view, dict) else {}
            if state.resolve_from_run_get(view_dict):
                self._live_runs.pop(run_id, None)

    def _spawn_recovered(self, record: PendingRun, state: _RunState) -> None:
        handle = RunHandle(
            run_id=record.run_id,
            message_id=record.message_id,
            state=state,
            owner=self,
        )
        task = asyncio.create_task(self._invoke_recovered(record, handle))
        self._recovered_tasks.add(task)
        task.add_done_callback(self._recovered_tasks.discard)

    async def _invoke_recovered(self, record: PendingRun, handle: RunHandle) -> None:
        try:
            await self._on_recovered(record, handle)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "on_recovered failed for message_id=%s run_id=%s",
                record.message_id,
                record.run_id,
            )
            # The record is still there: try again after the next reconnect.
            self._detach(record.run_id, handle._state)
            self._recovered_messages.discard(record.message_id)
            self._current_process_messages.discard(record.message_id)

    async def _catch_up(self, run_id: str, state: _RunState) -> None:
        if state.is_terminal:
            return
        try:
            view = await self._client.request(
                "run.get",
                {"run_id": run_id},
                timeout=self._request_timeout,
            )
        except WeftlineError as exc:
            if exc.code == "not_found":
                state.fail()
                self._live_runs.pop(run_id, None)
            else:
                logger.warning("run.get catch-up failed for %s: %s", run_id, exc)
            return
        except (ConnectionLost, TimeoutError) as exc:
            logger.warning("run.get catch-up interrupted for %s: %s", run_id, exc)
            return

        view_dict = view if isinstance(view, dict) else {}
        if state.resolve_from_run_get(view_dict):
            self._live_runs.pop(run_id, None)

    async def _request_start(self, params: dict[str, Any]) -> tuple[str, bool]:
        """Send run.start, once more if the outcome is unknown.

        Returns the run ID and whether the second attempt found the first one's run.
        """
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                await self._client.wait_ready(timeout=self._connect_timeout)
                reply = await self._client.request(
                    "run.start",
                    params,
                    timeout=self._request_timeout,
                )
            except WeftlineError as exc:
                if exc.code == "busy":
                    raise Busy from exc
                logger.warning("Weftline refused run.start: code=%s", exc.code)
                raise Unavailable(exc.code) from exc
            except (ConnectionLost, TimeoutError) as exc:
                last_error = exc
                if self._closing or self._fatal is not None:
                    break
                continue

            reply = reply if isinstance(reply, dict) else {}
            duplicate = bool(reply.get("duplicate"))
            if duplicate and attempt == 0:
                raise AlreadyHandled
            run_id = reply.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise Unavailable("Weftline core returned an invalid run_id")
            return run_id, duplicate
        raise Unavailable("Weftline core did not confirm the run") from last_error

    async def reset_session(self, session: str) -> None:
        """Make later runs in the session forget everything before now."""
        if self._fatal is not None:
            raise Unavailable(
                "Weftline connection stopped permanently"
            ) from self._fatal
        try:
            await self._client.wait_ready(timeout=self._connect_timeout)
            await self._client.request(
                "session.reset", {"session": session}, timeout=self._request_timeout
            )
        except WeftlineError as exc:
            if exc.code == "not_found":
                return  # Nothing was ever said in this session.
            if exc.code == "busy":
                raise Busy from exc
            logger.warning("Weftline refused session.reset: code=%s", exc.code)
            raise Unavailable(exc.code) from exc
        except (ConnectionLost, TimeoutError) as exc:
            raise Unavailable("Weftline core did not confirm the reset") from exc

    async def run(self, request: RunRequest) -> RunHandle:
        """Start a run and return a handle streaming its events."""
        if self._fatal is not None:
            raise Unavailable(
                "Weftline connection stopped permanently"
            ) from self._fatal

        existing_ids = {record.message_id for record in await self._pending.all()}
        added_record = request.message_id not in existing_ids
        if added_record:
            self._current_process_messages.add(request.message_id)
            await self._pending.add(
                PendingRun(
                    message_id=request.message_id,
                    channel_id=request.channel_id,
                    preview_id=None,
                    run_id=None,
                    created_at=self._clock(),
                )
            )

        params = {
            "agent": self._agent,
            "session": request.session,
            "request_id": f"message-{request.message_id}",
            "input": [{"type": "text", "text": request.text}],
            "context": dict(request.context),
            "metadata": dict(request.metadata),
            "when_busy": "reject",
        }

        try:
            run_id, duplicate_on_retry = await self._request_start(params)
        except Exception:
            # The caller reports this to Discord and gets no handle to finish, so
            # the record must go. A cancellation (shutdown) keeps it.
            if added_record:
                self._current_process_messages.discard(request.message_id)
                await self._pending.remove(request.message_id)
            raise

        logger.info("Run %s: started for message %s", run_id, request.message_id)
        self._current_process_messages.add(request.message_id)
        state = self._attach_run(run_id)
        await self._pending.set_run_id(request.message_id, run_id)

        if duplicate_on_retry:
            await self._catch_up(run_id, state)

        return RunHandle(
            run_id=run_id,
            message_id=request.message_id,
            state=state,
            owner=self,
        )

    async def aclose(self) -> None:
        """Close the connection without cancelling runs or deleting pending records."""
        self._closing = True
        self._ack_event.set()
        await self._client.close()

        tasks: list[asyncio.Task[Any]] = []
        if self._ack_task is not None:
            self._ack_task.cancel()
            tasks.append(self._ack_task)
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            tasks.append(self._recovery_task)
        for task in list(self._recovered_tasks):
            task.cancel()
            tasks.append(task)
        if self._serve_task is not None:
            tasks.append(self._serve_task)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._ack_task = None
        self._recovery_task = None
        self._serve_task = None
