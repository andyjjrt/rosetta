"""Tests for rosetta.chat.pending."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from pathlib import Path

import pytest

from rosetta.chat.pending import PendingRun, PendingStore

pytestmark = pytest.mark.anyio


async def test_missing_file_returns_empty_without_creating_file(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "pending-runs.json"
    store = PendingStore(path)

    assert await store.all() == []
    assert not path.exists()


async def test_add_set_run_id_remove_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "dir" / "pending-runs.json"
    store = PendingStore(path)
    run = PendingRun(
        message_id=123456789012345678,
        channel_id=987654321098765432,
        preview_id=555555555555555555,
        run_id=None,
        created_at=1700000000.5,
    )

    await store.add(run)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.glob("*.tmp")) == []

    # IDs are serialized as decimal strings and no user text field exists.
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == {
        "version": 1,
        "runs": [
            {
                "message_id": "123456789012345678",
                "channel_id": "987654321098765432",
                "preview_id": "555555555555555555",
                "run_id": None,
                "created_at": 1700000000.5,
            }
        ],
    }

    await store.set_run_id(run.message_id, "run_01")
    reloaded = PendingStore(path)
    assert await reloaded.all() == [
        PendingRun(
            message_id=run.message_id,
            channel_id=run.channel_id,
            preview_id=run.preview_id,
            run_id="run_01",
            created_at=run.created_at,
        )
    ]

    await reloaded.remove(run.message_id)
    assert await PendingStore(path).all() == []


async def test_noop_set_run_id_and_remove_for_missing_id(tmp_path: Path) -> None:
    path = tmp_path / "pending.json"
    store = PendingStore(path)

    await store.set_run_id(999, "run_99")
    await store.remove(999)
    assert not path.exists()


@pytest.mark.parametrize(
    "payload",
    [
        b"{not json",
        b"[]",
        b'{"version": 99, "runs": []}',
        b'{"version": 1, "runs": "not-a-list"}',
        b'{"version": 1, "runs": [{"message_id": true, "channel_id": "1", "preview_id": "2", "run_id": null, "created_at": 1}]}',
        b'{"version": 1, "runs": [{"message_id": "abc", "channel_id": "1", "preview_id": "2", "run_id": null, "created_at": 1}]}',
        b'{"version": 1, "runs": [{"message_id": "1", "channel_id": "2", "preview_id": "3", "run_id": 123, "created_at": 1}]}',
    ],
)
async def test_corrupt_file_is_renamed_logged_and_treated_as_empty(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    payload: bytes,
) -> None:
    path = tmp_path / "pending-runs.json"
    path.write_bytes(payload)

    with caplog.at_level(logging.WARNING, logger="rosetta.chat.pending"):
        store = PendingStore(path)
        records = await store.all()

    assert records == []
    assert not path.exists()
    corrupt_files = list(tmp_path.glob("pending-runs.json.corrupt.*"))
    assert len(corrupt_files) == 1
    assert corrupt_files[0].read_bytes() == payload
    assert any("Corrupt pending store" in rec.message for rec in caplog.records)


async def test_write_failure_is_logged_and_does_not_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "pending-runs.json"
    store = PendingStore(path)

    def fail_replace(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)

    run = PendingRun(
        message_id=10,
        channel_id=20,
        preview_id=30,
        run_id=None,
        created_at=100.0,
    )
    with caplog.at_level(logging.WARNING, logger="rosetta.chat.pending"):
        await store.add(run)
        await store.set_run_id(10, "run_10")
        await store.remove(10)

    assert not path.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert any(
        "Failed to persist pending store" in rec.message for rec in caplog.records
    )


async def test_concurrent_mutations_are_serialized(tmp_path: Path) -> None:
    path = tmp_path / "pending-runs.json"
    store = PendingStore(path)

    async def worker(i: int) -> None:
        await store.add(
            PendingRun(
                message_id=i,
                channel_id=100 + i,
                preview_id=200 + i,
                run_id=None,
                created_at=float(i),
            )
        )
        await store.set_run_id(i, f"run_{i}")

    await asyncio.gather(*(worker(i) for i in range(20)))

    reloaded = await PendingStore(path).all()
    assert len(reloaded) == 20
    assert {r.message_id: r.run_id for r in reloaded} == {
        i: f"run_{i}" for i in range(20)
    }


async def test_preview_id_is_known_only_while_the_run_is_pending(
    tmp_path: Path,
) -> None:
    store = PendingStore(tmp_path / "pending.json")
    await store.add(PendingRun(1, 2, None, None, 0.0))
    assert await store.preview_id(1) is None
    assert await PendingStore(tmp_path / "pending.json").all() == await store.all()
    await store.set_preview_id(1, 3)
    assert await PendingStore(tmp_path / "pending.json").preview_id(1) == 3
    await store.remove(1)
    await store.set_preview_id(1, 4)
    assert await store.preview_id(1) is None
