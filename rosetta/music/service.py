"""High-level music service called by MCP tools and Discord listeners."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from functools import partial
from typing import Any

import discord
import lava_lyra
from discord.ext import commands
from lava_lyra.exceptions import (
    LyraException,
    NodeException,
    NodeNotAvailable,
    NodeRestException,
    TrackLoadError,
)

from rosetta.config import GolalinkSettings
from rosetta.music.models import (
    ActionResult,
    ErrorCode,
    Failure,
    LoopMode,
    MoveResult,
    PlayResult,
    QueuedTrack,
    QueueResult,
    RemoveResult,
    SearchResult,
    SkipResult,
    TrackInfo,
)
from rosetta.music.nodes import NodeManager
from rosetta.music.player import RosettaPlayer
from rosetta.music.queue import MusicQueue

logger = logging.getLogger(__name__)

_MAX_CONSECUTIVE_LOAD_FAILURES = 5
_ADVANCE_REASONS = frozenset({"finished", "loadFailed", "FINISHED", "LOAD_FAILED"})
_LOAD_FAILED_REASONS = frozenset({"loadFailed", "LOAD_FAILED"})


@dataclass(frozen=True, slots=True)
class _ResolvedTarget:
    guild: discord.Guild
    channel: discord.VoiceChannel


@dataclass
class GuildSession:
    guild_id: int
    channel: discord.VoiceChannel
    player: RosettaPlayer
    queue: MusicQueue[Any] = field(default_factory=MusicQueue)
    play_generation: int = 0
    handled_generation: int = 0
    active_track: Any | None = None
    track_started: bool = False
    starting: bool = False
    consecutive_load_failures: int = 0

    def begin(self, track: Any | None) -> None:
        """Record that a new playback of ``track`` is being requested."""
        self.play_generation += 1
        self.handled_generation = 0
        self.active_track = track
        self.track_started = False
        self.starting = True


def _to_track_info(track: Any) -> TrackInfo:
    return TrackInfo(
        title=str(track.title),
        author=str(track.author),
        duration_ms=int(track.length),
        uri=track.uri,
        thumbnail=track.thumbnail,
    )


def _is_url(query: str) -> bool:
    return bool(lava_lyra.URLRegex.BASE_URL.match(query.strip()))


def _is_playlist(results: Any) -> bool:
    return hasattr(results, "tracks")


def _flatten_tracks(results: Any) -> list[Any]:
    if results is None:
        return []
    if _is_playlist(results):
        return list(results.tracks)
    return list(results)


def _is_node_ready(node: Any) -> bool:
    return (
        node is not None
        and bool(getattr(node, "_available", False))
        and bool(getattr(node, "_session_id", None))
    )


def _is_track_rest_error(exc: Exception) -> bool:
    return (
        isinstance(exc, NodeRestException)
        and "session not found" not in str(exc).lower()
    )


def _position_not_found(session: GuildSession) -> Failure:
    return Failure(
        code=ErrorCode.POSITION_NOT_FOUND,
        message=f"The queue has {len(session.queue)} upcoming tracks.",
    )


class MusicService:
    """Owns guild music sessions, node connections, and playback operations."""

    def __init__(
        self,
        bot: commands.Bot,
        settings: GolalinkSettings,
        volume: int,
        *,
        recovery_timeout: float = 60.0,
        recovery_poll_interval: float = 0.05,
        recovery_retry_base: float = 1.0,
        voice_grace: float = 10.0,
        node_manager: NodeManager | None = None,
        player_cls: type[RosettaPlayer] = RosettaPlayer,
    ) -> None:
        self._bot = bot
        self._settings = settings
        self._volume = volume
        self._recovery_timeout = recovery_timeout
        self._recovery_poll_interval = recovery_poll_interval
        self._recovery_retry_base = recovery_retry_base
        self._voice_grace = voice_grace
        self._nodes = node_manager or NodeManager(bot, settings)
        self._player_cls = player_cls

        self._sessions: dict[int, GuildSession] = {}
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._recovery_tasks: dict[int, asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._node_ready_signal = asyncio.Event()
        self._started = False
        self._closed = False

    def _guild_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[guild_id] = lock
        return lock

    async def start(self) -> None:
        """Register event listeners and start connecting nodes in the background."""
        if self._started or self._closed:
            return
        self._started = True
        self._bot.add_listener(self._on_node_disconnected, "on_lyra_node_disconnected")
        self._bot.add_listener(self._on_node_connected, "on_lyra_node_connected")
        self._bot.add_listener(self._on_track_exception, "on_lyra_track_exception")
        self._bot.add_listener(self._on_track_stuck, "on_lyra_track_stuck")
        self._bot.add_listener(self._on_voice_closed, "on_lyra_websocket_closed")
        self._bot.add_listener(self._on_guild_remove, "on_guild_remove")
        self._nodes.start()

    async def aclose(self) -> None:
        """Idempotently stop listeners, recovery tasks, active sessions, and nodes."""
        if self._closed:
            return
        self._closed = True

        if self._started:
            for func, name in (
                (self._on_node_disconnected, "on_lyra_node_disconnected"),
                (self._on_node_connected, "on_lyra_node_connected"),
                (self._on_track_exception, "on_lyra_track_exception"),
                (self._on_track_stuck, "on_lyra_track_stuck"),
                (self._on_voice_closed, "on_lyra_websocket_closed"),
                (self._on_guild_remove, "on_guild_remove"),
            ):
                remove = getattr(self._bot, "remove_listener", None)
                if callable(remove):
                    remove(func, name)

        tasks = list(self._recovery_tasks.values()) + list(self._bg_tasks)
        self._recovery_tasks.clear()
        self._bg_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            try:
                await session.player.destroy()
            except Exception:
                logger.debug(
                    "Error destroying player for guild %s during shutdown",
                    session.guild_id,
                    exc_info=True,
                )

        await self._nodes.aclose()

    async def search(self, keyword: str, limit: int = 10) -> SearchResult | Failure:
        node = self._nodes.get_available_node()
        if node is None:
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )

        try:
            results = await node.get_tracks(
                keyword, search_type=lava_lyra.SearchType.ytsearch
            )
        except TrackLoadError:
            logger.warning(
                "Track search failed on node %s",
                getattr(node, "_identifier", "unknown"),
                exc_info=True,
            )
            return Failure(
                code=ErrorCode.NO_TRACKS_FOUND, message="No tracks were found."
            )
        except (LyraException, NodeException, OSError, asyncio.TimeoutError):
            logger.warning("Node error during search", exc_info=True)
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )
        except Exception:
            logger.exception("Unexpected error during search")
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )

        tracks = _flatten_tracks(results)[: max(0, limit)]
        return SearchResult(tracks=tuple(_to_track_info(track) for track in tracks))

    async def play(
        self,
        *,
        user_id: int,
        voice_channel_id: int,
        url: str,
        loop: LoopMode | None = None,
        shuffle: bool = False,
        top: bool = False,
    ) -> PlayResult | Failure:
        # 1. Pre-check target, channel conflict, and node without holding the guild lock.
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        existing = self._sessions.get(target.guild.id)
        if existing is not None and existing.channel.id != target.channel.id:
            return Failure(
                code=ErrorCode.PLAYER_CHANNEL_CONFLICT,
                message="Already playing in another voice channel.",
            )

        node = (
            existing.player.node
            if existing is not None
            else self._nodes.get_available_node()
        )
        if not _is_node_ready(node):
            node = self._nodes.get_available_node()
        if node is None:
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )

        # 2. Load tracks without holding the guild lock so slow loads never block skip/stop/advance.
        query = url.strip()
        is_direct_url = _is_url(query)
        search_type = None if is_direct_url else lava_lyra.SearchType.ytsearch
        try:
            results = await node.get_tracks(query, search_type=search_type)
        except TrackLoadError:
            logger.warning(
                "Track load failed for guild %s", target.guild.id, exc_info=True
            )
            return Failure(
                code=ErrorCode.NO_TRACKS_FOUND, message="Failed to load tracks."
            )
        except (LyraException, NodeException, OSError, asyncio.TimeoutError):
            logger.warning(
                "Backend error loading tracks for guild %s",
                target.guild.id,
                exc_info=True,
            )
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )
        except Exception:
            logger.exception(
                "Unexpected error loading tracks for guild %s", target.guild.id
            )
            return Failure(
                code=ErrorCode.BACKEND_UNAVAILABLE,
                message="Music backend is unavailable.",
            )

        playlist = _is_playlist(results)
        tracks = _flatten_tracks(results)
        if not tracks:
            return Failure(
                code=ErrorCode.NO_TRACKS_FOUND, message="No tracks were found."
            )
        if not is_direct_url and not playlist:
            tracks = [tracks[0]]

        # 3. Re-check user presence & channel conflict under the guild lock before mutating state.
        lock = self._guild_lock(target.guild.id)
        async with lock:
            target = await self._resolve_target(
                user_id=user_id, voice_channel_id=voice_channel_id
            )
            if isinstance(target, Failure):
                return target

            existing = self._sessions.get(target.guild.id)
            if existing is not None and existing.channel.id != target.channel.id:
                return Failure(
                    code=ErrorCode.PLAYER_CHANNEL_CONFLICT,
                    message="Already playing in another voice channel.",
                )

            created_session = False
            session = existing
            if session is None:
                connect_node = (
                    node if _is_node_ready(node) else self._nodes.get_available_node()
                )
                if connect_node is None:
                    return Failure(
                        code=ErrorCode.BACKEND_UNAVAILABLE,
                        message="Music backend is unavailable.",
                    )

                leftover_vc = getattr(target.guild, "voice_client", None)
                if leftover_vc is not None:
                    try:
                        await leftover_vc.disconnect(force=True)
                    except Exception:
                        logger.debug(
                            "Error disconnecting leftover voice client in guild %s",
                            target.guild.id,
                            exc_info=True,
                        )

                try:
                    player = await target.channel.connect(
                        cls=partial(self._player_cls, node=connect_node)
                    )
                except discord.Forbidden:
                    logger.warning(
                        "Permission denied connecting to channel %s", target.channel.id
                    )
                    return Failure(
                        code=ErrorCode.BOT_PERMISSION_DENIED,
                        message="Missing permission to connect to the voice channel.",
                    )
                except (
                    discord.DiscordException,
                    LyraException,
                    NodeException,
                    OSError,
                    asyncio.TimeoutError,
                ):
                    logger.warning(
                        "Failed to connect voice player for guild %s",
                        target.guild.id,
                        exc_info=True,
                    )
                    return Failure(
                        code=ErrorCode.BACKEND_UNAVAILABLE,
                        message="Failed to connect to the voice channel.",
                    )
                except Exception:
                    logger.exception(
                        "Unexpected error connecting voice player for guild %s",
                        target.guild.id,
                    )
                    return Failure(
                        code=ErrorCode.BACKEND_UNAVAILABLE,
                        message="Failed to connect to the voice channel.",
                    )

                try:
                    await player.set_volume(self._volume)
                except Exception:
                    logger.warning(
                        "Failed to set volume for guild %s; cleaning up player",
                        target.guild.id,
                        exc_info=True,
                    )
                    await player.destroy()
                    return Failure(
                        code=ErrorCode.BACKEND_UNAVAILABLE,
                        message="Music backend is unavailable.",
                    )

                session = GuildSession(
                    guild_id=target.guild.id, channel=target.channel, player=player
                )
                player.bind_session(
                    on_voice_disconnect=partial(
                        self._schedule_voice_disconnect, target.guild.id, player
                    ),
                    on_voice_move=partial(
                        self._handle_voice_move, target.guild.id, player
                    ),
                    on_track_start=partial(
                        self._handle_track_start, target.guild.id, player
                    ),
                    on_track_end=partial(
                        self._schedule_track_end, target.guild.id, player
                    ),
                    on_voice_lost=partial(
                        self._schedule_voice_lost, target.guild.id, player
                    ),
                )
                self._sessions[target.guild.id] = session
                created_session = True

            if playlist:
                title = str(results.name)
                result_uri = results.uri
                thumbnail = results.thumbnail
            else:
                first = tracks[0]
                title = str(first.title)
                result_uri = first.uri
                thumbnail = first.thumbnail

            enqueued = session.queue.enqueue(tracks, top=top)
            if shuffle:
                session.queue.shuffle()
            if loop is not None:
                session.queue.set_loop(loop)

            if session.queue.now_playing is None:
                first_track = session.queue.advance()
                assert first_track is not None
                try:
                    await self._start_track(session, first_track)
                except Exception:
                    logger.warning(
                        "Failed to start playback for guild %s",
                        target.guild.id,
                        exc_info=True,
                    )
                    if created_session:
                        await self._drop_session_unlocked(session)
                    return Failure(
                        code=ErrorCode.BACKEND_UNAVAILABLE,
                        message="Music backend is unavailable.",
                    )
                status = "started"
            else:
                status = "queued"

            return PlayResult(
                status=status,
                title=title,
                uri=result_uri,
                thumbnail=thumbnail,
                enqueued=enqueued,
            )

    async def skip(
        self, *, user_id: int, voice_channel_id: int
    ) -> SkipResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session_or_err = self._require_active_session(target)
            if isinstance(session_or_err, Failure):
                return session_or_err
            session = session_or_err

            queue_snap = session.queue.snapshot()
            prev_state = (
                session.play_generation,
                session.handled_generation,
                session.active_track,
                session.track_started,
                session.consecutive_load_failures,
            )

            next_track = session.queue.advance(force=True)
            if next_track is None:
                await self._drop_session_unlocked(session)
                return SkipResult(now_playing=None)

            try:
                session.consecutive_load_failures = 0
                await self._start_track(session, next_track)
            except Exception:
                logger.warning(
                    "Failed to play next track on skip for guild %s",
                    target.guild.id,
                    exc_info=True,
                )
                session.queue.restore(queue_snap)
                (
                    session.play_generation,
                    session.handled_generation,
                    session.active_track,
                    session.track_started,
                    session.consecutive_load_failures,
                ) = prev_state
                return Failure(
                    code=ErrorCode.BACKEND_UNAVAILABLE,
                    message="Music backend is unavailable.",
                )

            return SkipResult(now_playing=_to_track_info(next_track))

    async def stop(
        self, *, user_id: int, voice_channel_id: int
    ) -> ActionResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session_or_err = self._require_active_session(target)
            if isinstance(session_or_err, Failure):
                return session_or_err
            session = session_or_err

            try:
                await session.player.stop()
            except Exception:
                logger.debug(
                    "Error stopping remote player for guild %s",
                    target.guild.id,
                    exc_info=True,
                )

            await self._drop_session_unlocked(session)
            return ActionResult()

    async def shuffle(
        self, *, user_id: int, voice_channel_id: int
    ) -> ActionResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session_or_err = self._require_active_session(target)
            if isinstance(session_or_err, Failure):
                return session_or_err
            session_or_err.queue.shuffle()
            return ActionResult()

    async def set_loop(
        self, *, user_id: int, voice_channel_id: int, loop: LoopMode
    ) -> ActionResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session_or_err = self._require_active_session(target)
            if isinstance(session_or_err, Failure):
                return session_or_err
            session_or_err.queue.set_loop(loop)
            return ActionResult()

    async def remove(
        self, *, user_id: int, voice_channel_id: int, positions: list[int]
    ) -> RemoveResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session = self._require_active_session(target)
            if isinstance(session, Failure):
                return session
            try:
                removed = session.queue.remove(positions)
            except IndexError:
                return _position_not_found(session)
            return RemoveResult(
                removed=tuple(str(track.title) for track in removed),
                remaining=len(session.queue),
            )

    async def move(
        self, *, user_id: int, voice_channel_id: int, position: int, to: int
    ) -> MoveResult | Failure:
        target = await self._resolve_target(
            user_id=user_id, voice_channel_id=voice_channel_id
        )
        if isinstance(target, Failure):
            return target

        async with self._guild_lock(target.guild.id):
            session = self._require_active_session(target)
            if isinstance(session, Failure):
                return session
            try:
                track, reached = session.queue.move(position, to)
            except IndexError:
                return _position_not_found(session)
            return MoveResult(title=str(track.title), position=reached)

    async def queue(self, *, guild_id: int, limit: int = 10) -> QueueResult | Failure:
        session = self._sessions.get(guild_id)
        if session is None:
            return QueueResult(
                now_playing=None,
                position_ms=0,
                paused=False,
                loop=LoopMode.OFF,
                upcoming=(),
                total=0,
            )

        now_playing = (
            _to_track_info(session.queue.now_playing)
            if session.queue.now_playing is not None
            else None
        )
        upcoming = tuple(
            QueuedTrack(**_to_track_info(track).model_dump(), position=position)
            for position, track in enumerate(
                session.queue.upcoming[: max(0, limit)], start=1
            )
        )
        return QueueResult(
            now_playing=now_playing,
            position_ms=session.player.safe_position,
            paused=bool(session.player.is_paused),
            loop=session.queue.loop,
            upcoming=upcoming,
            total=len(session.queue),
        )

    def _require_active_session(
        self, target: _ResolvedTarget
    ) -> GuildSession | Failure:
        session = self._sessions.get(target.guild.id)
        if session is None or session.queue.now_playing is None:
            return Failure(
                code=ErrorCode.NOT_PLAYING, message="Nothing is currently playing."
            )
        if session.channel.id != target.channel.id:
            return Failure(
                code=ErrorCode.PLAYER_CHANNEL_CONFLICT,
                message="Already playing in another voice channel.",
            )
        return session

    async def _resolve_target(
        self, *, user_id: int, voice_channel_id: int
    ) -> _ResolvedTarget | Failure:
        channel = self._bot.get_channel(voice_channel_id)
        if channel is None:
            try:
                channel = await self._bot.fetch_channel(voice_channel_id)
            except discord.NotFound:
                return Failure(
                    code=ErrorCode.CHANNEL_NOT_FOUND,
                    message="Voice channel was not found.",
                )
            except discord.Forbidden:
                return Failure(
                    code=ErrorCode.BOT_PERMISSION_DENIED,
                    message="Bot lacks permission to access the voice channel.",
                )
            except (discord.DiscordException, OSError, asyncio.TimeoutError):
                logger.warning(
                    "Failed to fetch channel %s", voice_channel_id, exc_info=True
                )
                return Failure(
                    code=ErrorCode.BACKEND_UNAVAILABLE,
                    message="Could not reach Discord.",
                )
            except Exception:
                logger.exception(
                    "Unexpected error fetching channel %s", voice_channel_id
                )
                return Failure(
                    code=ErrorCode.BACKEND_UNAVAILABLE,
                    message="Could not reach Discord.",
                )

        if channel is None:
            return Failure(
                code=ErrorCode.CHANNEL_NOT_FOUND, message="Voice channel was not found."
            )
        if not isinstance(channel, discord.VoiceChannel):
            return Failure(
                code=ErrorCode.NOT_VOICE_CHANNEL,
                message="Target channel is not a voice channel.",
            )

        guild = channel.guild
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return Failure(
                    code=ErrorCode.USER_NOT_IN_CHANNEL,
                    message="User is not in the target voice channel.",
                )
            except discord.Forbidden:
                return Failure(
                    code=ErrorCode.BOT_PERMISSION_DENIED,
                    message="Bot lacks permission to check guild membership.",
                )
            except (discord.DiscordException, OSError, asyncio.TimeoutError):
                logger.warning(
                    "Failed to fetch member %s in guild %s",
                    user_id,
                    guild.id,
                    exc_info=True,
                )
                return Failure(
                    code=ErrorCode.BACKEND_UNAVAILABLE,
                    message="Could not reach Discord.",
                )
            except Exception:
                logger.exception(
                    "Unexpected error fetching member %s in guild %s", user_id, guild.id
                )
                return Failure(
                    code=ErrorCode.BACKEND_UNAVAILABLE,
                    message="Could not reach Discord.",
                )

        voice_state = member.voice
        member_channel = voice_state.channel if voice_state is not None else None
        if member_channel is None or member_channel.id != channel.id:
            return Failure(
                code=ErrorCode.USER_NOT_IN_CHANNEL,
                message="User is not in the target voice channel.",
            )

        permissions = channel.permissions_for(guild.me)
        if not permissions.connect or not permissions.speak:
            return Failure(
                code=ErrorCode.BOT_PERMISSION_DENIED,
                message="Bot lacks connect or speak permission.",
            )

        return _ResolvedTarget(guild=guild, channel=channel)

    async def _start_track(self, session: GuildSession, track: Any) -> None:
        if not _is_node_ready(session.player.node):
            raise NodeNotAvailable(
                f"Node '{getattr(session.player.node, '_identifier', 'unknown')}' is not ready."
            )
        session.begin(track)
        try:
            await session.player.play(track)
        finally:
            session.starting = False

    async def _drop_session_unlocked(self, session: GuildSession) -> None:
        recovery = self._recovery_tasks.pop(session.guild_id, None)
        if recovery is not None and recovery is not asyncio.current_task():
            recovery.cancel()
        if self._sessions.get(session.guild_id) is session:
            del self._sessions[session.guild_id]
        session.queue.clear()
        session.active_track = None
        session.track_started = False
        await session.player.destroy()

    def _spawn_bg_task(self, coro: Any, *, name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _schedule_voice_disconnect(self, guild_id: int, player: RosettaPlayer) -> None:
        if self._closed:
            return
        self._spawn_bg_task(
            self._handle_voice_disconnect(guild_id, player),
            name=f"rosetta-voice-disconnect-{guild_id}",
        )

    async def _handle_voice_disconnect(
        self, guild_id: int, player: RosettaPlayer
    ) -> None:
        async with self._guild_lock(guild_id):
            session = self._sessions.get(guild_id)
            if session is None or session.player is not player:
                return
            logger.info(
                "Bot disconnected from voice in guild %s; cleaning up session", guild_id
            )
            await self._drop_session_unlocked(session)

    def _schedule_voice_lost(self, guild_id: int, player: RosettaPlayer) -> None:
        if not self._closed:
            self._spawn_bg_task(
                self._handle_voice_lost(guild_id, player),
                name=f"rosetta-voice-lost-{guild_id}",
            )

    async def _handle_voice_lost(self, guild_id: int, player: RosettaPlayer) -> None:
        # A region change also closes the connection, and a new one follows.
        await asyncio.sleep(self._voice_grace)
        async with self._guild_lock(guild_id):
            session = self._sessions.get(guild_id)
            if session is None or session.player is not player or not player.voice_lost:
                return
            logger.warning(
                "Voice connection did not come back in guild %s; leaving", guild_id
            )
            await self._drop_session_unlocked(session)

    def _handle_voice_move(
        self, guild_id: int, player: RosettaPlayer, new_channel: Any
    ) -> None:
        session = self._sessions.get(guild_id)
        if session is not None and session.player is player and new_channel is not None:
            session.channel = new_channel
            logger.info(
                "Bot moved to voice channel %s in guild %s", new_channel.id, guild_id
            )

    def _handle_track_start(
        self, guild_id: int, player: RosettaPlayer, encoded: str | None
    ) -> None:
        session = self._sessions.get(guild_id)
        if session is None or session.player is not player:
            return
        if encoded is None or encoded == getattr(
            session.active_track, "track_id", None
        ):
            session.track_started = True

    def _schedule_track_end(
        self, guild_id: int, player: RosettaPlayer, encoded: str | None, reason: str
    ) -> None:
        if self._closed or reason not in _ADVANCE_REASONS:
            return
        session = self._sessions.get(guild_id)
        if session is None or session.player is not player:
            return
        if reason not in _LOAD_FAILED_REASONS and (
            session.starting and not session.track_started
        ):
            # The previous track ended while its replacement was being requested.
            # The two may have the same encoded string, so only timing tells.
            return
        captured_gen = session.play_generation
        self._spawn_bg_task(
            self._handle_track_end(guild_id, player, encoded, reason, captured_gen),
            name=f"rosetta-track-end-{guild_id}",
        )

    async def _handle_track_end(
        self,
        guild_id: int,
        player: RosettaPlayer,
        encoded: str | None,
        reason: str,
        captured_gen: int,
    ) -> None:
        async with self._guild_lock(guild_id):
            session = self._sessions.get(guild_id)
            if session is None or session.player is not player:
                return
            if captured_gen != session.play_generation:
                return
            if session.handled_generation == session.play_generation:
                return
            if (
                encoded is not None
                and session.active_track is not None
                and encoded != getattr(session.active_track, "track_id", None)
            ):
                return
            session.handled_generation = session.play_generation

            load_failed = reason in _LOAD_FAILED_REASONS
            if load_failed or not session.track_started:
                # A track that ends without any sound counts too; otherwise an
                # empty one on repeat would restart forever.
                session.consecutive_load_failures += 1
                if session.consecutive_load_failures >= _MAX_CONSECUTIVE_LOAD_FAILURES:
                    logger.warning(
                        "Stopping guild %s after %d consecutive load failures",
                        guild_id,
                        session.consecutive_load_failures,
                    )
                    await self._drop_session_unlocked(session)
                    return
            else:
                session.consecutive_load_failures = 0
            next_track = session.queue.advance(failed=load_failed)

            while next_track is not None:
                try:
                    await self._start_track(session, next_track)
                    return
                except Exception as exc:
                    if _is_track_rest_error(exc):
                        session.consecutive_load_failures += 1
                        logger.warning(
                            "Track REST error advancing guild %s (%d/%d): %s",
                            guild_id,
                            session.consecutive_load_failures,
                            _MAX_CONSECUTIVE_LOAD_FAILURES,
                            exc,
                        )
                        if (
                            session.consecutive_load_failures
                            >= _MAX_CONSECUTIVE_LOAD_FAILURES
                        ):
                            await self._drop_session_unlocked(session)
                            return
                        next_track = session.queue.advance(failed=True)
                        continue
                    logger.warning(
                        "Backend error advancing guild %s; starting recovery at position 0",
                        guild_id,
                        exc_info=True,
                    )
                    self._start_recovery_task(
                        session,
                        saved_position=0,
                        saved_paused=bool(session.player.is_paused),
                        saved_track=next_track,
                    )
                    return

            await self._drop_session_unlocked(session)

    async def _on_guild_remove(self, guild: discord.Guild) -> None:
        async with self._guild_lock(guild.id):
            session = self._sessions.get(guild.id)
            if session is None:
                return
            logger.info("Removed from guild %s; dropping music session", guild.id)
            await self._drop_session_unlocked(session)

    async def _on_track_exception(self, player: Any, track: Any, error: Any) -> None:
        guild = getattr(player, "guild", None)
        # Golalink does not log the reason, so this is the only place to see it.
        reason = str(error)
        title = getattr(track, "title", None)
        if title:
            reason = reason.replace(str(title), "<title>")
        logger.warning(
            "A track failed in guild %s: %s", getattr(guild, "id", "unknown"), reason
        )

    async def _on_track_stuck(self, player: Any, _track: Any, threshold: Any) -> None:
        guild = getattr(player, "guild", None)
        logger.warning(
            "A track got stuck in guild %s for %sms",
            getattr(guild, "id", "unknown"),
            threshold,
        )

    async def _on_voice_closed(self, payload: Any) -> None:
        logger.warning(
            "Node lost its Discord voice connection: code=%s reason=%s by_remote=%s",
            payload.code,
            payload.reason,
            payload.by_remote,
        )

    async def _on_node_disconnected(
        self, node_id: str, _is_nodelink: bool, _player_count: int
    ) -> None:
        if self._closed:
            return
        for session in list(self._sessions.values()):
            if getattr(session.player.node, "_identifier", None) != node_id:
                continue
            saved_position = (
                session.player.safe_position if session.track_started else 0
            )
            self._start_recovery_task(
                session,
                saved_position=saved_position,
                saved_paused=bool(session.player.is_paused),
                saved_track=session.queue.now_playing,
            )

    async def _on_node_connected(
        self, _node_id: str, _is_nodelink: bool, _reconnect: bool
    ) -> None:
        self._node_ready_signal.set()
        self._node_ready_signal.clear()

    def _start_recovery_task(
        self,
        session: GuildSession,
        *,
        saved_position: int,
        saved_paused: bool,
        saved_track: Any | None,
    ) -> None:
        existing = self._recovery_tasks.get(session.guild_id)
        if existing is not None and not existing.done():
            existing.cancel()
        task = asyncio.create_task(
            self._recover_session(
                session.guild_id,
                saved_position=saved_position,
                saved_paused=saved_paused,
                saved_track=saved_track,
            ),
            name=f"rosetta-recover-{session.guild_id}",
        )
        self._recovery_tasks[session.guild_id] = task

    async def _recover_session(
        self,
        guild_id: int,
        *,
        saved_position: int,
        saved_paused: bool,
        saved_track: Any | None,
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._recovery_timeout
        retry_delay = self._recovery_retry_base

        try:
            while not self._closed:
                if guild_id not in self._sessions:
                    return

                target_node = self._nodes.get_available_node()
                if target_node is not None:
                    async with self._guild_lock(guild_id):
                        session = self._sessions.get(guild_id)
                        if session is None:
                            return
                        current_track = session.queue.now_playing
                        position = saved_position if current_track is saved_track else 0
                        # Before the request: its TrackStartEvent can arrive first.
                        session.begin(current_track)
                        try:
                            await session.player.restore_on_node(
                                target_node,
                                track=current_track,
                                position=position,
                                volume=self._volume,
                                paused=saved_paused,
                            )
                            logger.info(
                                "Recovered guild %s player on node %s at %dms",
                                guild_id,
                                getattr(target_node, "_identifier", "unknown"),
                                position,
                            )
                            return
                        except Exception:
                            logger.warning(
                                "Failed to restore guild %s player on node %s; backing off %.2fs",
                                guild_id,
                                getattr(target_node, "_identifier", "unknown"),
                                retry_delay,
                                exc_info=True,
                            )
                        finally:
                            session.starting = False

                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(retry_delay, remaining))
                    retry_delay = min(retry_delay * 2, 10.0)
                    continue

                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                wait_for = min(self._recovery_poll_interval, remaining)
                try:
                    await asyncio.wait_for(
                        self._node_ready_signal.wait(), timeout=wait_for
                    )
                except asyncio.TimeoutError:
                    pass

            async with self._guild_lock(guild_id):
                session = self._sessions.get(guild_id)
                if session is None:
                    return
                logger.warning(
                    "Node recovery timed out for guild %s after %.1fs; leaving voice",
                    guild_id,
                    self._recovery_timeout,
                )
                await self._drop_session_unlocked(session)
        except asyncio.CancelledError:
            return
        finally:
            if self._recovery_tasks.get(guild_id) is asyncio.current_task():
                self._recovery_tasks.pop(guild_id, None)
