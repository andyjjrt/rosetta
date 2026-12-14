"""Tests for RosettaBot assembly, lifecycle, rollback, fatal handling, and SIGTERM."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from pydantic import SecretStr

from rosetta.app import _CLOSE_TIMEOUTS, RosettaBot, run_bot
from rosetta.config import (
    BotSettings,
    DataSettings,
    GolalinkSettings,
    McpSettings,
    MusicSettings,
    MygoSettings,
    Settings,
    WeftlineSettings,
    WorkspaceSettings,
)
from rosetta.settings.cog import SettingsCog

REPO_ROOT = Path(__file__).resolve().parent.parent

_FAKE_BOT_TOKEN = "fake-discord-bot-token-do-not-leak"
_FAKE_WEFTLINE_TOKEN = "fake-weftline-token-0123456789abcdef"
_FAKE_GOLALINK_PASSWORD = "fake-golalink-password"
_FAKE_MCP_TOKEN = "fake-mcp-bearer-token-0123456789abcdef0123"


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        bot=BotSettings(_env_file=None, TOKEN=SecretStr(_FAKE_BOT_TOKEN), DEBUG=False),  # type: ignore[call-arg]
        weftline=WeftlineSettings(
            _env_file=None,  # type: ignore[call-arg]
            URL="ws://127.0.0.1:8787/plugin/v1",
            TOKEN=SecretStr(_FAKE_WEFTLINE_TOKEN),
            AGENT="rosetta-bot",
        ),
        golalink=GolalinkSettings(
            _env_file=None,  # type: ignore[call-arg]
            URLS=["http://127.0.0.1:2333"],
            PASSWORD=SecretStr(_FAKE_GOLALINK_PASSWORD),
        ),
        mcp=McpSettings(
            _env_file=None,  # type: ignore[call-arg]
            HOST="127.0.0.1",
            PORT=0,
            PATH="/mcp",
            BEARER_TOKEN=SecretStr(_FAKE_MCP_TOKEN),
            ALLOWED_HOSTS=["127.0.0.1", "localhost"],
        ),
        music=MusicSettings(_env_file=None, VOLUME=20),  # type: ignore[call-arg]
        mygo=MygoSettings(_env_file=None, DIR=tmp_path / "mygo"),  # type: ignore[call-arg]
        workspace=WorkspaceSettings(_env_file=None, FILES_TOKEN=None),  # type: ignore[call-arg]
        data=DataSettings(_env_file=None, DIR=tmp_path / "data"),  # type: ignore[call-arg]
    )


class _FakeService:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_start: Exception | None = None,
        fail_close: Exception | None = None,
        hang_close: bool = False,
    ) -> None:
        self.name = name
        self.events = events
        self.fail_start = fail_start
        self.fail_close = fail_close
        self.hang_close = hang_close
        self.close_count = 0

    async def start(self) -> None:
        self.events.append(f"start:{self.name}")
        if self.fail_start is not None:
            raise self.fail_start

    async def aclose(self) -> None:
        self.close_count += 1
        self.events.append(f"close:{self.name}")
        if self.hang_close:
            await asyncio.sleep(5)
        if self.fail_close is not None:
            raise self.fail_close


class _FakeChatCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        policies: Any,
        events: list[str],
        *,
        fail_close: Exception | None = None,
        hang_close: bool = False,
    ) -> None:
        self.bot = bot
        self.policies = policies
        self.events = events
        self.attached_runs: Any | None = None
        self.fail_close = fail_close
        self.hang_close = hang_close
        self.close_count = 0

    def attach(self, runs: Any) -> None:
        self.attached_runs = runs
        self.events.append("attach:chat_cog")

    async def on_recovered(self, _record: Any, _handle: Any) -> None:
        return None

    async def aclose(self) -> None:
        self.close_count += 1
        self.events.append("close:chat_cog")
        if self.hang_close:
            await asyncio.sleep(5)
        if self.fail_close is not None:
            raise self.fail_close


def _build_faked_bot(
    tmp_path: Path,
    events: list[str],
    *,
    fail_start_on: str | None = None,
    fail_close_on: str | None = None,
    hang_close_on: str | None = None,
    step_timeout: float = 0.05,
    capture_callbacks: dict[str, Any] | None = None,
) -> tuple[RosettaBot, dict[str, Any]]:
    instances: dict[str, Any] = {}

    def _mk_service(name: str) -> _FakeService:
        svc = _FakeService(
            name,
            events,
            fail_start=RuntimeError(f"{name} boom") if fail_start_on == name else None,
            fail_close=RuntimeError(f"{name} close boom")
            if fail_close_on == name
            else None,
            hang_close=(hang_close_on == name),
        )
        instances[name] = svc
        return svc

    def music_factory(bot: Any, settings: Any, volume: int) -> _FakeService:
        return _mk_service("music")

    def mygo_factory(bot: Any, directory: Path, answers: Any) -> _FakeService:
        svc = _mk_service("mygo")
        events.append("init:mygo")
        return svc

    def server_factory(music: Any, mygo: Any, workspace: Any, images: Any) -> object:
        events.append("build:server")
        return object()

    def mcp_factory(server: Any, settings: Any, on_failure: Any) -> _FakeService:
        if capture_callbacks is not None:
            capture_callbacks["mcp"] = on_failure
        return _mk_service("mcp")

    def weftline_factory(**kwargs: Any) -> _FakeService:
        if capture_callbacks is not None:
            capture_callbacks["weftline"] = kwargs["on_fatal"]
        return _mk_service("weftline")

    def chat_cog_factory(bot: Any, policies: Any, answers: Any) -> _FakeChatCog:
        cog = _FakeChatCog(
            bot,
            policies,
            events,
            fail_close=RuntimeError("chat close boom")
            if fail_close_on == "chat_cog"
            else None,
            hang_close=(hang_close_on == "chat_cog"),
        )
        instances["chat_cog"] = cog
        return cog

    def settings_cog_factory(bot: Any, policies: Any) -> SettingsCog:
        events.append("init:settings_cog")
        return SettingsCog(bot, policies)

    bot = RosettaBot(
        _make_settings(tmp_path),
        step_timeout=step_timeout,
        music_factory=music_factory,
        mygo_factory=mygo_factory,
        server_factory=server_factory,
        mcp_factory=mcp_factory,
        weftline_factory=weftline_factory,
        chat_cog_factory=chat_cog_factory,
        settings_cog_factory=settings_cog_factory,
    )
    return bot, instances


@pytest.mark.anyio
async def test_start_order_tree_commands_sync_once_and_no_prefix_commands(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    bot, instances = _build_faked_bot(tmp_path, events)

    await bot.setup_hook()

    assert events == [
        "start:music",
        "init:mygo",
        "build:server",
        "start:mcp",
        "attach:chat_cog",
        "start:weftline",
        "init:settings_cog",
    ]
    assert instances["chat_cog"].attached_runs is instances["weftline"]

    # Only /settings is in the command tree.
    cmd_names = [cmd.name for cmd in bot.tree.get_commands()]
    assert cmd_names == ["settings"]

    # Default allowed_mentions is none, no help command, message_content intent enabled.
    assert bot.intents.message_content is True
    assert bot.help_command is None
    assert bot.allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()

    # Sync runs only once across two on_ready calls.
    sync_calls = 0

    async def fake_sync() -> list[Any]:
        nonlocal sync_calls
        sync_calls += 1
        return []

    bot.tree.sync = fake_sync  # type: ignore[method-assign]
    await bot.on_ready()
    await bot.on_ready()
    assert sync_calls == 1

    # Mention or ! message does not raise CommandNotFound.
    fake_msg = SimpleNamespace(
        content="<@12345> hello", author=SimpleNamespace(bot=False)
    )
    await bot.process_commands(fake_msg)  # type: ignore[arg-type]

    # tree.on_error sends generic ephemeral message without raising.
    sent: list[tuple[str, bool]] = []

    class _FakeResponse:
        def is_done(self) -> bool:
            return False

        async def send_message(
            self, content: str, *, ephemeral: bool = False, **_: Any
        ) -> None:
            sent.append((content, ephemeral))

    fake_interaction = SimpleNamespace(
        command=SimpleNamespace(name="settings"),
        response=_FakeResponse(),
    )
    await bot._on_app_command_error(
        fake_interaction,  # type: ignore[arg-type]
        app_commands.AppCommandError("internal secret detail"),
    )
    assert len(sent) == 1
    assert sent[0][1] is True
    assert "internal secret detail" not in sent[0][0]

    await bot.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fail_step", "expected_closes"),
    [
        ("music", ["close:music"]),
        ("mcp", ["close:mcp", "close:mygo", "close:music"]),
        (
            "weftline",
            [
                "close:chat_cog",
                "close:weftline",
                "close:mcp",
                "close:mygo",
                "close:music",
            ],
        ),
    ],
)
async def test_setup_hook_rolls_back_in_reverse_order(
    tmp_path: Path,
    fail_step: str,
    expected_closes: list[str],
) -> None:
    events: list[str] = []
    bot, _ = _build_faked_bot(tmp_path, events, fail_start_on=fail_step)

    with pytest.raises(RuntimeError, match=f"{fail_step} boom"):
        await bot.setup_hook()

    close_events = [e for e in events if e.startswith("close:")]
    assert close_events == expected_closes
    await bot.close()


@pytest.mark.anyio
async def test_stop_order_tolerates_raising_and_hanging_steps_and_concurrent_close(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    bot, instances = _build_faked_bot(
        tmp_path,
        events,
        fail_close_on="weftline",
        hang_close_on="mcp",
        step_timeout=0.03,
    )
    await bot.setup_hook()
    events.clear()

    orig_super_close = commands.Bot.close

    async def tracked_discord_close(self: commands.Bot) -> None:
        events.append("close:discord")
        await orig_super_close(self)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(commands.Bot, "close", tracked_discord_close)
        # Concurrent close + second close must run cleanup exactly once.
        await asyncio.gather(bot.close(), bot.close())
        await bot.close()

    assert events == [
        "close:chat_cog",
        "close:weftline",
        "close:mcp",
        "close:mygo",
        "close:music",
        "close:discord",
    ]
    assert instances["music"].close_count == 1
    assert instances["chat_cog"].close_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["weftline", "mcp"])
async def test_fatal_callback_returns_exit_code_1_and_cleans_up(
    tmp_path: Path,
    source: str,
) -> None:
    events: list[str] = []
    callbacks: dict[str, Any] = {}
    bot, _ = _build_faked_bot(tmp_path, events, capture_callbacks=callbacks)
    stopped = asyncio.Event()

    async def fake_start(_token: str, *, reconnect: bool = True) -> None:
        await bot.setup_hook()
        # Fire fatal callback from a separate task, just like WeftlineRuns / McpRuntime.
        callbacks[source](RuntimeError(f"{source} died"))
        await stopped.wait()

    orig_close = bot.close

    async def tracked_close() -> None:
        await orig_close()
        stopped.set()

    bot.start = fake_start  # type: ignore[method-assign]
    bot.close = tracked_close  # type: ignore[method-assign]

    code = await run_bot(_make_settings(tmp_path), bot_factory=lambda _s: bot)
    assert code == 1
    assert "close:music" in events
    assert "close:mcp" in events
    assert "close:weftline" in events


@pytest.mark.anyio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: discord.LoginFailure("Improper token has been passed."),
        lambda: discord.PrivilegedIntentsRequired(shard_id=None),
    ],
)
async def test_login_and_intent_errors_exit_1_without_leaking_token(
    tmp_path: Path,
    exc_factory: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[str] = []
    bot, _ = _build_faked_bot(tmp_path, events)

    async def failing_start(_token: str, *, reconnect: bool = True) -> None:
        raise exc_factory()

    bot.start = failing_start  # type: ignore[method-assign]

    with caplog.at_level("ERROR"):
        code = await run_bot(_make_settings(tmp_path), bot_factory=lambda _s: bot)

    assert code == 1
    assert _FAKE_BOT_TOKEN not in caplog.text


def test_config_error_exits_2_without_traceback_or_secret(tmp_path: Path) -> None:
    bad_secret = "too-short-secret-value"
    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "WEFTLINE_TOKEN": bad_secret,
    }
    proc = subprocess.run(
        [sys.executable, "-m", "rosetta"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert bad_secret not in proc.stderr
    assert "BOT_TOKEN" in proc.stderr


def test_sigterm_exits_cleanly_with_code_0_in_subprocess(tmp_path: Path) -> None:
    ready_file = tmp_path / "ready.flag"
    driver = tmp_path / "run_sigterm_driver.py"
    driver.write_text(
        f"""
