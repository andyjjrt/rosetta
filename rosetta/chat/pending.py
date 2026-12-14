"""Durable store of in-flight runs so restarts do not lose or duplicate answers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class PendingRun:
    message_id: int
    channel_id: int
    # The bot's answer. None until there is something to show.
    preview_id: int | None
    run_id: str | None
    created_at: float


def _parse_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid Discord ID")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError(f"invalid Discord ID: {value!r}")


def _parse_record(raw: Any) -> PendingRun:
    if not isinstance(raw, dict):
        raise ValueError("pending run entry must be an object")
    run_id = raw.get("run_id")
    preview_id = raw.get("preview_id")
    if run_id is not None and not isinstance(run_id, str):
        raise ValueError("run_id must be a string or null")
    created_at = raw.get("created_at")
    if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
        raise ValueError("created_at must be a number")
    return PendingRun(
        message_id=_parse_id(raw.get("message_id")),
        channel_id=_parse_id(raw.get("channel_id")),
        preview_id=None if preview_id is None else _parse_id(preview_id),
        run_id=run_id,
        created_at=float(created_at),
    )


def _serialize_records(runs: dict[int, PendingRun]) -> bytes:
    payload = {
        "version": _SCHEMA_VERSION,
        "runs": [
            {
                "message_id": str(run.message_id),
                "channel_id": str(run.channel_id),
                "preview_id": None if run.preview_id is None else str(run.preview_id),
                "run_id": run.run_id,
                "created_at": run.created_at,
            }
            for run in runs.values()
        ],
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _rename_corrupt(path: Path) -> None:
    suffix = f".corrupt.{time.time_ns()}"
    target = path.with_name(f"{path.name}{suffix}")
    try:
        os.replace(path, target)
    except OSError:
        logger.warning("Failed to rename corrupt pending store %s", path, exc_info=True)


def _load_sync(path: Path) -> dict[int, PendingRun]:
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        logger.warning("Failed to read pending store %s", path, exc_info=True)
        return {}

    try:
        data = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != _SCHEMA_VERSION:
            raise ValueError("unsupported pending store schema")
        entries = data.get("runs")
        if not isinstance(entries, list):
            raise ValueError("runs must be a list")
        runs: dict[int, PendingRun] = {}
        for entry in entries:
            record = _parse_record(entry)
            runs[record.message_id] = record
        return runs
    except (UnicodeDecodeError, ValueError):
        logger.warning(
            "Corrupt pending store %s; renaming aside and starting empty", path
        )
        _rename_corrupt(path)
        return {}


def _write_atomic_sync(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    closed = False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            closed = True
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if not closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


class PendingStore:
    """Atomic JSON store for in-flight runs; write failures never block replies."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self._runs: dict[int, PendingRun] | None = None

    async def _ensure_loaded(self) -> dict[int, PendingRun]:
        if self._runs is None:
            self._runs = await asyncio.to_thread(_load_sync, self._path)
        return self._runs

    async def _save(self, runs: dict[int, PendingRun]) -> None:
        payload = _serialize_records(runs)
        try:
            await asyncio.to_thread(_write_atomic_sync, self._path, payload)
        except OSError:
            logger.warning(
                "Failed to persist pending store %s; recovery for this run may be lost",
                self._path,
                exc_info=True,
            )

    async def all(self) -> list[PendingRun]:
        async with self._lock:
            runs = await self._ensure_loaded()
            return list(runs.values())

    async def preview_id(self, message_id: int) -> int | None:
        """Return the bot's answer to this message, while its run is active."""
        async with self._lock:
            run = (await self._ensure_loaded()).get(message_id)
            return None if run is None else run.preview_id

    async def add(self, run: PendingRun) -> None:
        async with self._lock:
            runs = await self._ensure_loaded()
            runs[run.message_id] = run
            await self._save(runs)

    async def set_run_id(self, message_id: int, run_id: str) -> None:
        async with self._lock:
            runs = await self._ensure_loaded()
            existing = runs.get(message_id)
            if existing is None or existing.run_id == run_id:
                return
            runs[message_id] = replace(existing, run_id=run_id)
            await self._save(runs)

    async def set_preview_id(self, message_id: int, preview_id: int) -> None:
        async with self._lock:
            runs = await self._ensure_loaded()
            existing = runs.get(message_id)
            if existing is None or existing.preview_id == preview_id:
                return
            runs[message_id] = replace(existing, preview_id=preview_id)
            await self._save(runs)

    async def remove(self, message_id: int) -> None:
        async with self._lock:
            runs = await self._ensure_loaded()
            if runs.pop(message_id, None) is None:
                return
            await self._save(runs)
