"""Uvicorn lifecycle wrapper for the embedded MCP HTTP server."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager

import anyio
import uvicorn
from mcp.server.fastmcp import FastMCP

from rosetta.config import McpSettings
from rosetta.tools.auth import build_app

logger = logging.getLogger(__name__)


class McpRuntimeError(RuntimeError):
    """Raised when the embedded MCP server cannot start or is misused."""


class _ManagedUvicornServer(uvicorn.Server):
    """Uvicorn server that leaves process signal handling to the host bot."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class McpRuntime:
    """Runs FastMCP inside Uvicorn on a pre-bound socket with bounded start/stop."""

    def __init__(
        self,
        server: FastMCP,
        settings: McpSettings,
        on_failure: Callable[[Exception], None],
        *,
        startup_timeout: float = 5.0,
        shutdown_timeout: float = 5.0,
        poll_interval: float = 0.01,
    ) -> None:
        self._mcp = server
        self._settings = settings
        self._on_failure = on_failure
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._poll_interval = poll_interval

        self._port: int = settings.PORT
        self._socket: socket.socket | None = None
        self._uvicorn: _ManagedUvicornServer | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._closing = False
        self._failure_reported = False

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> None:
        """Bind socket, start Uvicorn, and wait until requests are accepted."""
        if self._task is not None:
            raise McpRuntimeError("MCP runtime is already started.")

        self._closing = False
        self._running = False
        self._failure_reported = False

        sock = self._bind_socket()
        with ExitStack() as stack:
            stack.enter_context(closing(sock))
            app = build_app(self._mcp, self._settings)
            config = uvicorn.Config(
                app,
                host=self._settings.HOST,
                port=self._port,
                lifespan="on",
                log_config=None,
                access_log=False,
            )
            uv_server = _ManagedUvicornServer(config)
            self._socket = sock
            self._uvicorn = uv_server
            stack.pop_all()

        self._task = asyncio.create_task(
            self._serve(uv_server, sock), name="rosetta-mcp-server"
        )
        try:
            with anyio.fail_after(self._startup_timeout):
                while not uv_server.started:
                    if self._task.done():
                        await self._task
                        raise McpRuntimeError(
                            "MCP server exited before becoming ready."
                        )
                    if uv_server.should_exit:
                        raise McpRuntimeError("MCP server exited during startup.")
                    await anyio.sleep(self._poll_interval)
        except BaseException as exc:
            await self._cleanup_after_failed_start()
            if isinstance(exc, (McpRuntimeError, asyncio.CancelledError)):
                raise
            raise McpRuntimeError("MCP server failed to start.") from exc

        self._running = True
        logger.info(
            "MCP server listening on %s:%s%s",
            self._settings.HOST,
            self._port,
            self._settings.PATH,
        )

    async def aclose(self) -> None:
        """Idempotently stop the Uvicorn server and wait for its task to exit."""
        self._closing = True
        self._running = False

        task = self._task
        uv_server = self._uvicorn
        sock = self._socket
        self._task = None
        self._uvicorn = None
        self._socket = None

        if task is None:
            if sock is not None:
                sock.close()
            return

        if uv_server is not None:
            uv_server.should_exit = True

        try:
            with anyio.fail_after(self._shutdown_timeout, shield=True):
                await task
        except TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except Exception:
            logger.debug(
                "MCP server task exited with error during shutdown", exc_info=True
            )
        finally:
            if sock is not None:
                sock.close()

    async def _cleanup_after_failed_start(self) -> None:
        with anyio.CancelScope(shield=True):
            await self.aclose()

    async def _serve(
        self, uv_server: _ManagedUvicornServer, sock: socket.socket
    ) -> None:
        failure: Exception | None = None
        try:
            await uv_server.serve([sock])
        except SystemExit as exc:
            failure = McpRuntimeError("MCP server exited unexpectedly.")
            if not self._running:
                raise failure from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = exc
            if not self._running:
                raise
        else:
            if self._running and not self._closing:
                failure = McpRuntimeError("MCP server stopped unexpectedly.")

        if failure is not None and self._running and not self._closing:
            self._report_failure(failure)

    def _report_failure(self, exc: Exception) -> None:
        if self._failure_reported:
            return
        self._failure_reported = True
        self._running = False
        try:
            self._on_failure(exc)
        except Exception:
            logger.exception("Error inside MCP on_failure callback")

    def _bind_socket(self) -> socket.socket:
        family = socket.AF_INET6 if ":" in self._settings.HOST else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self._settings.HOST, self._settings.PORT))
        except OSError as exc:
            sock.close()
            raise McpRuntimeError(
                f"Could not bind MCP server to {self._settings.HOST}:{self._settings.PORT}."
            ) from exc
        self._port = int(sock.getsockname()[1])
        return sock
