"""Host validation, constant-time bearer auth, and non-redirecting MCP routing."""

from __future__ import annotations

import secrets
from typing import Final

from mcp.server.fastmcp import FastMCP
from pydantic import SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rosetta.config import McpSettings

_AUTHORIZATION_HEADER: Final = b"authorization"
_BEARER_PREFIX: Final = "Bearer "
_WWW_AUTHENTICATE_HEADER: Final = (b"www-authenticate", b"Bearer")
_UNAUTHORIZED_BODY: Final = b"Unauthorized"
_NOT_FOUND_BODY: Final = b"Not Found"


class BearerAuthMiddleware:
    """Enforce a single RFC 6750 Bearer Authorization header on every HTTP request."""

    def __init__(self, app: ASGIApp, token: SecretStr) -> None:
        self._app = app
        self._token = token.get_secret_value().strip()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        authorization = _single_authorization_header(scope)
        if _has_valid_bearer(authorization, self._token):
            await self._app(scope, receive, send)
            return

        await _send_plain(
            send, 401, _UNAUTHORIZED_BODY, headers=[_WWW_AUTHENTICATE_HEADER]
        )


class _McpPathRouter:
    """Route both PATH and PATH/ directly to FastMCP's root app without redirects."""

    def __init__(self, target: ASGIApp, mount_path: str) -> None:
        self._target = target
        self._accepted = frozenset({mount_path, f"{mount_path}/"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._target(scope, receive, send)
            return

        if scope["path"] not in self._accepted:
            await _send_plain(send, 404, _NOT_FOUND_BODY)
            return

        rewritten = dict(scope)
        rewritten["path"] = "/"
        rewritten["raw_path"] = b"/"
        await self._target(rewritten, receive, send)


def build_app(server: FastMCP, settings: McpSettings) -> ASGIApp:
    """Assemble the ASGI stack: TrustedHost -> BearerAuth -> non-redirecting MCP."""
    streamable_app = server.streamable_http_app()
    routed = _McpPathRouter(streamable_app, settings.PATH)
    authenticated = BearerAuthMiddleware(routed, settings.BEARER_TOKEN)
    return TrustedHostMiddleware(
        authenticated,
        allowed_hosts=list(settings.ALLOWED_HOSTS),
        www_redirect=False,
    )


def _single_authorization_header(scope: Scope) -> bytes | None:
    found: bytes | None = None
    for name, value in scope["headers"]:
        if name.lower() != _AUTHORIZATION_HEADER:
            continue
        if found is not None:
            return None
        found = value
    return found


def _has_valid_bearer(header: bytes | None, token: str) -> bool:
    if header is None or not token:
        return False
    try:
        value = header.decode("ascii")
    except UnicodeDecodeError:
        return False
    if not value.startswith(_BEARER_PREFIX):
        return False
    credential = value.removeprefix(_BEARER_PREFIX)
    if not credential or " " in credential:
        return False
    return secrets.compare_digest(credential, token)


async def _send_plain(
    send: Send,
    status: int,
    body: bytes,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    start: Message = {
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"text/plain; charset=utf-8"),
            *(headers or []),
        ],
    }
    payload: Message = {"type": "http.response.body", "body": body}
    await send(start)
    await send(payload)
