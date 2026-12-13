"""Integration test against a real Golalink 1.1.2 Docker container."""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import lava_lyra
import pytest
from lava_lyra.exceptions import TrackLoadError

_GOLALINK_IMAGE = "ghcr.io/golalink-devs/golalink:1.1.2"
_GOLALINK_PASSWORD = "rosetta-integration-test-password"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "info"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    return probe.returncode == 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _MinimalBot:
    def __init__(self) -> None:
        self.user = SimpleNamespace(id=123456789012345678)

    async def wait_until_ready(self) -> None:
        return None

    def dispatch(self, _event: str, *_args: Any) -> None:
        return None

    def add_listener(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def remove_listener(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@pytest.mark.integration
@pytest.mark.anyio
async def test_golalink_connection_search_and_player_rest() -> None:
    if not _docker_available():
        pytest.skip("Docker is unavailable")

    port = _free_port()
    run = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "-p",
            f"127.0.0.1:{port}:2333",
            "-e",
            f"GOLALINK_PASSWORD={_GOLALINK_PASSWORD}",
            _GOLALINK_IMAGE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode != 0:
        pytest.skip(f"Could not start Golalink container: {run.stderr.strip()}")

    container_id = run.stdout.strip()
    node: lava_lyra.Node | None = None
    identifier = f"golalink-int-{port}"
    try:
        # A new container downloads yt-dlp before it listens, which can take a while.
        async with httpx.AsyncClient() as http:
            for _ in range(600):
                try:
                    resp = await http.get(
                        f"http://127.0.0.1:{port}/healthz", timeout=0.5
                    )
                    if resp.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail("Golalink container did not become healthy in time")

        bot = _MinimalBot()
        node = await lava_lyra.NodePool.create_node(
            bot=bot,  # type: ignore[arg-type]
            host="127.0.0.1",
            port=port,
            password=_GOLALINK_PASSWORD,
            identifier=identifier,
            fallback=True,
        )

        # Wait for op=ready to populate _session_id and _available.
        for _ in range(50):
            if node._available and node._session_id:
                break
            await asyncio.sleep(0.05)

        assert node._available is True
        assert node._session_id is not None

        # Player REST: PATCH volume/stop and DELETE player.
        guild_id = 987654321012345678
        endpoint = f"sessions/{node._session_id}/players"
        patch_resp = await node.send(
            method="PATCH",
            path=endpoint,
            guild_id=guild_id,
            data={"volume": 20},
        )
        assert isinstance(patch_resp, dict)
        assert patch_resp.get("volume") == 20

        await node.send(
            method="PATCH",
            path=endpoint,
            guild_id=guild_id,
            data={"encodedTrack": None},
        )
        await node.send(
            method="DELETE",
            path=endpoint,
            guild_id=guild_id,
        )

        # Search via real Golalink; skip (not fail) if YouTube itself refuses.
        try:
            results = await node.get_tracks("Rick Astley Never Gonna Give You Up")
        except TrackLoadError as exc:
            pytest.skip(f"YouTube search refused by upstream: {exc}")

        if not results:
            pytest.skip("YouTube search returned no results")
        assert len(results) >= 1
    finally:
        if node is not None:
            try:
                await node.disconnect()
            except Exception:
                lava_lyra.NodePool._nodes.pop(identifier, None)
        subprocess.run(
            ["docker", "rm", "-f", container_id],
            capture_output=True,
            text=True,
            check=False,
        )