import asyncio
from pathlib import Path
from rosetta import __main__ as entry
from rosetta.app import RosettaBot

async def _fake_start(self, _token: str, *, reconnect: bool = True) -> None:
    await self._async_setup_hook()
    await self.setup_hook()
    ready = asyncio.Event()
    orig_close = self.close

    async def _close_and_release() -> None:
        await orig_close()
        ready.set()

    self.close = _close_and_release  # type: ignore[method-assign]
    Path({str(ready_file)!r}).write_text("READY", encoding="utf-8")
    await ready.wait()

RosettaBot.start = _fake_start  # type: ignore[method-assign]
raise SystemExit(entry.main())
""",
        encoding="utf-8",
    )

    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "BOT_TOKEN": _FAKE_BOT_TOKEN,
        "WEFTLINE_TOKEN": _FAKE_WEFTLINE_TOKEN,
        "GOLALINK_PASSWORD": _FAKE_GOLALINK_PASSWORD,
        "MCP_BEARER_TOKEN": _FAKE_MCP_TOKEN,
        "MCP_PORT": "0",
        # Nothing listens on port 1. The defaults could reach real local services.
        "WEFTLINE_URL": "ws://127.0.0.1:1/plugin/v1",
        "GOLALINK_URLS": '["http://127.0.0.1:1"]',
        "DATA_DIR": str(tmp_path / "data"),
        "MYGO_DIR": str(tmp_path / "mygo"),
    }
    log_file = tmp_path / "output.log"
    output = log_file.open("wb")
    proc = subprocess.Popen(
        [sys.executable, str(driver)],
        cwd=tmp_path,
        env=env,
        stdout=output,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists():
            if proc.poll() is not None:
                pytest.fail(
                    f"Exited early ({proc.returncode}):\n{log_file.read_text()}"
                )
            if time.monotonic() > deadline:
                pytest.fail(f"Did not become ready:\n{log_file.read_text()}")
            time.sleep(0.02)

        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=8)
        assert code == 0, log_file.read_text()
    finally:
        output.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.anyio
@pytest.mark.parametrize("stop_during", ["music", "mcp", "weftline"])
async def test_stop_during_start_closes_everything_and_starts_nothing_more(
    tmp_path: Path, stop_during: str
) -> None:
    events: list[str] = []
    bot, instances = _build_faked_bot(tmp_path, events)
    original = _FakeService.start

    async def start_and_stop(self: _FakeService) -> None:
        await original(self)
        if self.name == stop_during:
            await bot.close()

    async def fake_start(_token: str, *, reconnect: bool = True) -> None:
        await bot.setup_hook()

    bot.start = fake_start  # type: ignore[method-assign]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_FakeService, "start", start_and_stop)
        code = await run_bot(_make_settings(tmp_path), bot_factory=lambda _s: bot)

    assert code == 0
    assert [e for e in events if e.startswith("start:")][-1] == f"start:{stop_during}"
    assert all(service.close_count >= 1 for service in instances.values())


def test_close_timeouts_fit_into_the_docker_grace_period() -> None:
    assert sum(_CLOSE_TIMEOUTS.values()) <= 8


@pytest.mark.anyio
async def test_failed_command_sync_is_retried_at_the_next_ready(tmp_path: Path) -> None:
    bot, _ = _build_faked_bot(tmp_path, [])
    results: list[Exception | None] = [RuntimeError("rate limited"), None]
    calls = 0

    async def flaky_sync() -> list[Any]:
        nonlocal calls
        calls += 1
        error = results.pop(0)
        if error is not None:
            raise error
        return []

    bot.tree.sync = flaky_sync  # type: ignore[method-assign]
    for _ in range(3):
        await bot.on_ready()

    assert calls == 2
