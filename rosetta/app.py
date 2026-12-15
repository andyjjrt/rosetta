"""Bot assembly, startup/shutdown orchestration, and signal-aware runner."""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from rosetta.answers import Answers
from rosetta.chat.cog import ChatCog
from rosetta.chat.pending import PendingStore
from rosetta.chat.weftline import WeftlineRuns
from rosetta.config import Settings
from rosetta.guild import GuildReader
from rosetta.images import ImageViewer
from rosetta.music.service import MusicService
from rosetta.mygo.service import MygoService
from rosetta.settings.cog import SettingsCog
from rosetta.settings.policy import GuildPolicyStore
from rosetta.tools.runtime import McpRuntime
from rosetta.tools.server import build_server
from rosetta.workspace import WorkspaceFiles

logger = logging.getLogger(__name__)

# Docker kills the container 10 seconds after SIGTERM, so these add up to 7.5.
# Music gets the most: it has to leave voice while Discord is still connected.
_CLOSE_TIMEOUTS = {
    "chat_cog": 1.0,
    "weftline": 1.0,
    "mcp": 1.0,
    "mygo": 1.0,
    "music": 2.0,
    "discord": 1.5,
}
_GENERIC_COMMAND_ERROR = "Something went wrong. Please try again later."


class _Stopping(Exception):
    """The bot was asked to stop while it was still starting."""


