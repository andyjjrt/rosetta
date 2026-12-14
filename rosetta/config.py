"""Application configuration loaded on demand from environment and .env files."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic_settings.exceptions import SettingsError


class ConfigError(Exception):
    """Raised when one or more configuration settings are missing or invalid."""


def _base_config(prefix: str) -> SettingsConfigDict:
    return SettingsConfigDict(
        env_prefix=prefix,
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )


class BotSettings(BaseSettings):
    model_config = _base_config("BOT_")

    TOKEN: SecretStr
    DEBUG: bool = False

    @field_validator("TOKEN")
    @classmethod
    def _validate_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return SecretStr(value.get_secret_value().strip())


class WeftlineSettings(BaseSettings):
    model_config = _base_config("WEFTLINE_")

    URL: str = "ws://127.0.0.1:8787/plugin/v1"
    TOKEN: SecretStr
    AGENT: str = "rosetta-bot"

    @field_validator("URL")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"ws", "wss"}:
            raise ValueError("scheme must be ws or wss")
        if not parsed.hostname:
            raise ValueError("must include a host")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("must have a valid port") from exc
        return value

    @field_validator("TOKEN")
    @classmethod
    def _validate_token(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().strip()) < 16:
            raise ValueError("must be at least 16 characters")
        return SecretStr(value.get_secret_value().strip())

    @field_validator("AGENT")
    @classmethod
    def _validate_agent(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


class GolalinkSettings(BaseSettings):
    model_config = _base_config("GOLALINK_")

    URLS: list[str] = Field(default_factory=lambda: ["http://127.0.0.1:2333"])
    PASSWORD: SecretStr

    @field_validator("URLS")
    @classmethod
    def _validate_urls(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("must contain at least one URL")
        seen: set[str] = set()
        for url in value:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"}:
                raise ValueError("each URL scheme must be http or https")
            if not parsed.hostname:
                raise ValueError("each URL must include a host")
            try:
                port = parsed.port
            except ValueError as exc:
                raise ValueError("each URL must include a valid port") from exc
            if port is None or not (1 <= port <= 65535):
                raise ValueError("each URL must include an explicit port")
            if parsed.path or parsed.query or parsed.fragment:
                raise ValueError("each URL must not include a path, query, or fragment")
            normalized = f"{parsed.scheme.lower()}://{parsed.hostname.lower()}:{port}"
            if normalized in seen:
                raise ValueError("must not contain duplicate URLs")
            seen.add(normalized)
        return value

    @field_validator("PASSWORD")
    @classmethod
    def _validate_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be empty")
        return SecretStr(value.get_secret_value().strip())


class McpSettings(BaseSettings):
    model_config = _base_config("MCP_")

    HOST: str = "127.0.0.1"
    PORT: int = Field(default=8004, ge=0, le=65535)
    PATH: str = "/mcp"
    BEARER_TOKEN: SecretStr
    ALLOWED_HOSTS: list[str] = Field(default_factory=lambda: ["127.0.0.1", "localhost"])

    @field_validator("HOST")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @field_validator("PATH")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//"):
            raise ValueError("must start with exactly one '/'")
        if value == "/" or value.endswith("/"):
            raise ValueError("must not be '/' or end with '/'")
        if any(ch.isspace() for ch in value):
            raise ValueError("must not contain whitespace")
        return value

    @field_validator("BEARER_TOKEN")
    @classmethod
    def _validate_bearer_token(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().strip()) < 32:
            raise ValueError("must be at least 32 characters")
        return SecretStr(value.get_secret_value().strip())

    @field_validator("ALLOWED_HOSTS")
    @classmethod
    def _validate_allowed_hosts(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("must not be empty")
        if any(not host.strip() for host in value):
            raise ValueError("must not contain empty host entries")
        return value


class MusicSettings(BaseSettings):
    model_config = _base_config("MUSIC_")

    VOLUME: int = Field(default=20, ge=0, le=1000)


class MygoSettings(BaseSettings):
    model_config = _base_config("MYGO_")

    DIR: Path = Path("mygo-ave-video")


class WorkspaceSettings(BaseSettings):
    model_config = _base_config("WORKSPACE_")

    URL: str = "http://127.0.0.1:18001"
    # Without it, the bot cannot post files from the workspace.
    FILES_TOKEN: SecretStr | None = None

    @field_validator("URL")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("scheme must be http or https")
        if not parsed.hostname:
            raise ValueError("must include a host")
        if parsed.query or parsed.fragment:
            raise ValueError("must not include a query or fragment")
        return value.rstrip("/")

    @field_validator("FILES_TOKEN")
    @classmethod
    def _validate_files_token(cls, value: SecretStr | None) -> SecretStr | None:
        token = value.get_secret_value().strip() if value is not None else ""
        return SecretStr(token) if token else None


class DataSettings(BaseSettings):
    model_config = _base_config("DATA_")

    DIR: Path = Path(".data/rosetta")

    @property
    def policies_path(self) -> Path:
        return self.DIR / "guild-policies.json"

    @property
    def pending_runs_path(self) -> Path:
        return self.DIR / "pending-runs.json"


@dataclass(frozen=True)
class Settings:
    bot: BotSettings
    weftline: WeftlineSettings
    golalink: GolalinkSettings
    mcp: McpSettings
    music: MusicSettings
    mygo: MygoSettings
    workspace: WorkspaceSettings
    data: DataSettings


_SETTINGS_FIELD_RE = re.compile(r'for field "([^"]+)"')


def _safe_error_reason(err: dict[str, Any]) -> str:
    err_type = err.get("type", "")
    ctx = err.get("ctx") or {}
    if err_type == "missing":
        return "is required"
    if err_type == "value_error":
        msg = str(err.get("msg", "invalid value"))
        return msg.removeprefix("Value error, ")
    if err_type == "int_parsing":
        return "must be a valid integer"
    if err_type == "bool_parsing":
        return "must be a valid boolean"
    if err_type == "greater_than_equal" and "ge" in ctx:
        return f"must be greater than or equal to {ctx['ge']}"
    if err_type == "less_than_equal" and "le" in ctx:
        return f"must be less than or equal to {ctx['le']}"
    if err_type in {"list_type", "json_invalid"}:
        return "must be a valid JSON list"
    if err_type == "string_type":
        return "must be a string"
    return "invalid value"


def _load_section[T: BaseSettings](
    cls: type[T],
    env_file: str | Path | None,
    errors: list[tuple[str, str]],
) -> T | None:
    prefix = str(cls.model_config.get("env_prefix", ""))
    try:
        return cls(_env_file=env_file)  # type: ignore[call-arg]
    except ValidationError as exc:
        for err in exc.errors():
            loc = err.get("loc", ())
            field_name = str(loc[0]) if loc else "UNKNOWN"
            env_var = f"{prefix}{field_name}"
            errors.append((env_var, _safe_error_reason(err)))
    except SettingsError as exc:
        match = _SETTINGS_FIELD_RE.search(str(exc))
        field_name = match.group(1) if match else "UNKNOWN"
        env_var = f"{prefix}{field_name}"
        errors.append((env_var, "must be a valid JSON value"))
    return None


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load and validate all settings sections, raising ConfigError on any failure."""
    errors: list[tuple[str, str]] = []
    bot = _load_section(BotSettings, env_file, errors)
    weftline = _load_section(WeftlineSettings, env_file, errors)
    golalink = _load_section(GolalinkSettings, env_file, errors)
    mcp = _load_section(McpSettings, env_file, errors)
    music = _load_section(MusicSettings, env_file, errors)
    mygo = _load_section(MygoSettings, env_file, errors)
    workspace = _load_section(WorkspaceSettings, env_file, errors)
    data = _load_section(DataSettings, env_file, errors)

    if errors:
        lines = [f"- {var}: {reason}" for var, reason in errors]
        raise ConfigError("Invalid configuration:\n" + "\n".join(lines))

    assert (
        bot is not None
        and weftline is not None
        and golalink is not None
        and mcp is not None
        and music is not None
        and mygo is not None
        and workspace is not None
        and data is not None
    )
    return Settings(
        bot=bot,
        weftline=weftline,
        golalink=golalink,
        mcp=mcp,
        music=music,
        mygo=mygo,
        workspace=workspace,
        data=data,
    )
