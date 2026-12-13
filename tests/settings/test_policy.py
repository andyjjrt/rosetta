"""Contract tests for the guild policy store."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import anyio
import pytest

from rosetta.settings import policy as policy_module
from rosetta.settings.policy import (
    GuildPolicy,
    GuildPolicyLoadError,
    GuildPolicyStore,
)

pytestmark = pytest.mark.anyio


def policy_path(tmp_path: Path) -> Path:
    return tmp_path / ".data" / "rosetta" / "guild-policies.json"


def write_policy(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


def sibling_temps(path: Path) -> list[Path]:
    return [entry for entry in path.parent.iterdir() if entry.name != path.name]


async def test_missing_file_and_unknown_guild_fail_closed(tmp_path: Path) -> None:
    # Given: no policy file exists.
    path = policy_path(tmp_path)
    store = GuildPolicyStore(path)

    # When: an unknown guild is queried.
    policy = await store.get(10)

    # Then: access fails closed and the read does not create a file.
    assert policy == GuildPolicy(enabled=False, channel_ids=frozenset())
    assert await store.allows(10, 20) is False
    assert path.exists() is False


async def test_allows_requires_enabled_guild_and_allowed_channel(
    tmp_path: Path,
) -> None:
    # Given: an enabled guild with one allowed channel.
    store = GuildPolicyStore(policy_path(tmp_path))
    await store.set_enabled(10, enabled=True)
    await store.update_channels(10, add={20})

    # When / Then: only the exact enabled guild and channel pair is allowed.
    assert await store.allows(10, 20) is True
    assert await store.allows(10, 30) is False
    assert await store.allows(11, 20) is False

    await store.set_enabled(10, enabled=False)
    assert await store.allows(10, 20) is False


async def test_mutations_persist_as_deterministic_compact_json(
    tmp_path: Path,
) -> None:
    # Given: guilds and channels are inserted out of numeric order.
    path = policy_path(tmp_path)
    store = GuildPolicyStore(path)
    await store.set_enabled(100, enabled=True)
    await store.update_channels(100, add={30})
    await store.update_channels(100, add={20})
    await store.update_channels(100, add={100})
    await store.set_enabled(10, enabled=False)
    await store.update_channels(10, add={5})

    # When / Then: the file is compact JSON with numeric sorting and loads back.
    assert path.read_text(encoding="utf-8") == (
        '{"version":1,"guilds":{"10":{"enabled":false,"channel_ids":["5"]},'
        '"100":{"enabled":true,"channel_ids":["20","30","100"]}}}'
    )
    reloaded = GuildPolicyStore(path)
    assert await reloaded.get(100) == GuildPolicy(
        enabled=True, channel_ids=frozenset({20, 30, 100})
    )
    assert await reloaded.get(10) == GuildPolicy(
        enabled=False, channel_ids=frozenset({5})
    )


async def test_mutations_reload_state_and_are_idempotent(tmp_path: Path) -> None:
    # Given: two store instances share one file.
    path = policy_path(tmp_path)
    first = GuildPolicyStore(path)
    second = GuildPolicyStore(path)

    # When: repeated and interleaved mutations run.
    await first.update_channels(10, add={20})
    await first.update_channels(10, add={20})
    await second.update_channels(10, add={30})
    await first.update_channels(10, remove={20})
    await first.update_channels(10, remove={20})

    # Then: each read-modify-write preserved the other writer's state.
    assert (await first.get(10)).channel_ids == frozenset({30})
    assert (await second.get(10)).channel_ids == frozenset({30})


async def test_concurrent_channel_updates_do_not_lose_data(tmp_path: Path) -> None:
    # Given: many callers will update the same guild at once.
    store = GuildPolicyStore(policy_path(tmp_path))
    expected = frozenset(range(20, 40))

    async def add(channel_id: int) -> None:
        await store.update_channels(10, add={channel_id})

    # When: the updates run concurrently through the store.
    async with anyio.create_task_group() as task_group:
        for channel_id in expected:
            task_group.start_soon(add, channel_id)

    # Then: every update survives its read-modify-write cycle.
    assert (await store.get(10)).channel_ids == expected


async def test_reads_and_writes_run_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: reads and writes record the thread that performs them.
    store = GuildPolicyStore(policy_path(tmp_path))
    read_threads: list[threading.Thread] = []
    write_threads: list[threading.Thread] = []
    original_read = policy_module._read_text
    original_write = store._write

    def recording_read(path: Path) -> str:
        read_threads.append(threading.current_thread())
        return original_read(path)

    def recording_write(policy_file: object) -> None:
        write_threads.append(threading.current_thread())
        original_write(policy_file)  # type: ignore[arg-type]

    monkeypatch.setattr(policy_module, "_read_text", recording_read)
    monkeypatch.setattr(store, "_write", recording_write)

    # When: a mutation runs.
    await store.set_enabled(10, enabled=True)

    # Then: neither the read nor the write ran on the event-loop thread.
    assert read_threads
    assert all(thread is not threading.main_thread() for thread in read_threads)
    assert write_threads
    assert all(thread is not threading.main_thread() for thread in write_threads)


@pytest.mark.parametrize(
    "payload",
    [
        "{not-json",
        json.dumps({"version": 2, "guilds": {}}),
        json.dumps({"version": 1, "guilds": []}),
        json.dumps(
            {"version": 1, "guilds": {"abc": {"enabled": True, "channel_ids": []}}}
        ),
        json.dumps(
            {"version": 1, "guilds": {"10": {"enabled": "yes", "channel_ids": []}}}
        ),
        json.dumps(
            {"version": 1, "guilds": {"10": {"enabled": True, "channel_ids": [20]}}}
        ),
        json.dumps(
            {"version": 1, "guilds": {"10": {"enabled": True, "channel_ids": ["x"]}}}
        ),
        json.dumps(
            {"version": 1, "guilds": {"10": {"enabled": True, "channel_ids": ["１２"]}}}
        ),
    ],
)
async def test_load_failures_are_typed_and_leave_source_unchanged(
    tmp_path: Path, payload: str
) -> None:
    # Given: the policy file contains malformed or invalid data.
    path = policy_path(tmp_path)
    write_policy(path, payload)
    original = path.read_bytes()
    store = GuildPolicyStore(path)

    # When / Then: loading fails closed with a typed error and source bytes stay put.
    with pytest.raises(GuildPolicyLoadError):
        await store.get(10)
    assert await store.allows(10, 20) is False
    assert path.read_bytes() == original


async def test_unknown_fields_are_ignored(tmp_path: Path) -> None:
    # Given: the policy carries fields this version does not know.
    path = policy_path(tmp_path)
    write_policy(
        path,
        json.dumps(
            {
                "version": 1,
                "guilds": {
                    "10": {
                        "enabled": True,
                        "channel_ids": ["20"],
                        "extra": "ignored",
                    }
                },
                "extra": "ignored",
            }
        ),
    )

    # When / Then: the known fields still load.
    assert await GuildPolicyStore(path).get(10) == GuildPolicy(
        enabled=True, channel_ids=frozenset({20})
    )


async def test_invalid_utf8_is_a_load_error(tmp_path: Path) -> None:
    # Given: the policy file is not valid UTF-8.
    path = policy_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe{")
    original = path.read_bytes()

    # When / Then: the read failure is typed and the source is untouched.
    with pytest.raises(GuildPolicyLoadError):
        await GuildPolicyStore(path).get(10)
    assert path.read_bytes() == original


async def test_mutations_never_overwrite_an_unparseable_policy(
    tmp_path: Path,
) -> None:
    # Given: an existing policy file that cannot be parsed.
    path = policy_path(tmp_path)
    write_policy(path, "{not-json")
    original = path.read_bytes()
    store = GuildPolicyStore(path)

    # When / Then: every mutation refuses before writing anything.
    with pytest.raises(GuildPolicyLoadError):
        await store.set_enabled(10, enabled=True)
    with pytest.raises(GuildPolicyLoadError):
        await store.update_channels(10, add={20})
    with pytest.raises(GuildPolicyLoadError):
        await store.update_channels(10, remove={20})
    assert path.read_bytes() == original
    assert sibling_temps(path) == []


async def test_read_os_error_is_a_load_error_and_allows_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Given: reading the existing policy file raises OSError.
    path = policy_path(tmp_path)
    write_policy(path, json.dumps({"version": 1, "guilds": {}}))
    original = path.read_bytes()

    def fail_read(_: Path) -> str:
        raise PermissionError("permission denied")

    monkeypatch.setattr(policy_module, "_read_text", fail_read)
    store = GuildPolicyStore(path)

    # When / Then: get raises the typed load error and allows denies and logs.
    with pytest.raises(GuildPolicyLoadError):
        await store.get(10)

    caplog.set_level(logging.WARNING, logger="rosetta.settings.policy")
    assert await store.allows(10, 20) is False
    assert path.read_bytes() == original
    assert any(record.exc_info is not None for record in caplog.records)


async def test_allows_never_raises_on_unexpected_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: an unexpected failure while loading the policy.
    store = GuildPolicyStore(policy_path(tmp_path))

    def fail() -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "_load", fail)

    # When / Then: allows logs and denies instead of raising.
    assert await store.allows(10, 20) is False


async def test_atomic_write_uses_a_sibling_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a store that records the path handed to os.replace.
    path = policy_path(tmp_path)
    store = GuildPolicyStore(path)
    replace_calls: list[tuple[Path, Path]] = []
    original_replace = policy_module.os.replace

    def recording_replace(source: Path, destination: Path) -> None:
        replace_calls.append((Path(source), Path(destination)))
        original_replace(source, destination)

    monkeypatch.setattr(policy_module.os, "replace", recording_replace)

    # When: the first policy is written.
    await store.set_enabled(10, enabled=True)

    # Then: the temp file was a sibling of the target and is gone after replace.
    assert len(replace_calls) == 1
    source, destination = replace_calls[0]
    assert destination == path
    assert source.parent == path.parent
    assert source.name.startswith(f".{path.name}.")
    assert source.name.endswith(".tmp")
    assert source.exists() is False
    assert sibling_temps(path) == []


async def test_replace_failure_cleans_temp_and_preserves_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: an existing valid source file and an atomic replace failure.
    path = policy_path(tmp_path)
    write_policy(path, json.dumps({"version": 1, "guilds": {}}))
    original = path.read_bytes()
    store = GuildPolicyStore(path)

    def fail_replace(source: Path, destination: Path) -> None:
        raise PermissionError(source, destination)

    monkeypatch.setattr(policy_module.os, "replace", fail_replace)

    # When / Then: the save failure propagates and leaves no temp files.
    with pytest.raises(PermissionError):
        await store.update_channels(10, add={20})
    assert path.read_bytes() == original
    assert sibling_temps(path) == []


@pytest.mark.parametrize("guild_id", [-1, -99])
async def test_negative_guild_ids_are_rejected(tmp_path: Path, guild_id: int) -> None:
    # Given: a caller supplies an impossible guild ID.
    path = policy_path(tmp_path)
    store = GuildPolicyStore(path)

    # When / Then: reads and writes reject it and no file is created.
    with pytest.raises(GuildPolicyLoadError):
        await store.get(guild_id)
    with pytest.raises(GuildPolicyLoadError):
        await store.set_enabled(guild_id, enabled=True)
    assert await store.allows(guild_id, 20) is False
    assert path.exists() is False


@pytest.mark.parametrize("channel_id", [-1, -99])
async def test_negative_channel_ids_are_rejected(
    tmp_path: Path, channel_id: int
) -> None:
    # Given: a caller supplies an impossible channel ID.
    path = policy_path(tmp_path)
    store = GuildPolicyStore(path)

    # When / Then: channel mutations reject it and no file is created.
    with pytest.raises(GuildPolicyLoadError):
        await store.update_channels(10, add={channel_id})
    with pytest.raises(GuildPolicyLoadError):
        await store.update_channels(10, remove={channel_id})
    assert path.exists() is False
