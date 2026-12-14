"""Tests for rosetta.config validation, defaults, immutability, and secret redaction."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from rosetta.config import ConfigError, load_settings

_CONFIG_PREFIXES = (
    "BOT_",
    "WEFTLINE_",
    "GOLALINK_",
    "MCP_",
    "MUSIC_",
    "MYGO_",
    "DATA_",
    "WORKSPACE_",
)

_VALID_BOT_TOKEN = "bot-secret-token-value-123456"
_VALID_WEFTLINE_TOKEN = "weftline-secret-token-0123456789"
_VALID_GOLALINK_PASSWORD = "golalink-secret-password"
_VALID_MCP_TOKEN = "mcp-bearer-secret-token-0123456789abcdef"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(_CONFIG_PREFIXES):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def valid_env(clean_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", _VALID_BOT_TOKEN)
    monkeypatch.setenv("WEFTLINE_TOKEN", _VALID_WEFTLINE_TOKEN)
    monkeypatch.setenv("GOLALINK_PASSWORD", _VALID_GOLALINK_PASSWORD)
    monkeypatch.setenv("MCP_BEARER_TOKEN", _VALID_MCP_TOKEN)


def test_load_settings_defaults_and_paths(valid_env: None) -> None:
    settings = load_settings(env_file=None)

    assert settings.bot.TOKEN.get_secret_value() == _VALID_BOT_TOKEN
    assert settings.bot.DEBUG is False

    assert settings.weftline.URL == "ws://127.0.0.1:8787/plugin/v1"
    assert settings.weftline.TOKEN.get_secret_value() == _VALID_WEFTLINE_TOKEN
    assert settings.weftline.AGENT == "rosetta-bot"

    assert settings.golalink.URLS == ["http://127.0.0.1:2333"]
    assert settings.golalink.PASSWORD.get_secret_value() == _VALID_GOLALINK_PASSWORD

    assert settings.mcp.HOST == "127.0.0.1"
    assert settings.mcp.PORT == 8004
    assert settings.mcp.PATH == "/mcp"
    assert settings.mcp.BEARER_TOKEN.get_secret_value() == _VALID_MCP_TOKEN
    assert settings.mcp.ALLOWED_HOSTS == ["127.0.0.1", "localhost"]

    assert settings.music.VOLUME == 20
    assert settings.mygo.DIR == Path("mygo-ave-video")
    assert settings.data.DIR == Path(".data/rosetta")
    assert settings.data.policies_path == Path(".data/rosetta/guild-policies.json")
    assert settings.data.pending_runs_path == Path(".data/rosetta/pending-runs.json")


def test_settings_are_frozen(valid_env: None) -> None:
    settings = load_settings(env_file=None)

    with pytest.raises(AttributeError):
        settings.bot = settings.bot  # type: ignore[misc]

    with pytest.raises(ValidationError):
        settings.bot.DEBUG = True  # type: ignore[misc]

    with pytest.raises(ValidationError):
        settings.music.VOLUME = 50  # type: ignore[misc]


def test_secrets_absent_from_repr(valid_env: None) -> None:
    settings = load_settings(env_file=None)
    rendered = repr(settings)

    for secret in (
        _VALID_BOT_TOKEN,
        _VALID_WEFTLINE_TOKEN,
        _VALID_GOLALINK_PASSWORD,
        _VALID_MCP_TOKEN,
    ):
        assert secret not in rendered


def test_missing_required_vars_all_reported(clean_env: None) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)

    message = str(exc_info.value)
    assert "BOT_TOKEN" in message
    assert "WEFTLINE_TOKEN" in message
    assert "GOLALINK_PASSWORD" in message
    assert "MCP_BEARER_TOKEN" in message


def test_config_error_never_leaks_supplied_values(
    valid_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_weftline_token = "short-secret-1"
    bad_mcp_token = "too-short-mcp-secret-xyz"
    bad_url = "https://secret-host.internal/path"
    bad_port = "not-a-port-secret-999"

    monkeypatch.setenv("WEFTLINE_TOKEN", bad_weftline_token)
    monkeypatch.setenv("MCP_BEARER_TOKEN", bad_mcp_token)
    monkeypatch.setenv("WEFTLINE_URL", bad_url)
    monkeypatch.setenv("MCP_PORT", bad_port)

    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)

    message = str(exc_info.value)
    assert "WEFTLINE_TOKEN" in message
    assert "MCP_BEARER_TOKEN" in message
    assert "WEFTLINE_URL" in message
    assert "MCP_PORT" in message

    for leaked in (bad_weftline_token, bad_mcp_token, bad_url, bad_port):
        assert leaked not in message


@pytest.mark.parametrize("token", ["", "   "])
def test_bot_token_non_empty(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setenv("BOT_TOKEN", token)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "BOT_TOKEN" in str(exc_info.value)


@pytest.mark.parametrize(
    "url",
    [
        "ws://127.0.0.1:8787/plugin/v1",
        "wss://weftline.example.com/plugin/v1",
    ],
)
def test_weftline_url_valid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("WEFTLINE_URL", url)
    settings = load_settings(env_file=None)
    assert settings.weftline.URL == url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8787/plugin/v1",
        "https://127.0.0.1:8787/plugin/v1",
        "ftp://127.0.0.1:8787/plugin/v1",
        "ws:///plugin/v1",
        "not-a-url",
    ],
)
def test_weftline_url_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("WEFTLINE_URL", url)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "WEFTLINE_URL" in str(exc_info.value)
    assert url not in str(exc_info.value)


@pytest.mark.parametrize("token", ["a" * 15, " " * 20, ""])
def test_weftline_token_too_short(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setenv("WEFTLINE_TOKEN", token)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "WEFTLINE_TOKEN" in str(exc_info.value)
    if token.strip():
        assert token not in str(exc_info.value)


def test_golalink_urls_valid_multiple(
    valid_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "GOLALINK_URLS",
        '["http://127.0.0.1:2333", "https://node2.example.com:2334"]',
    )
    settings = load_settings(env_file=None)
    assert settings.golalink.URLS == [
        "http://127.0.0.1:2333",
        "https://node2.example.com:2334",
    ]


@pytest.mark.parametrize(
    "raw_urls",
    [
        "[]",
        "not-json",
        '{"url": "http://127.0.0.1:2333"}',
        '["ws://127.0.0.1:2333"]',
        '["http://127.0.0.1"]',
        '["http://:2333"]',
        '["http://127.0.0.1:2333/"]',
        '["http://127.0.0.1:2333/v4"]',
        '["http://127.0.0.1:2333?foo=1"]',
        '["http://127.0.0.1:2333#frag"]',
        '["http://127.0.0.1:2333", "http://127.0.0.1:2333"]',
        '["http://LOCALHOST:2333", "http://localhost:2333"]',
    ],
)
def test_golalink_urls_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, raw_urls: str
) -> None:
    monkeypatch.setenv("GOLALINK_URLS", raw_urls)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "GOLALINK_URLS" in str(exc_info.value)
    assert raw_urls not in str(exc_info.value)


@pytest.mark.parametrize("password", ["", "   "])
def test_golalink_password_non_empty(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    monkeypatch.setenv("GOLALINK_PASSWORD", password)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "GOLALINK_PASSWORD" in str(exc_info.value)


@pytest.mark.parametrize("port", [0, 8004, 65535])
def test_mcp_port_valid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    monkeypatch.setenv("MCP_PORT", str(port))
    settings = load_settings(env_file=None)
    assert settings.mcp.PORT == port


@pytest.mark.parametrize("port", ["-1", "65536", "abc"])
def test_mcp_port_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    monkeypatch.setenv("MCP_PORT", port)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "MCP_PORT" in str(exc_info.value)


@pytest.mark.parametrize("path", ["/mcp", "/api/mcp"])
def test_mcp_path_valid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("MCP_PATH", path)
    settings = load_settings(env_file=None)
    assert settings.mcp.PATH == path


@pytest.mark.parametrize("path", ["", "/", "mcp", "//mcp", "/mcp/", "/m cp"])
def test_mcp_path_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("MCP_PATH", path)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "MCP_PATH" in str(exc_info.value)


@pytest.mark.parametrize("token", ["a" * 31, "   " + "a" * 31 + "   ", " " * 40])
def test_mcp_bearer_token_too_short(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setenv("MCP_BEARER_TOKEN", token)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "MCP_BEARER_TOKEN" in str(exc_info.value)
    if token.strip():
        assert token.strip() not in str(exc_info.value)


def test_mcp_bearer_token_exact_32_after_strip(
    valid_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_BEARER_TOKEN", "  " + "x" * 32 + "  ")
    settings = load_settings(env_file=None)
    assert settings.mcp.BEARER_TOKEN.get_secret_value() == "x" * 32


@pytest.mark.parametrize("raw_hosts", ["[]", '[""]', '["  "]', "not-json"])
def test_mcp_allowed_hosts_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, raw_hosts: str
) -> None:
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", raw_hosts)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "MCP_ALLOWED_HOSTS" in str(exc_info.value)


@pytest.mark.parametrize("volume", [0, 20, 1000])
def test_music_volume_valid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, volume: int
) -> None:
    monkeypatch.setenv("MUSIC_VOLUME", str(volume))
    settings = load_settings(env_file=None)
    assert settings.music.VOLUME == volume


@pytest.mark.parametrize("volume", ["-1", "1001", "loud"])
def test_music_volume_invalid(
    valid_env: None, monkeypatch: pytest.MonkeyPatch, volume: str
) -> None:
    monkeypatch.setenv("MUSIC_VOLUME", volume)
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    assert "MUSIC_VOLUME" in str(exc_info.value)


def test_load_settings_from_env_file_with_env_override(
    clean_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "\n".join(
            [
                f"BOT_TOKEN={_VALID_BOT_TOKEN}",
                f"WEFTLINE_TOKEN={_VALID_WEFTLINE_TOKEN}",
                f"GOLALINK_PASSWORD={_VALID_GOLALINK_PASSWORD}",
                f"MCP_BEARER_TOKEN={_VALID_MCP_TOKEN}",
                "MUSIC_VOLUME=35",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MUSIC_VOLUME", "55")

    settings = load_settings(env_file=env_file)
    assert settings.music.VOLUME == 55
    assert settings.bot.TOKEN.get_secret_value() == _VALID_BOT_TOKEN


def test_workspace_settings(valid_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = load_settings(env_file=None).workspace
    assert workspace.URL == "http://127.0.0.1:18001"
    assert workspace.FILES_TOKEN is None

    monkeypatch.setenv("WORKSPACE_URL", "ftp://workspace")
    with pytest.raises(ConfigError, match="WORKSPACE_URL: scheme must be http"):
        load_settings(env_file=None)