class RosettaBot(commands.Bot):
    """Discord bot wiring music, MyGO, MCP tools, Weftline chat, and /settings."""

    def __init__(
        self,
        settings: Settings,
        *,
        step_timeout: float | None = None,
        music_factory: Callable[..., Any] = MusicService,
        mygo_factory: Callable[..., Any] = MygoService,
        server_factory: Callable[..., Any] = build_server,
        mcp_factory: Callable[..., Any] = McpRuntime,
        policy_factory: Callable[..., Any] = GuildPolicyStore,
        pending_factory: Callable[..., Any] = PendingStore,
        weftline_factory: Callable[..., Any] = WeftlineRuns,
        chat_cog_factory: Callable[..., Any] = ChatCog,
        settings_cog_factory: Callable[..., Any] = SettingsCog,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True

        super().__init__(
            command_prefix=lambda _bot, _message: (),
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(
                type=discord.ActivityType.listening,
                name="@mention me",
            ),
        )

        self.settings = settings
        self.exit_code: int = 0

        self._step_timeout = step_timeout
        self._music_factory = music_factory
        self._mygo_factory = mygo_factory
        self._server_factory = server_factory
        self._mcp_factory = mcp_factory
        self._policy_factory = policy_factory
        self._pending_factory = pending_factory
        self._weftline_factory = weftline_factory
        self._chat_cog_factory = chat_cog_factory
        self._settings_cog_factory = settings_cog_factory

        # In start order; closed in reverse.
        self._components: list[tuple[str, Any]] = []
        self._synced = False
        self._close_lock = asyncio.Lock()
        self._closing = False
        self._closed = False
        self._fatal_task: asyncio.Task[None] | None = None

        self.tree.on_error = self._on_app_command_error  # type: ignore[assignment]

    async def process_commands(self, message: discord.Message, /) -> None:
        """Disable prefix/mention command parsing; only /settings is a command."""
        return None

    @property
    def is_closing(self) -> bool:
        return self._closing

    async def setup_hook(self) -> None:
        """Start services in dependency order, rolling back on any failure."""
        try:
            await self._start_components()
        except BaseException:
            await self._close_components()
            raise

    async def _start_components(self) -> None:
        music = self._music_factory(
            self,
            self.settings.golalink,
            self.settings.music.VOLUME,
        )
        self._register("music", music)
        await self._start(music.start, "music", music)

        # Shared, so that files from the tools land on the answer of the chat cog.
        pending = self._pending_factory(self.settings.data.pending_runs_path)
        answers = Answers(pending)
        mygo = self._mygo_factory(self, self.settings.mygo.DIR, answers)
        self._register("mygo", mygo)

        mcp = self._mcp_factory(
            self._server_factory(
                music,
                mygo,
                WorkspaceFiles(self, self.settings.workspace, answers),
                ImageViewer(self),
                GuildReader(self),
            ),
            self.settings.mcp,
            self._on_fatal_mcp,
        )
        self._register("mcp", mcp)
        await self._start(mcp.start, "mcp", mcp)

        policies = self._policy_factory(self.settings.data.policies_path)
        chat_cog = self._chat_cog_factory(self, policies, answers)
        weftline = self._weftline_factory(
            url=self.settings.weftline.URL,
            token=self.settings.weftline.TOKEN.get_secret_value(),
            agent=self.settings.weftline.AGENT,
            pending=pending,
            on_recovered=chat_cog.on_recovered,
            on_fatal=self._on_fatal_weftline,
        )
        chat_cog.attach(weftline)
        # The cog can get recovered answers as soon as Weftline connects, so it must
        # be registered by then. Being last, it is also closed before Weftline.
        self._register("weftline", weftline)
        self._register("chat_cog", chat_cog)
        await self._start(weftline.start, "weftline", weftline)
        await self.add_cog(chat_cog)
        await self.add_cog(self._settings_cog_factory(self, policies))

    def _register(self, name: str, component: Any) -> None:
        """Remember a component before it starts, so a stop during start closes it."""
        self._components.append((name, component))

    async def _start(
        self, start: Callable[[], Awaitable[None]], name: str, component: Any
    ) -> None:
        await start()
        if self._closing:
            # close() may have run before start() had created everything.
            await self._close_step(name, component.aclose)
            raise _Stopping

    async def on_ready(self) -> None:
        if not self._synced:
            self._synced = True
            try:
                await self.tree.sync()
            except Exception:
                # Try again at the next on_ready.
                self._synced = False
                logger.warning("Failed to sync application commands", exc_info=True)
        logger.info("Bot is ready as %s", self.user)

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        command_name = (
            interaction.command.name if interaction.command is not None else "unknown"
        )
        logger.error("App command /%s failed", command_name, exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    _GENERIC_COMMAND_ERROR,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.response.send_message(
                    _GENERIC_COMMAND_ERROR,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.DiscordException:
            logger.debug(
                "Could not send error response for /%s", command_name, exc_info=True
            )

    def _on_fatal_weftline(self, exc: Exception) -> None:
        self._trigger_fatal("Weftline", exc)

    def _on_fatal_mcp(self, exc: Exception) -> None:
        self._trigger_fatal("MCP", exc)

    def _trigger_fatal(self, source: str, exc: Exception) -> None:
        self.exit_code = 1
        logger.error("Fatal %s error; initiating shutdown: %s", source, exc)
        if self._closed or self._fatal_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._fatal_task = loop.create_task(self.close(), name="rosetta-fatal-shutdown")

    async def _close_components(self) -> None:
        while self._components:
            name, component = self._components.pop()
            await self._close_step(name, component.aclose)

    async def _close_step(
        self, name: str, closer: Callable[[], Awaitable[None]]
    ) -> None:
        timeout = self._step_timeout
        if timeout is None:
            timeout = _CLOSE_TIMEOUTS[name]
        try:
            await asyncio.wait_for(closer(), timeout=timeout)
        except TimeoutError:
            logger.warning("Timed out closing %s after %.1fs", name, timeout)
        except Exception:
            logger.warning("Error closing %s", name, exc_info=True)

    async def close(self) -> None:
        """Stop all subsystems in order, then close Discord. Safe to call concurrently."""
        self._closing = True
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True

            await self._close_components()
            await self._close_step("discord", super().close)


async def run_bot(
    settings: Settings,
    *,
    bot_factory: Callable[[Settings], RosettaBot] = RosettaBot,
) -> int:
    """Run the bot with SIGTERM/SIGINT handling and return the process exit code."""
    bot = bot_factory(settings)
    loop = asyncio.get_running_loop()
    signal_tasks: set[asyncio.Task[None]] = set()
    installed_signals: list[signal.Signals] = []

    def _handle_signal(sig: signal.Signals) -> None:
        logger.info("Received %s; shutting down cleanly", sig.name)
        task = loop.create_task(bot.close(), name=f"rosetta-signal-{sig.name}")
        signal_tasks.add(task)
        task.add_done_callback(signal_tasks.discard)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle_signal, sig)
            installed_signals.append(sig)
        except (NotImplementedError, ValueError):
            pass

    try:
        try:
            await bot.start(settings.bot.TOKEN.get_secret_value())
        except discord.LoginFailure:
            logger.error("Discord login failed: check BOT_TOKEN.")
            bot.exit_code = 1
        except discord.PrivilegedIntentsRequired:
            logger.error(
                "Discord requires the Message Content privileged intent to be enabled."
            )
            bot.exit_code = 1
        except asyncio.CancelledError:
            pass
        except Exception:
            if bot.is_closing:
                # Stopping in the middle of the start makes the start fail.
                logger.debug("Start interrupted by shutdown", exc_info=True)
            else:
                logger.exception("Bot stopped due to an unexpected error")
                bot.exit_code = 1
    finally:
        await bot.close()
        if bot._fatal_task is not None and not bot._fatal_task.done():
            await asyncio.gather(bot._fatal_task, return_exceptions=True)
        if signal_tasks:
            await asyncio.gather(*list(signal_tasks), return_exceptions=True)
        for sig in installed_signals:
            loop.remove_signal_handler(sig)

    return bot.exit_code


def run(
    settings: Settings,
    *,
    bot_factory: Callable[[Settings], RosettaBot] = RosettaBot,
) -> int:
    """Synchronous entry point running the bot event loop."""
    return asyncio.run(run_bot(settings, bot_factory=bot_factory))
