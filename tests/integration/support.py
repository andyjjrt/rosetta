"""Harness for full-stack tests: real Weftline, fake LLM, real MCP, fake Discord."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

from rosetta.answers import Answers
from rosetta.chat.cog import ChatCog
from rosetta.chat.pending import PendingStore
from rosetta.chat.weftline import WeftlineRuns
from rosetta.tools.runtime import McpRuntime
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
    make_mcp_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEFTLINE_IMAGE = "ghcr.io/lumewarp/weftline:0.1.1"
WEFTLINE_DIR = REPO_ROOT / "weftline"

BOT_ID = 999999999999999999
GUILD_ID = 123456789012345678
CHANNEL_ID = 234567890123456789
USER_ID = 345678901234567890
VOICE_CHANNEL_ID = 456789012345678901
PROBE_USER_BASE = 567890123456789000

# Fake secrets; the module never reads the repository .env.
FAKE_WEFTLINE_TOKEN = "t13-weftline-token-0123456789abcdef"
FAKE_MCP_TOKEN = "t13-mcp-token-0123456789abcdef0123456789abcdef"
FAKE_LLM_KEY = "t13-fake-llm-key"
FAKE_MODEL = "t13-fake-model"

# Ports used by the workstation's other services; never bind or connect these.
RESERVED_PORTS = frozenset({8787, 8000, 8001, 8002, 8003})

type Chunk = dict[str, Any]
type LLMHandler = Callable[[dict[str, Any], int], Awaitable[AsyncIterator[Chunk]]]


def free_port() -> int:
    """Pick a loopback port that is not one of the workstation's services."""
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port not in RESERVED_PORTS:
            return port
    raise RuntimeError("could not find a free loopback port")


def docker_skip_reason() -> str | None:
    """Return why the integration module cannot run, or None when it can."""
    if shutil.which("docker") is None:
        return "Docker CLI is not installed"
    try:
        info = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Docker is unavailable: {exc}"
    if info.returncode != 0:
        return "Docker daemon is unavailable"
    try:
        image = subprocess.run(
            ["docker", "image", "inspect", WEFTLINE_IMAGE],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not inspect {WEFTLINE_IMAGE}: {exc}"
    if image.returncode != 0:
        return f"{WEFTLINE_IMAGE} is not present; pull it first"
    return None


class _NoSignalServer(uvicorn.Server):
    """Uvicorn server that leaves process signal handling to pytest."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _content(text: str) -> Chunk:
    return {
        "choices": [
            {
                "index": 0,
                "delta": {"content": text},
                "finish_reason": None,
            }
        ]
    }


def _finish(reason: str) -> Chunk:
    return {
        "choices": [
            {
                "index": 0,
                "delta": {},
                "finish_reason": reason,
            }
        ]
    }


def text_reply(text: str) -> AsyncIterator[Chunk]:
    """One complete assistant text answer, with a proper finish."""

    async def stream() -> AsyncIterator[Chunk]:
        yield _content(text)
        yield _finish("stop")

    return stream()


def tool_call_reply(name: str, arguments: dict[str, Any]) -> AsyncIterator[Chunk]:
    """One tool call, then a proper tool_calls finish."""

    async def stream() -> AsyncIterator[Chunk]:
        yield {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(
                                        arguments, separators=(",", ":")
                                    ),
                                },
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ]
        }
        yield _finish("tool_calls")

    return stream()


def last_user_text(body: dict[str, Any]) -> str:
    for message in reversed(body.get("messages", [])):
        if message.get("role") == "user":
            content = message.get("content")
            return content if isinstance(content, str) else ""
    return ""


def has_tool_result(body: dict[str, Any]) -> bool:
    return any(message.get("role") == "tool" for message in body.get("messages", []))


def tool_result_texts(body: dict[str, Any]) -> list[str]:
    return [
        message.get("content", "")
        for message in body.get("messages", [])
        if message.get("role") == "tool"
    ]


class FakeLLM:
    """OpenAI-compatible streaming endpoint with a per-test script and request log."""

    def __init__(self, handler: LLMHandler) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
        self.url = ""
        self._condition = asyncio.Condition()
        self._gates: set[asyncio.Event] = set()
        self._next_index = 0
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._sock: socket.socket | None = None

    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self._sock = sock
        port = int(sock.getsockname()[1])
        app = Starlette(
            routes=[Route("/chat/completions", self._endpoint, methods=["POST"])]
        )
        config = uvicorn.Config(
            app,
            log_level="warning",
            access_log=False,
            log_config=None,
            lifespan="off",
        )
        self._server = _NoSignalServer(config)
        self._task = asyncio.create_task(
            self._server.serve([sock]), name="t13-fake-llm"
        )
        async with asyncio.timeout(5):
            while not self._server.started:
                await asyncio.sleep(0.01)
        self.url = f"http://127.0.0.1:{port}"

    async def _endpoint(self, request: Request) -> StreamingResponse:
        body = await request.json()
        index = self._next_index
        self._next_index += 1
        async with self._condition:
            self.requests.append(body)
            self._condition.notify_all()

        stream = await self.handler(body, index)

        async def events() -> AsyncIterator[str]:
            async for chunk in stream:
                yield f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    def held_reply(
        self,
        prefix: str,
        remainder: str,
        gate: asyncio.Event,
    ) -> AsyncIterator[Chunk]:
        """Stream ``prefix``, wait for the test's gate, then stream ``remainder``."""
        self._gates.add(gate)

        async def stream() -> AsyncIterator[Chunk]:
            if prefix:
                yield _content(prefix)
            await gate.wait()
            if remainder:
                yield _content(remainder)
            yield _finish("stop")

        return stream()

    async def wait_for_requests(self, count: int, timeout: float) -> None:
        async with self._condition:
            await asyncio.wait_for(
                self._condition.wait_for(lambda: len(self.requests) >= count),
                timeout,
            )

    async def aclose(self) -> None:
        for gate in list(self._gates):
            gate.set()
        self._gates.clear()

        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, 2)
            except TimeoutError:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            self._task = None
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None


