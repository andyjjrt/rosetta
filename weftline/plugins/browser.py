#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.30,<2", "httpx"]
# ///
"""Browser MCP tools backed by a camofox-browser server.

Copied from plugins/browser/browser.py in lumewarp/weftline (commit c523b7e). The
only change is BROWSER_HOST, so that it can run in its own container. browser.py.lock
pins what it installs; after changing the dependencies above, run
`uv lock --script weftline/plugins/browser.py`.

    uv run weftline/plugins/browser.py

Environment:
    CAMOFOX_URL      camofox-browser server (default: http://127.0.0.1:9377)
    CAMOFOX_API_KEY  The key that server was started with
    BROWSER_HOST     Address to listen on (default: 127.0.0.1)
    BROWSER_PORT     Port (default: 8004)
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

# Core cuts a tool result at 64 KiB by default; CJK text takes 3 bytes a character.
PAGE_CHARS = 15_000
# camofox returns a snapshot up to this size whole and ignores the offset. For a
# longer one it returns a window from the offset, which it keeps this far from the end.
CAMOFOX_WINDOW = 80_000
CAMOFOX_TAIL = 5_000
SETTLE_SECONDS = 1.0

READS = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
ACTS = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)

SessionId = Annotated[str, Field(description="Filled in by core.", min_length=1)]
TabId = Annotated[
    str, Field(description="The tab_id that open returned.", min_length=1)
]
Ref = Annotated[
    str, Field(description="Element ref from the latest snapshot, such as e12.")
]

_api_key = os.environ.get("CAMOFOX_API_KEY", "")
_http = httpx.AsyncClient(
    base_url=os.environ.get("CAMOFOX_URL", "http://127.0.0.1:9377"),
    headers={"Authorization": f"Bearer {_api_key}"} if _api_key else {},
    timeout=60,
    trust_env=False,  # never send the key through a proxy
)

mcp = FastMCP(
    "browser",
    host=os.environ.get("BROWSER_HOST", "127.0.0.1"),
    port=int(os.environ.get("BROWSER_PORT", "8004")),
    streamable_http_path="/mcp",
    log_level="WARNING",
)


async def _call(method: str, path: str, **kwargs: Any) -> httpx.Response:
    try:
        response = await _http.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise ToolError(f"The browser did not answer ({type(exc).__name__}).") from exc
    if response.status_code == 404:
        raise ToolError("Tab not found; it may have expired. Call open without tab_id.")
    if response.is_error:
        raise ToolError(f"Browser error {response.status_code}: {response.text[:500]}")
    return response


def _tab(tab_id: str, action: str) -> str:
    return f"/tabs/{quote(tab_id, safe='')}/{action}"


async def _read(session_id: str, tab_id: str, offset: int = 0) -> str:
    params = {"userId": session_id, "offset": offset}
    data = (await _call("GET", _tab(tab_id, "snapshot"), params=params)).json()
    text = data["snapshot"]
    total, start = data.get("totalChars") or len(text), 0
    if total > CAMOFOX_WINDOW:
        start = min(offset, total - CAMOFOX_TAIL)
    else:
        total = len(text)  # camofox counts an emoji as two
    # camofox repeats the end of the page after the window; stop before that.
    body = text[offset - start :][: max(0, min(PAGE_CHARS, total - offset))]
    end = offset + len(body)
    more = f"\n[more: call snapshot with offset={end}]" if body and end < total else ""
    return f"tab_id: {tab_id}\nurl: {data['url']}\n{body}{more}"


async def _read_after(action: str, session_id: str, tab_id: str) -> str:
    """Read the page, and on failure make clear that the action itself went through."""
    try:
        return await _read(session_id, tab_id)
    except ToolError as exc:
        raise ToolError(
            f"{action} was done, but reading the page afterwards failed: {exc} "
            "Do not repeat the action; call snapshot."
        ) from exc


@mcp.tool(name="open", annotations=ACTS)
async def open_page(
    session_id: SessionId,
    url: Annotated[str, Field(description="http or https URL.")],
    tab_id: Annotated[
        str, Field(description="Load the URL in this tab; leave empty for a new tab.")
    ] = "",
) -> str:
    """Open a URL in the browser and return a text snapshot of the page. Reuse a tab
    by passing its tab_id unless you need several pages at once."""
    if tab_id:
        body = {"userId": session_id, "url": url}
        await _call("POST", _tab(tab_id, "navigate"), json=body)
    else:
        body = {"userId": session_id, "sessionKey": "default", "url": url}
        tab_id = (await _call("POST", "/tabs", json=body)).json()["tabId"]
    try:
        return await _read(session_id, tab_id)
    except ToolError as exc:
        raise ToolError(
            f"Opened tab_id {tab_id}, but reading it failed: {exc}"
        ) from exc


@mcp.tool(annotations=READS)
async def snapshot(
    session_id: SessionId,
    tab_id: TabId,
    offset: Annotated[
        int, Field(description="Where to continue a long page.", ge=0)
    ] = 0,
) -> str:
    """Read the current page as text. Elements to click or type into carry refs such
    as [e12]. Refs change whenever the page does."""
    return await _read(session_id, tab_id, offset)


@mcp.tool(annotations=ACTS)
async def click(session_id: SessionId, tab_id: TabId, ref: Ref) -> str:
    """Click an element and return the new snapshot."""
    await _call("POST", _tab(tab_id, "click"), json={"userId": session_id, "ref": ref})
    return await _read_after("The click", session_id, tab_id)


@mcp.tool(name="type", annotations=ACTS)
async def type_text(
    session_id: SessionId,
    tab_id: TabId,
    ref: Ref,
    text: str,
    submit: Annotated[bool, Field(description="Press Enter afterwards.")] = False,
) -> str:
    """Replace the text of an input field and return the new snapshot."""
    body = {"userId": session_id, "ref": ref, "text": text}
    await _call("POST", _tab(tab_id, "type"), json=body)
    if submit:
        body = {"userId": session_id, "key": "Enter"}
        await _call("POST", _tab(tab_id, "press"), json=body)
        # A snapshot requested while the page navigates hangs for 30 seconds.
        await asyncio.sleep(SETTLE_SECONDS)
        try:
            await _call("POST", _tab(tab_id, "wait"), json={"userId": session_id})
        except ToolError:
            pass  # the snapshot decides
    return await _read_after("The typing", session_id, tab_id)


@mcp.tool(annotations=ACTS)
async def scroll(
    session_id: SessionId, tab_id: TabId, direction: Literal["up", "down"] = "down"
) -> str:
    """Scroll the page, for example to make it load more items, and return the new
    snapshot. Not needed to read on: a snapshot covers the whole page."""
    body = {"userId": session_id, "direction": direction}
    await _call("POST", _tab(tab_id, "scroll"), json=body)
    return await _read_after("The scroll", session_id, tab_id)


@mcp.tool(annotations=READS)
async def screenshot(session_id: SessionId, tab_id: TabId) -> Image:
    """Take a picture of the visible part of the page. Prefer snapshot for text."""
    params = {"userId": session_id}
    response = await _call("GET", _tab(tab_id, "screenshot"), params=params)
    return Image(data=response.content, format="png")


def main() -> None:
    print(
        f"browser: http://{mcp.settings.host}:{mcp.settings.port}/mcp (camofox {_http.base_url})",
        file=sys.stderr,
        flush=True,
    )
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
