"""Guild policy storage for the assistant's allowed channels."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal

import anyio
from pydantic import AfterValidator, BaseModel, ConfigDict, StrictBool, ValidationError

logger = logging.getLogger(__name__)

_POLICY_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class GuildPolicyLoadError(Exception):
    """The policy file exists but cannot be read or validated."""

    path: Path
    reason: str

    def __str__(self) -> str:
        return f"failed to load guild policy {self.path}: {self.reason}"


@dataclass(frozen=True, slots=True)
class GuildPolicy:
    enabled: bool
    channel_ids: frozenset[int]


def _parse_snowflake(value: str) -> str:
    if value.isascii() and value.isdigit():
        return value
    msg = "Discord snowflakes must be decimal strings"
    raise ValueError(msg)


type _SnowflakeString = Annotated[str, AfterValidator(_parse_snowflake)]


class _PolicyModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class _StoredGuildPolicy(_PolicyModel):
    enabled: StrictBool
    channel_ids: tuple[_SnowflakeString, ...]


class _PolicyFile(_PolicyModel):
    version: Literal[1]
    guilds: dict[_SnowflakeString, _StoredGuildPolicy]


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class GuildPolicyStore:
    """Read and update the guild policy file under one lock."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = anyio.Lock()

    async def allows(self, guild_id: int, channel_id: int) -> bool:
        """Return whether the channel may invoke the assistant; never raise."""
        try:
            policy = await self.get(guild_id)
        except GuildPolicyLoadError:
            logger.warning(
                "Guild policy could not be loaded; denying the request",
                exc_info=True,
            )
            return False
        except Exception:
            logger.exception("Unexpected guild policy error; denying the request")
            return False
        return policy.enabled and channel_id in policy.channel_ids

    async def get(self, guild_id: int) -> GuildPolicy:
        self._assert_id(guild_id)
        async with self._lock:
            policy_file = await self._load_off_thread()
            return _policy_for(policy_file, guild_id)

    async def set_enabled(self, guild_id: int, *, enabled: bool) -> None:
        self._assert_id(guild_id)
        async with self._lock:
            policy_file = await self._load_off_thread()
            current = _policy_for(policy_file, guild_id)
            updated = GuildPolicy(enabled=enabled, channel_ids=current.channel_ids)
            await self._write_off_thread(_with_policy(policy_file, guild_id, updated))

    async def add_channel(self, guild_id: int, channel_id: int) -> None:
        self._assert_id(guild_id)
        self._assert_id(channel_id)
        async with self._lock:
            policy_file = await self._load_off_thread()
            current = _policy_for(policy_file, guild_id)
            updated = GuildPolicy(
                enabled=current.enabled,
                channel_ids=current.channel_ids | frozenset({channel_id}),
            )
            await self._write_off_thread(_with_policy(policy_file, guild_id, updated))

    async def remove_channel(self, guild_id: int, channel_id: int) -> None:
        self._assert_id(guild_id)
        self._assert_id(channel_id)
        async with self._lock:
            policy_file = await self._load_off_thread()
            current = _policy_for(policy_file, guild_id)
            updated = GuildPolicy(
                enabled=current.enabled,
                channel_ids=current.channel_ids - frozenset({channel_id}),
            )
            await self._write_off_thread(_with_policy(policy_file, guild_id, updated))

    async def _load_off_thread(self) -> _PolicyFile:
        return await anyio.to_thread.run_sync(self._load)

    async def _write_off_thread(self, policy_file: _PolicyFile) -> None:
        await anyio.to_thread.run_sync(self._write, policy_file)

    def _load(self) -> _PolicyFile:
        try:
            text = _read_text(self._path)
        except FileNotFoundError:
            return _PolicyFile(version=_POLICY_VERSION, guilds={})
        except (OSError, UnicodeDecodeError) as error:
            raise GuildPolicyLoadError(self._path, str(error)) from error
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise GuildPolicyLoadError(self._path, str(error)) from error
        try:
            return _PolicyFile.model_validate(raw)
        except ValidationError as error:
            raise GuildPolicyLoadError(self._path, str(error)) from error

    def _write(self, policy_file: _PolicyFile) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(_encode(policy_file))
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, self._path)
        except OSError:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            raise

    def _assert_id(self, value: int) -> None:
        if value < 0:
            raise GuildPolicyLoadError(
                self._path, "Discord IDs must be non-negative integers"
            )


def _policy_for(policy_file: _PolicyFile, guild_id: int) -> GuildPolicy:
    stored = policy_file.guilds.get(str(guild_id))
    if stored is None:
        return GuildPolicy(enabled=False, channel_ids=frozenset())
    return GuildPolicy(
        enabled=stored.enabled,
        channel_ids=frozenset(int(channel_id) for channel_id in stored.channel_ids),
    )


def _with_policy(
    policy_file: _PolicyFile, guild_id: int, policy: GuildPolicy
) -> _PolicyFile:
    guilds = dict(policy_file.guilds)
    guilds[str(guild_id)] = _StoredGuildPolicy(
        enabled=policy.enabled,
        channel_ids=tuple(
            sorted((str(channel_id) for channel_id in policy.channel_ids), key=int)
        ),
    )
    return _PolicyFile(version=_POLICY_VERSION, guilds=guilds)


def _encode(policy_file: _PolicyFile) -> str:
    guilds = {
        guild_id: {
            "enabled": stored.enabled,
            "channel_ids": sorted(stored.channel_ids, key=int),
        }
        for guild_id, stored in sorted(
            policy_file.guilds.items(), key=lambda item: int(item[0])
        )
    }
    return json.dumps(
        {"version": _POLICY_VERSION, "guilds": guilds},
        separators=(",", ":"),
    )


__all__ = ("GuildPolicy", "GuildPolicyLoadError", "GuildPolicyStore")
