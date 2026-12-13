"""Custom lava-lyra Player subclass with safe event handling and node restore."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import lava_lyra
from lava_lyra import events as lyra_events

logger = logging.getLogger(__name__)


class RosettaPlayer(lava_lyra.Player):
    """Player that ignores unknown Golalink events and delegates failover to MusicService."""

    __slots__ = (
        "_on_voice_disconnect",
        "_on_voice_move",
        "_on_track_start",
        "_on_track_end",
        "_on_voice_lost",
        "voice_lost",
    )

    def __init__(
        self,
        client: Any,
        channel: Any,
        *,
        node: lava_lyra.Node | None = None,
    ) -> None:
        super().__init__(client, channel, node=node)
        self._on_voice_disconnect: Callable[[], None] | None = None
        self._on_voice_move: Callable[[Any], None] | None = None
        self._on_track_start: Callable[[str | None], None] | None = None
        self._on_track_end: Callable[[str | None, str], None] | None = None
        self._on_voice_lost: Callable[[], None] | None = None
        # The node has no voice connection. BotConnectEvent clears it.
        self.voice_lost = False

    def bind_session(
        self,
        *,
        on_voice_disconnect: Callable[[], None] | None = None,
        on_voice_move: Callable[[Any], None] | None = None,
        on_track_start: Callable[[str | None], None] | None = None,
        on_track_end: Callable[[str | None, str], None] | None = None,
        on_voice_lost: Callable[[], None] | None = None,
    ) -> None:
        self._on_voice_disconnect = on_voice_disconnect
        self._on_voice_move = on_voice_move
        self._on_track_start = on_track_start
        self._on_track_end = on_track_end
        self._on_voice_lost = on_voice_lost

    @property
    def safe_position(self) -> int:
        if not self.is_playing:
            return 0
        if self._last_update <= 0:
            return max(0, int(self._last_position))
        return max(0, int(self.position))

    async def _dispatch_event(self, data: dict[str, Any]) -> None:
        event_type = data.get("type")
        if event_type == "BotConnectEvent":
            self.voice_lost = False
        if not isinstance(event_type, str) or not hasattr(lyra_events, event_type):
            logger.debug(
                "Ignoring unknown node event type %r for guild %s",
                event_type,
                self._guild.id,
            )
            return

        track_data = data.get("track")
        encoded = track_data.get("encoded") if isinstance(track_data, dict) else None

        await super()._dispatch_event(data)

        if event_type == "WebSocketClosedEvent":
            self.voice_lost = True
            if self._on_voice_lost is not None:
                self._on_voice_lost()
        elif event_type == "TrackStartEvent":
            if self._on_track_start is not None:
                self._on_track_start(encoded)
        elif event_type == "TrackEndEvent":
            reason = str(data.get("reason", ""))
            if reason not in ("REPLACED", "replaced") and (
                self._current is not None
                and encoded is not None
                and getattr(self._current, "track_id", None) == encoded
            ):
                self._current = None
            if self._on_track_end is not None:
                self._on_track_end(encoded, reason)

    async def on_voice_state_update(self, data: Any) -> None:
        old_channel = self.channel
        channel_id = data.get("channel_id")

        await super().on_voice_state_update(data)

        if not channel_id or self.channel is None:
            if self._on_voice_disconnect is not None:
                self._on_voice_disconnect()
            return

        if old_channel is None or getattr(self.channel, "id", None) != getattr(
            old_channel, "id", None
        ):
            if self._on_voice_move is not None:
                self._on_voice_move(self.channel)

    async def _swap_node(self, *, new_node: lava_lyra.Node) -> None:
        # Failover and recovery are handled solely by MusicService._recover_session.
        logger.debug(
            "Deferring node swap for guild %s (%s -> %s) to recovery loop",
            self._guild.id,
            self._node._identifier,
            new_node._identifier,
        )

    async def restore_on_node(
        self,
        target_node: lava_lyra.Node,
        *,
        track: Any | None,
        position: int,
        volume: int,
        paused: bool,
    ) -> None:
        """Restore voice state and playback on a ready node, rolling back on failure."""
        if not getattr(target_node, "_available", False) or not target_node._session_id:
            raise lava_lyra.NodeNotAvailable(
                f"Target node '{target_node._identifier}' has no active session."
            )

        old_node = self._node
        old_endpoint = self._player_endpoint_uri
        moved = old_node is not target_node

        if moved:
            old_node._players.pop(self._guild.id, None)
            self._node = target_node
        target_node._players[self._guild.id] = self

        payload: dict[str, Any] = {
            "volume": volume,
            "paused": paused,
        }
        if track is not None:
            payload["track"] = {"encoded": track.track_id}
            payload["position"] = max(0, position)

        try:
            await self._refresh_endpoint_uri(target_node._session_id)
            await self._dispatch_voice_update()
            await self._node.send(
                method="PATCH",
                path=self._player_endpoint_uri,
                guild_id=self._guild.id,
                data=payload,
            )
        except Exception:
            if moved:
                if target_node._players.get(self._guild.id) is self:
                    target_node._players.pop(self._guild.id, None)
                self._node = old_node
                old_node._players[self._guild.id] = self
            self._player_endpoint_uri = old_endpoint
            raise

        self._current = track
        self._volume = volume
        self._paused = paused
        self._last_position = max(0, position)
        self._last_update = int(time.time() * 1000)

    async def destroy(self) -> None:
        """Disconnect from voice and remove remote player state without raising on races."""
        try:
            await self.disconnect()
        except AttributeError:
            pass
        except Exception:
            logger.debug(
                "Error disconnecting voice for guild %s", self._guild.id, exc_info=True
            )

        self._node._players.pop(self._guild.id, None)
        if self._node.is_connected and self._node._session_id:
            try:
                await self._node.send(
                    method="DELETE",
                    path=self._player_endpoint_uri,
                    guild_id=self._guild.id,
                )
            except Exception:
                logger.debug(
                    "Error deleting remote player for guild %s",
                    self._guild.id,
                    exc_info=True,
                )
