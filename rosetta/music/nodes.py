"""Golalink node connection manager with background retries and backoff."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import lava_lyra

from rosetta.config import GolalinkSettings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NodeEndpoint:
    identifier: str
    host: str
    port: int
    secure: bool


def parse_node_endpoints(urls: list[str]) -> list[NodeEndpoint]:
    endpoints: list[NodeEndpoint] = []
    for index, raw_url in enumerate(urls, start=1):
        parsed = urlsplit(raw_url)
        assert parsed.hostname is not None and parsed.port is not None
        endpoints.append(
            NodeEndpoint(
                identifier=f"golalink-{index}",
                host=parsed.hostname,
                port=parsed.port,
                secure=parsed.scheme.lower() == "https",
            )
        )
    return endpoints


class NodeManager:
    """Connects and tracks Golalink nodes via lava-lyra's NodePool."""

    def __init__(
        self,
        bot: Any,
        settings: GolalinkSettings,
        *,
        pool_cls: Any = lava_lyra.NodePool,
        retry_base: float = 1.0,
        retry_max: float = 30.0,
    ) -> None:
        self._bot = bot
        self._settings = settings
        self._pool_cls = pool_cls
        self._retry_base = retry_base
        self._retry_max = retry_max
        self._endpoints = parse_node_endpoints(settings.URLS)
        self._nodes: dict[str, Any] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._started = False
        self._closed = False

    @property
    def endpoints(self) -> tuple[NodeEndpoint, ...]:
        return tuple(self._endpoints)

    def start(self) -> None:
        """Start background node connection tasks; returns immediately."""
        if self._started or self._closed:
            return
        self._started = True
        self._tasks.append(
            asyncio.create_task(self._bootstrap(), name="rosetta-nodes-bootstrap")
        )

    async def _bootstrap(self) -> None:
        try:
            await self._bot.wait_until_ready()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception(
                "Error while waiting for bot ready before connecting Golalink nodes"
            )
            return

        if self._closed:
            return

        for endpoint in self._endpoints:
            task = asyncio.create_task(
                self._connect_loop(endpoint),
                name=f"rosetta-node-connect-{endpoint.identifier}",
            )
            self._tasks.append(task)

    async def _connect_loop(self, endpoint: NodeEndpoint) -> None:
        delay = self._retry_base
        password = self._settings.PASSWORD.get_secret_value()

        while not self._closed:
            # Our own session, because lava-lyra leaks its one when connecting fails.
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30, connect=10)
            )
            try:
                node = await self._pool_cls.create_node(
                    bot=self._bot,
                    host=endpoint.host,
                    port=endpoint.port,
                    password=password,
                    identifier=endpoint.identifier,
                    secure=endpoint.secure,
                    fallback=True,
                    session=session,
                    logger=logger,
                )
            except asyncio.CancelledError:
                await session.close()
                return
            except Exception as exc:
                await session.close()
                logger.warning(
                    "Failed to connect Golalink node %s (%s:%s, secure=%s): %s; retrying in %.1fs",
                    endpoint.identifier,
                    endpoint.host,
                    endpoint.port,
                    endpoint.secure,
                    exc,
                    delay,
                )
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    return
                delay = min(delay * 2, self._retry_max)
            else:
                self._nodes[endpoint.identifier] = node
                logger.info(
                    "Connected Golalink node %s (%s:%s, secure=%s)",
                    endpoint.identifier,
                    endpoint.host,
                    endpoint.port,
                    endpoint.secure,
                )
                return

    def get_node(self, identifier: str) -> Any | None:
        node = self._nodes.get(identifier)
        if node is not None:
            return node
        pool_nodes = getattr(self._pool_cls, "_nodes", None)
        if isinstance(pool_nodes, dict):
            return pool_nodes.get(identifier)
        return None

    def get_available_node(self, *, exclude_id: str | None = None) -> Any | None:
        candidates: list[Any] = []
        seen_ids: set[str] = set()

        for node in self._iter_all_nodes():
            node_id = getattr(node, "_identifier", None)
            if node_id is None or node_id in seen_ids or node_id == exclude_id:
                continue
            seen_ids.add(node_id)
            if getattr(node, "_available", False) and getattr(
                node, "_session_id", None
            ):
                candidates.append(node)

        if not candidates:
            return None
        return max(candidates, key=lambda n: getattr(n, "health_score", 0.0))

    def _iter_all_nodes(self) -> list[Any]:
        result = list(self._nodes.values())
        pool_nodes = getattr(self._pool_cls, "_nodes", None)
        if isinstance(pool_nodes, dict):
            for node in pool_nodes.values():
                if node not in result:
                    result.append(node)
        return result

    async def aclose(self) -> None:
        """Stop all connection retries and disconnect all managed nodes. Idempotent."""
        if self._closed:
            return
        self._closed = True

        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        nodes = list(self._nodes.values())
        self._nodes.clear()
        for node in nodes:
            try:
                await node.disconnect()
            except Exception:
                logger.debug(
                    "Error disconnecting node %s during shutdown",
                    getattr(node, "_identifier", "unknown"),
                    exc_info=True,
                )
                pool_nodes = getattr(self._pool_cls, "_nodes", None)
                node_id = getattr(node, "_identifier", None)
                if isinstance(pool_nodes, dict) and node_id in pool_nodes:
                    pool_nodes.pop(node_id, None)