class CoreProcess:
    """One real Weftline container on the host network, with unique name/volume."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        llm_url: str,
        mcp_url: str,
        token: str,
        mcp_token: str,
        skills_url: str,
    ) -> None:
        self.tmp_path = tmp_path
        self.llm_url = llm_url
        self.mcp_url = mcp_url
        self.token = token
        self.mcp_token = mcp_token
        self.skills_url = skills_url
        self.port = free_port()
        suffix = uuid.uuid4().hex[:12]
        self.name = f"rosetta-t13-{suffix}"
        self.volume = f"{self.name}-data"
        self.config_dir = tmp_path / "weftline"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/plugin/v1"

    def _prepare_config(self) -> None:
        shutil.copytree(WEFTLINE_DIR, self.config_dir)
        config_path = self.config_dir / "weftline.yaml"
        text = config_path.read_text(encoding="utf-8")
        old = "listen: 0.0.0.0:8787"
        assert text.count(old) == 1, "weftline.yaml must have one listen line"
        config_path.write_text(
            text.replace(old, f"listen: 127.0.0.1:{self.port}"),
            encoding="utf-8",
        )
        # The container runs as uid 10001; the config and prompt must be readable.
        os.chmod(self.tmp_path, 0o755)
        os.chmod(self.config_dir, 0o755)
        for path in self.config_dir.rglob("*"):
            if path.is_dir():
                os.chmod(path, 0o755)
            elif path.is_file():
                os.chmod(path, 0o644)

    async def start(self) -> None:
        self._prepare_config()
        command = [
            "docker",
            "run",
            "-d",
            "--name",
            self.name,
            "--network",
            "host",
            "-v",
            f"{self.config_dir}:/etc/weftline:ro",
            "-v",
            f"{self.volume}:/data",
            "-e",
            f"LLM_BASE_URL={self.llm_url}",
            "-e",
            f"LLM_API_KEY={FAKE_LLM_KEY}",
            "-e",
            f"LLM_DEFAULT_MODEL={FAKE_MODEL}",
            "-e",
            f"WEFTLINE_TOKEN={self.token}",
            "-e",
            f"MCP_BEARER_TOKEN={self.mcp_token}",
            "-e",
            f"ROSETTA_MCP_URL={self.mcp_url}",
            "-e",
            f"SKILLS_MCP_URL={self.skills_url}",
            WEFTLINE_IMAGE,
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"docker run failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        try:
            await self._wait_healthy()
        except BaseException:
            logs = self.logs()
            self.stop()
            raise AssertionError(f"Weftline did not become healthy.\n{logs}") from None

    async def _wait_healthy(self) -> None:
        url = f"http://127.0.0.1:{self.port}/healthz"
        async with httpx.AsyncClient() as client:
            async with asyncio.timeout(15):
                while True:
                    try:
                        response = await client.get(url, timeout=0.5)
                        if response.status_code == 200:
                            return
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)

    async def restart(self) -> None:
        result = subprocess.run(
            ["docker", "restart", self.name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"docker restart failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        await self._wait_healthy()

    def logs(self) -> str:
        result = subprocess.run(
            ["docker", "logs", self.name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        output = f"{result.stdout}\n{result.stderr}".strip()
        return output[-4000:]

    def stop(self) -> None:
        subprocess.run(
            ["docker", "rm", "-f", self.name],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        subprocess.run(
            ["docker", "volume", "rm", self.volume],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )


@dataclass
class Environment:
    tmp_path: Path
    llm: FakeLLM
    core: CoreProcess
    music: FakeMusicService
    mygo: FakeMygoService
    workspace: FakeWorkspaceFiles
    mcp_port: int
    mcp_token: str
    mcp_failures: list[Exception] = field(default_factory=list)
    guild: FakeGuildReader = field(default_factory=FakeGuildReader)
    mcp: McpRuntime | None = None

    async def start_mcp(self) -> None:
        if self.mcp is not None:
            return
        server = build_server(
            self.music, self.mygo, self.workspace, FakeImageViewer(), self.guild
        )  # type: ignore[arg-type]
        settings = make_mcp_settings(port=self.mcp_port, token=self.mcp_token)
        runtime = McpRuntime(server, settings, self.mcp_failures.append)
        self.mcp = runtime
        await runtime.start()

    async def aclose(self) -> None:
        self.core.stop()
        if self.mcp is not None:
            await self.mcp.aclose()
        await self.llm.aclose()


async def _start_skills(port: int) -> subprocess.Popen[bytes]:
    """Run the shipped skills server with the shipped skills."""
    process = subprocess.Popen(
        [sys.executable, str(WEFTLINE_DIR / "plugins" / "skills.py")],
        env={"SKILLS_PORT": str(port)},
        stderr=subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(10):
            while True:
                assert process.poll() is None, "the skills server stopped"
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.05)
                    continue
                writer.close()
                return process
    except BaseException:
        process.kill()
        process.wait()
        raise


@asynccontextmanager
async def environment(
    tmp_path: Path,
    handler: LLMHandler,
    *,
    start_mcp: bool = True,
) -> AsyncIterator[Environment]:
    llm = FakeLLM(handler)
    await llm.start()
    mcp_port = free_port()
    skills_port = free_port()
    music = FakeMusicService()
    mygo = FakeMygoService()
    core = CoreProcess(
        tmp_path,
        llm_url=llm.url,
        mcp_url=f"http://127.0.0.1:{mcp_port}/mcp/",
        token=FAKE_WEFTLINE_TOKEN,
        mcp_token=FAKE_MCP_TOKEN,
        skills_url=f"http://127.0.0.1:{skills_port}/mcp",
    )
    env = Environment(
        tmp_path=tmp_path,
        llm=llm,
        core=core,
        music=music,
        mygo=mygo,
        workspace=FakeWorkspaceFiles(),
        mcp_port=mcp_port,
        mcp_token=FAKE_MCP_TOKEN,
    )
    skills: subprocess.Popen[bytes] | None = None
    try:
        # Listening before Weftline starts, so its tool is there from the first run.
        skills = await _start_skills(skills_port)
        await core.start()
        if start_mcp:
            await env.start_mcp()
        yield env
    finally:
        await env.aclose()
        if skills is not None:
            skills.kill()
            skills.wait()


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeGuild:
    def __init__(self, guild_id: int) -> None:
        self.id = guild_id


class FakeVoiceChannel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id


class FakeVoiceState:
    def __init__(self, channel: FakeVoiceChannel) -> None:
        self.channel = channel


class FakeAuthor:
    def __init__(
        self,
        user_id: int,
        *,
        bot: bool = False,
        voice_channel_id: int | None = None,
    ) -> None:
        self.id = user_id
        self.bot = bot
        self.voice = (
            FakeVoiceState(FakeVoiceChannel(voice_channel_id))
            if voice_channel_id is not None
            else None
        )


class FakePreview:
    def __init__(self, preview_id: int, channel: FakeChannel) -> None:
        self.id = preview_id
        self.channel = channel
        self.edits: list[str] = []
        self.deleted = False
        self._condition = asyncio.Condition()

    async def edit(
        self,
        *,
        content: str,
        allowed_mentions: Any = None,
    ) -> None:
        self.edits.append(content)
        async with self._condition:
            self._condition.notify_all()

    async def delete(self) -> None:
        self.deleted = True

    async def wait_for(
        self,
        predicate: Callable[[FakePreview], bool],
        timeout: float,
    ) -> None:
        async with self._condition:
            await asyncio.wait_for(
                self._condition.wait_for(lambda: predicate(self)),
                timeout,
            )


class FakeChannel:
    def __init__(self, channel_id: int, guild: FakeGuild) -> None:
        self.id = channel_id
        self.guild = guild
        self.parent: Any = None
        self.sent: list[str] = []
        self.partial_messages: dict[int, FakePreview] = {}
        self._next_preview_id = 900000
        self.answers: dict[int, FakePreview] = {}

    async def typing(self) -> None:
        return None

    def next_preview_id(self) -> int:
        self._next_preview_id += 1
        return self._next_preview_id

    def get_partial_message(self, message_id: int) -> FakePreview:
        preview = self.partial_messages.get(message_id)
        if preview is None:
            preview = FakePreview(message_id, self)
            self.partial_messages[message_id] = preview
        return preview

    async def send(
        self,
        content: str = "",
        *,
        reference: Any = None,
        **_kwargs: Any,
    ) -> FakePreview:
        self.sent.append(content)
        preview = self.get_partial_message(self.next_preview_id())
        preview.edits.append(content)
        if reference is not None:
            assert reference.message_id not in self.answers, "answered twice"
            self.answers[reference.message_id] = preview
        return preview


class FakeMessage:
    def __init__(
        self,
        *,
        message_id: int,
        content: str,
        channel: FakeChannel,
        author: FakeAuthor,
    ) -> None:
        self.id = message_id
        self.content = content
        self.guild = channel.guild
        self.channel = channel
        self.author = author
        self.webhook_id: int | None = None
        self.reference: Any = None

    @property
    def preview(self) -> FakePreview | None:
        """The bot's answer, with its first text as the first edit."""
        return self.channel.answers.get(self.id)

    async def wait_for_preview(self, timeout: float = 10) -> FakePreview:
        async with asyncio.timeout(timeout):
            while self.preview is None:
                await asyncio.sleep(0.01)
        return self.preview


