"""Real HTTP tests on port 0 for Host validation, bearer auth, and /mcp vs /mcp/."""

from __future__ import annotations

import httpx
import pytest

from rosetta.tools.runtime import McpRuntime
from rosetta.tools.server import build_server
from tests.tools.fakes import (
    FAKE_TOKEN,
    FakeGuildReader,
    FakeImageViewer,
    FakeMusicService,
    FakeMygoService,
    FakeWorkspaceFiles,
    make_mcp_settings,
)

_MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "Authorization": f"Bearer {FAKE_TOKEN}",
}

_LIST_TOOLS_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/list",
    "params": {},
}

_CALL_SEARCH_BODY = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {
        "name": "music_search",
        "arguments": {"keyword": "haruhikage", "limit": 3},
    },
}


@pytest.mark.anyio
async def test_auth_host_and_both_mcp_paths_over_real_http() -> None:
    music = FakeMusicService()
    mygo = FakeMygoService()
    server = build_server(
        music, mygo, FakeWorkspaceFiles(), FakeImageViewer(), FakeGuildReader()
    )  # type: ignore[arg-type]
    settings = make_mcp_settings(
        port=0,
        path="/mcp",
        allowed_hosts=["127.0.0.1", "localhost", "rosetta"],
    )
    failures: list[Exception] = []
    runtime = McpRuntime(server, settings, failures.append)
    await runtime.start()

    try:
        base = f"http://127.0.0.1:{runtime.port}"
        async with httpx.AsyncClient(follow_redirects=False) as client:
            # 1. Missing Authorization -> 401 with WWW-Authenticate
            r = await client.post(f"{base}/mcp", json=_LIST_TOOLS_BODY)
            assert r.status_code == 401
            assert r.headers.get("www-authenticate") == "Bearer"

            # 2. Wrong bearer token -> 401
            r = await client.post(
                f"{base}/mcp",
                json=_LIST_TOOLS_BODY,
                headers={
                    "Authorization": "Bearer wrong-token-012345678901234567890123"
                },
            )
            assert r.status_code == 401
            assert r.headers.get("www-authenticate") == "Bearer"

            # 3. Non-Bearer scheme -> 401
            for bad_auth in (
                f"Basic {FAKE_TOKEN}",
                f"Token {FAKE_TOKEN}",
                f"Bearer {FAKE_TOKEN} extra",
                "Bearer",
            ):
                r = await client.post(
                    f"{base}/mcp",
                    json=_LIST_TOOLS_BODY,
                    headers={"Authorization": bad_auth},
                )
                assert r.status_code == 401
                assert r.headers.get("www-authenticate") == "Bearer"

            # 4. Duplicate Authorization headers -> 401
            r = await client.post(
                f"{base}/mcp",
                json=_LIST_TOOLS_BODY,
                headers=[
                    ("Authorization", f"Bearer {FAKE_TOKEN}"),
                    ("Authorization", f"Bearer {FAKE_TOKEN}"),
                ],
            )
            assert r.status_code == 401
            assert r.headers.get("www-authenticate") == "Bearer"

            # 5. Auth applies to every path and method (even non-MCP paths)
            r = await client.get(f"{base}/not-a-route")
            assert r.status_code == 401
            r = await client.get(
                f"{base}/not-a-route",
                headers={"Authorization": f"Bearer {FAKE_TOKEN}"},
            )
            assert r.status_code == 404

            # 6. Unlisted Host refused with 400 even with valid token
            r = await client.post(
                f"{base}/mcp",
                json=_LIST_TOOLS_BODY,
                headers={**_MCP_HEADERS, "Host": "evil.example:8004"},
            )
            assert r.status_code == 400

            # 7. Host: rosetta:8004 accepted (port ignored, FastMCP DNS check disabled)
            r = await client.post(
                f"{base}/mcp/",
                json=_LIST_TOOLS_BODY,
                headers={**_MCP_HEADERS, "Host": "rosetta:8004"},
            )
            assert r.status_code == 200
            data = r.json()
            assert len(data["result"]["tools"]) == 17

            # 8. Both /mcp and /mcp/ work for MCP tool calls with NO redirect
            for endpoint in ("/mcp", "/mcp/"):
                r = await client.post(
                    f"{base}{endpoint}",
                    json=_CALL_SEARCH_BODY,
                    headers=_MCP_HEADERS,
                )
                assert r.status_code == 200
                payload = r.json()
                assert payload["result"]["isError"] is False
                structured = payload["result"]["structuredContent"]["result"]
                assert structured["ok"] is True
                assert structured["tracks"][0]["title"] == "Haruhikage"

        assert failures == []
    finally:
        await runtime.aclose()