class FakeBot:
    def __init__(self) -> None:
        self.user = FakeUser(BOT_ID)
        self.channels: dict[int, FakeChannel] = {}

    async def is_owner(self, user: Any) -> bool:
        return user.id == USER_ID

    async def wait_until_ready(self) -> None:
        return None

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        channel = self.channels.get(channel_id)
        if channel is None:
            raise AssertionError(f"unexpected fetch_channel({channel_id})")
        return channel


class AllowAll:
    async def allows(self, guild_id: int, channel_id: int) -> bool:
        return True


class FatalRecorder:
    def __init__(self) -> None:
        self.exceptions: list[Exception] = []
        self.event = asyncio.Event()

    def __call__(self, exc: Exception) -> None:
        self.exceptions.append(exc)
        self.event.set()


class BotSession:
    """A ChatCog + WeftlineRuns pair sharing one fake Discord state."""

    def __init__(
        self,
        env: Environment,
        *,
        bot: FakeBot | None = None,
        channel: FakeChannel | None = None,
        pending_path: Path | None = None,
        token: str | None = None,
    ) -> None:
        self.env = env
        self.bot = bot or FakeBot()
        self.channel = channel or FakeChannel(CHANNEL_ID, FakeGuild(GUILD_ID))
        self.bot.channels.setdefault(self.channel.id, self.channel)
        self.pending_path = pending_path or (env.tmp_path / "pending-runs.json")
        self.token = token or FAKE_WEFTLINE_TOKEN
        self.fatal = FatalRecorder()
        self.cog: ChatCog | None = None
        self.runs: WeftlineRuns | None = None
        self._closed = False
        self._message_ids = itertools.count(10000)

    def new_message(
        self,
        text: str,
        *,
        user_id: int = USER_ID,
        voice_channel_id: int | None = None,
    ) -> FakeMessage:
        author = FakeAuthor(
            user_id,
            voice_channel_id=voice_channel_id,
        )
        return FakeMessage(
            message_id=next(self._message_ids),
            content=f"<@{BOT_ID}> {text}",
            channel=self.channel,
            author=author,
        )

    async def handle(self, message: FakeMessage) -> None:
        assert self.cog is not None
        await self.cog.on_message(message)  # type: ignore[arg-type]

    async def start(self) -> None:
        pending = PendingStore(self.pending_path)
        self.cog = ChatCog(self.bot, AllowAll(), Answers(pending), edit_interval=0.0)  # type: ignore[arg-type]
        self.runs = WeftlineRuns(
            self.env.core.ws_url,
            self.token,
            "rosetta-bot",
            pending,
            self.cog.on_recovered,
            self.fatal,
        )
        self.cog.attach(self.runs)
        await self.runs.start()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.cog is not None:
            await self.cog.aclose()
        if self.runs is not None:
            await self.runs.aclose()


@asynccontextmanager
async def bot_session(
    env: Environment,
    *,
    bot: FakeBot | None = None,
    channel: FakeChannel | None = None,
    pending_path: Path | None = None,
) -> AsyncIterator[BotSession]:
    session = BotSession(
        env,
        bot=bot,
        channel=channel,
        pending_path=pending_path,
    )
    try:
        await session.start()
        yield session
    finally:
        await session.close()


async def wait_for_tools(
    session: BotSession,
    *,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Send probe messages until the model is offered the bot's tools and the skills."""
    deadline = asyncio.get_running_loop().time() + timeout
    last_count = 0
    index = 0
    while asyncio.get_running_loop().time() < deadline:
        message = session.new_message(
            "probe tools",
            user_id=PROBE_USER_BASE + index,
        )
        await session.handle(message)
        tools = session.env.llm.requests[-1].get("tools") or []
        last_count = len(tools)
        if last_count == 18:
            return tools
        index += 1
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"MCP tools never appeared; the last LLM request had {last_count} tools"
    )


async def wait_for_pending_empty(path: Path, *, timeout: float = 10.0) -> None:
    """Wait until the bot has removed every pending record."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await PendingStore(path).all() == []:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"pending records were not removed from {path}")
