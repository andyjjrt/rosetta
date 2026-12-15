"""What the model can look up on the Discord server: messages, voice, events.

What can be read is what the bot itself can see in Discord. Members can read only the
channel they ask in; other channels are for the bot's owner, because the bot may see
channels that the member cannot.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Literal

import aiohttp
import discord
from discord.ext import commands
from discord.http import Route
from pydantic import BaseModel, ConfigDict

from rosetta.attachments import attachment_id, attachments_of

logger = logging.getLogger(__name__)

# Weftline sends results to the model again with every later question.
_TEXT_BUDGET: Final = 14_000
_MESSAGE_LIMIT: Final = 1_500
_MAX_CANDIDATES: Final = 10
_MAX_EVENTS: Final = 10
SEARCH_PAGE: Final = 25
# Below Weftline's tool timeout of 60 seconds.
_TIMEOUT: Final = 25.0
_INDEX_NOT_READY: Final = 110000
_INDEX_ATTEMPTS: Final = 3
_INDEX_MAX_WAIT: Final = 5.0

_ID_RE: Final = re.compile(r"[0-9]{15,20}", re.ASCII)
_CHANNEL_MENTION_RE: Final = re.compile(r"<#([0-9]{15,20})>", re.ASCII)
_USER_MENTION_RE: Final = re.compile(r"<@!?([0-9]{15,20})>", re.ASCII)
_LINK_RE: Final = re.compile(
    r"https?://(?:\w+\.)?discord(?:app)?\.com/channels/"
    r"([0-9]{15,20})/([0-9]{15,20})(?:/([0-9]{15,20}))?/?",
    re.ASCII,
)

type SearchHas = Literal["image", "video", "file", "link", "embed", "sticker", "poll"]


class GuildErrorCode(StrEnum):
    NOT_ALLOWED = "not_allowed"
    CHANNEL_NOT_FOUND = "channel_not_found"
    AMBIGUOUS_CHANNEL = "ambiguous_channel"
    NO_ACCESS = "no_access"
    MESSAGE_NOT_FOUND = "message_not_found"
    MEMBER_NOT_FOUND = "member_not_found"
    SEARCH_NOT_READY = "search_not_ready"
    UNAVAILABLE = "unavailable"


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ChannelRef(_FrozenModel):
    id: str
    name: str


class GuildFailure(_FrozenModel):
    ok: Literal[False] = False
    code: GuildErrorCode
    message: str
    candidates: tuple[ChannelRef, ...] = ()


class MessageRecord(_FrozenModel):
    id: str
    author: str
    author_id: str
    time: str
    # Discord shows it in the time zone of whoever reads the answer.
    time_tag: str
    text: str
    attachments: tuple[str, ...] = ()
    reply_to: str | None = None
    link: str


class MessagesResult(_FrozenModel):
    ok: Literal[True] = True
    now: str
    channel: ChannelRef
    messages: tuple[MessageRecord, ...]
    # Pass it as `before` to get the messages before these, if there may be some.
    older_before: str | None = None


class FoundMessage(MessageRecord):
    channel: str


class MessageSearchResult(_FrozenModel):
    ok: Literal[True] = True
    now: str
    total: int
    messages: tuple[FoundMessage, ...]
    has_more: bool


class VoiceRoom(_FrozenModel):
    channel: str
    members: tuple[str, ...]


class EventInfo(_FrozenModel):
    name: str
    description: str
    start: str
    time_tag: str
    active: bool
    where: str | None


class ServerInfo(_FrozenModel):
    ok: Literal[True] = True
    now: str
    name: str
    description: str | None
    members: int | None
    owner: str
    created: str
    boosts: int
    voice: tuple[VoiceRoom, ...]
    events: tuple[EventInfo, ...]


_MESSAGES: Final = {
    GuildErrorCode.NOT_ALLOWED: "Only the bot's owner can read other channels.",
    GuildErrorCode.CHANNEL_NOT_FOUND: "No such channel that the bot can see.",
    GuildErrorCode.AMBIGUOUS_CHANNEL: "Several channels match.",
    GuildErrorCode.NO_ACCESS: "The bot may not read the messages of this channel.",
    GuildErrorCode.MESSAGE_NOT_FOUND: "That is not a message ID or link.",
    GuildErrorCode.MEMBER_NOT_FOUND: "No such member.",
    GuildErrorCode.SEARCH_NOT_READY: "Discord is still preparing the search.",
    GuildErrorCode.UNAVAILABLE: "Discord could not be reached.",
}


class _Refused(Exception):
    def __init__(
        self, code: GuildErrorCode, candidates: Iterable[ChannelRef] = ()
    ) -> None:
        super().__init__(code)
        self.failure = GuildFailure(
            code=code, message=_MESSAGES[code], candidates=tuple(candidates)
        )


class GuildReader:
    """Answers the model's questions about one server at a time."""

    def __init__(self, bot: commands.Bot, *, timeout: float = _TIMEOUT) -> None:
        self._bot = bot
        self._timeout = timeout

    async def read(
        self,
        *,
        user_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        channel: str | None = None,
        limit: int = 50,
        since_hours: float | None = None,
        before: str | None = None,
        around: str | None = None,
    ) -> MessagesResult | GuildFailure:
        """Return messages of one channel, oldest first."""

        async def run() -> MessagesResult:
            # A link names its channel, so it works without `channel`.
            link = _LINK_RE.fullmatch((around or before or "").strip())
            target = await self._target(
                user_id, guild_id, channel_id, channel or (link and link.group(0))
            )
            # Leaves out the question itself and the answer to it.
            upper = min(message_id, _message_id(before) or message_id)
            middle = _message_id(around)
            after = None
            if since_hours is not None:
                after = datetime.now(UTC) - timedelta(hours=since_hours)
            found = [
                message
                async for message in target.history(
                    limit=limit,
                    before=discord.Object(upper),
                    after=after,
                    around=None if middle is None else discord.Object(middle),
                    oldest_first=False,
                )
            ]
            if middle is not None:
                # The closest ones first: they are kept when the size runs out.
                ids = sorted(message.id for message in found)
                place = sum(i < middle for i in ids)
                found.sort(key=lambda message: abs(ids.index(message.id) - place))
            records = _fit(_record(message, channel_id) for message in found)
            older = middle is None and bool(records)
            older = older and (len(found) == limit or len(records) < len(found))
            records.sort(key=lambda record: int(record.id))
            return MessagesResult(
                now=_iso(datetime.now(UTC)),
                channel=_ref(target),
                messages=tuple(records),
                older_before=records[0].id if older else None,
            )

        return await self._guarded(run())

    async def search(
        self,
        *,
        user_id: int,
        guild_id: int,
        channel_id: int,
        message_id: int,
        query: str | None = None,
        author: str | None = None,
        channel: str | None = None,
        everywhere: bool = False,
        has: SearchHas | None = None,
        since_hours: float | None = None,
        oldest_first: bool = False,
        page: int = 1,
    ) -> MessageSearchResult | GuildFailure:
        """Search one channel, or the whole server for the bot's owner."""

        async def run() -> MessageSearchResult:
            target: Any = None
            if everywhere and channel is None:
                await self._require_owner(user_id)
                guild = self._guild(guild_id)
            else:
                target = await self._target(user_id, guild_id, channel_id, channel)
                guild = target.guild

            params: list[tuple[str, str]] = [
                ("limit", str(SEARCH_PAGE)),
                ("offset", str((page - 1) * SEARCH_PAGE)),
                ("sort_by", "timestamp"),
                ("sort_order", "asc" if oldest_first else "desc"),
                # Leaves out the question itself and the answer to it.
                ("max_id", str(message_id)),
            ]
            if query and query.strip():
                params.append(("content", query.strip()))
            if has is not None:
                params.append(("has", has))
            if since_hours is not None:
                since = datetime.now(UTC) - timedelta(hours=since_hours)
                params.append(("min_id", str(discord.utils.time_snowflake(since))))
            if author and author.strip():
                for found_id in await _find_authors(guild, author.strip(), user_id):
                    params.append(("author_id", str(found_id)))
            if target is not None:
                params.append(("channel_id", str(target.id)))
                if target.is_nsfw():
                    params.append(("include_nsfw", "true"))

            data = await self._search(guild.id, params)
            raw = [item for group in data.get("messages", ()) for item in group]
            channels: dict[int, Any] = {}
            records: list[FoundMessage] = []
            for item in raw:
                place_id = int(item["channel_id"])
                # Discord filtered already; a member must not depend on that.
                if target is not None and place_id != target.id:
                    continue
                if place_id not in channels:
                    channels[place_id] = target or await self._channel(guild, place_id)
                place = channels[place_id]
                if place is None:
                    continue
                message = self._bot._connection.create_message(channel=place, data=item)
                record = _record(message, channel_id)
                records.append(FoundMessage(**record.model_dump(), channel=place.name))
            total = int(data.get("total_results", len(raw)))
            return MessageSearchResult(
                now=_iso(datetime.now(UTC)),
                total=total,
                messages=tuple(_fit(records)),
                has_more=total > page * SEARCH_PAGE,
            )

        return await self._guarded(run())

    async def server_info(self, *, guild_id: int) -> ServerInfo | GuildFailure:
        async def run() -> ServerInfo:
            guild = self._guild(guild_id)
            rooms = []
            for room in (*guild.voice_channels, *guild.stage_channels):
                # Discord also tells bots about channels that they cannot see.
                if room.voice_states and room.permissions_for(guild.me).view_channel:
                    people = (_member_name(guild, uid) for uid in room.voice_states)
                    rooms.append(VoiceRoom(channel=room.name, members=tuple(people)))
            events = sorted(
                (
                    event
                    for event in guild.scheduled_events
                    if event.status
                    in (discord.EventStatus.scheduled, discord.EventStatus.active)
                ),
                key=lambda event: event.start_time,
            )
            return ServerInfo(
                now=_iso(datetime.now(UTC)),
                name=guild.name,
                description=guild.description,
                members=guild.member_count,
                owner=_member_name(guild, guild.owner_id),
                created=_iso(guild.created_at),
                boosts=guild.premium_subscription_count,
                voice=tuple(rooms),
                events=tuple(_event(event) for event in events[:_MAX_EVENTS]),
            )

        return await self._guarded(run())

    async def _guarded[T](self, work: Any) -> T | GuildFailure:
        try:
            async with asyncio.timeout(self._timeout):
                return await work
        except _Refused as exc:
            return exc.failure
        except discord.Forbidden:
            return _Refused(GuildErrorCode.NO_ACCESS).failure
        except (
            discord.DiscordException,
            aiohttp.ClientError,
            OSError,
            TimeoutError,
        ) as exc:
            # Without its text, which may quote what was searched.
            status = getattr(exc, "status", None)
            logger.warning(
                "A Discord lookup failed: %s (status=%s)", type(exc).__name__, status
            )
            return _Refused(GuildErrorCode.UNAVAILABLE).failure

    def _guild(self, guild_id: int) -> discord.Guild:
        guild = self._bot.get_guild(guild_id)
        if guild is None:
            raise _Refused(GuildErrorCode.UNAVAILABLE)
        return guild

    async def _require_owner(self, user_id: int) -> None:
        if not await self._bot.is_owner(discord.Object(user_id)):  # type: ignore[arg-type]
            raise _Refused(GuildErrorCode.NOT_ALLOWED)

    async def _target(
        self, user_id: int, guild_id: int, current_id: int, wanted: str | None
    ) -> Any:
        """Return the channel to read, if this member may read it through the bot."""
        guild = self._guild(guild_id)
        current = await self._channel(guild, current_id)
        if current is None:
            raise _Refused(GuildErrorCode.CHANNEL_NOT_FOUND)
        target = current
        wanted = (wanted or "").strip()
        if wanted and not _names(wanted, current):
            # Before the lookup, so that it does not tell which channels exist.
            await self._require_owner(user_id)
            target = await self._find_channel(guild, wanted)
        if not hasattr(target, "history"):
            raise _Refused(GuildErrorCode.NO_ACCESS)
        # Discord answers with an empty list when only the history right is missing.
        allowed = target.permissions_for(guild.me)
        if not (allowed.view_channel and allowed.read_message_history):
            raise _Refused(GuildErrorCode.NO_ACCESS)
        return target

    async def _channel(self, guild: discord.Guild, channel_id: int) -> Any | None:
        channel: Any = guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                # Archived threads are not in the cache.
                channel = await self._bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.InvalidData):
                return None
        if getattr(getattr(channel, "guild", None), "id", None) != guild.id:
            return None
        return channel

    async def _find_channel(self, guild: discord.Guild, wanted: str) -> Any:
        channel_id = _channel_id(wanted, guild.id)
        if channel_id is not None:
            channel = await self._channel(guild, channel_id)
            if channel is None:
                raise _Refused(GuildErrorCode.CHANNEL_NOT_FOUND)
            return channel

        name = _plain_name(wanted)
        visible = [
            channel
            for channel in (*guild.channels, *guild.threads)
            if hasattr(channel, "history")
            and getattr(channel, "parent", channel) is not None
            and channel.permissions_for(guild.me).view_channel
        ]
        matches = [c for c in visible if _plain_name(c.name) == name]
        matches = matches or [c for c in visible if name in _plain_name(c.name)]
        if not name or not matches:
            raise _Refused(GuildErrorCode.CHANNEL_NOT_FOUND)
        if len(matches) > 1:
            raise _Refused(
                GuildErrorCode.AMBIGUOUS_CHANNEL,
                (_ref(channel) for channel in matches[:_MAX_CANDIDATES]),
            )
        return matches[0]

    async def _search(
        self, guild_id: int, params: list[tuple[str, str]]
    ) -> dict[str, Any]:
        # discord.py has no method for this endpoint.
        route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=guild_id)
        for attempt in range(_INDEX_ATTEMPTS):
            data = await self._bot.http.request(route, params=params)
            if not isinstance(data, dict):
                raise _Refused(GuildErrorCode.UNAVAILABLE)
            if data.get("code") != _INDEX_NOT_READY:
                return data
            if attempt + 1 < _INDEX_ATTEMPTS:
                wait = float(data.get("retry_after") or 1)
                await asyncio.sleep(min(wait, _INDEX_MAX_WAIT))
        raise _Refused(GuildErrorCode.SEARCH_NOT_READY)


async def _find_authors(guild: discord.Guild, wanted: str, user_id: int) -> list[int]:
    if wanted.casefold() == "me":
        return [user_id]
    match = _USER_MENTION_RE.fullmatch(wanted) or _ID_RE.fullmatch(wanted)
    if match is not None:
        return [int(match.group(match.lastindex or 0))]
    name = wanted.removeprefix("@")
    if not name:
        raise _Refused(GuildErrorCode.MEMBER_NOT_FOUND)
    # Finds the start of user names and nicknames, also without the members intent.
    members = await guild.query_members(query=name, limit=10)
    exact = [
        member
        for member in members
        if name.casefold()
        in {str(n).casefold() for n in (member.name, member.global_name, member.nick)}
    ]
    if not members:
        raise _Refused(GuildErrorCode.MEMBER_NOT_FOUND)
    return [member.id for member in exact or members]


def _channel_id(wanted: str, guild_id: int) -> int | None:
    link = _LINK_RE.fullmatch(wanted)
    if link is not None:
        if int(link.group(1)) != guild_id:
            raise _Refused(GuildErrorCode.CHANNEL_NOT_FOUND)
        return int(link.group(2))
    match = _CHANNEL_MENTION_RE.fullmatch(wanted) or _ID_RE.fullmatch(wanted)
    return None if match is None else int(match.group(match.lastindex or 0))


def _names(wanted: str, channel: Any) -> bool:
    channel_id = _channel_id(wanted, channel.guild.id)
    if channel_id is not None:
        return channel_id == channel.id
    return _plain_name(wanted) == _plain_name(channel.name)


def _plain_name(name: str) -> str:
    return name.strip().removeprefix("#").casefold()


def _message_id(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    link = _LINK_RE.fullmatch(value.strip())
    found = link.group(3) if link is not None else value.strip()
    if found is None or _ID_RE.fullmatch(found) is None:
        raise _Refused(GuildErrorCode.MESSAGE_NOT_FOUND)
    return int(found)


def _fit[R: MessageRecord](records: Iterable[R]) -> list[R]:
    """Return the first records that fit into the size of one tool result."""
    kept: list[R] = []
    size = 0
    for record in records:
        size += len(record.model_dump_json().encode())
        if size > _TEXT_BUDGET and kept:
            break
        kept.append(record)
    return kept


def _record(message: Any, current_channel_id: int) -> MessageRecord:
    text = _text_of(message)
    if len(text) > _MESSAGE_LIMIT:
        text = f"{text[:_MESSAGE_LIMIT]}… [truncated]"
    # image_view and workspace_upload only take IDs from the current channel.
    here = message.channel.id == current_channel_id
    files = tuple(
        f"{attachment_id(message.id, index)} {file.filename}" if here else file.filename
        for index, file in enumerate(attachments_of(message))
    )
    reply = message.reference if message.type is discord.MessageType.reply else None
    return MessageRecord(
        id=str(message.id),
        author=message.author.display_name,
        author_id=str(message.author.id),
        time=_iso(message.created_at),
        time_tag=discord.utils.format_dt(message.created_at, "f"),
        text=text,
        attachments=files,
        reply_to=str(reply.message_id) if reply and reply.message_id else None,
        link=message.jump_url,
    )


def _text_of(message: Any) -> str:
    """Return what a person would read, also when there is no plain text."""
    parts = [message.system_content if message.is_system() else message.clean_content]
    for source in (message, *message.message_snapshots):
        if source is not message:
            parts.append(f"[forwarded] {source.content}")
        for embed in source.embeds:
            fields = (f"{field.name}: {field.value}" for field in embed.fields)
            lines = [embed.title, embed.description, *fields]
            parts.append("\n".join(line for line in lines if line))
        # discord.py leaves it unset when Discord did not send any.
        parts.extend(_component_texts(getattr(source, "components", ())))
        parts.extend(f"[sticker] {sticker.name}" for sticker in source.stickers)
    if message.poll is not None:
        answers = (f"- {a.text} ({a.vote_count})" for a in message.poll.answers)
        parts.append("\n".join((f"[poll] {message.poll.question}", *answers)))
    return "\n".join(part for part in parts if part and part.strip())


def _component_texts(components: Iterable[Any]) -> Iterable[str]:
    for component in components:
        if isinstance(component, discord.TextDisplay):
            yield component.content
        yield from _component_texts(getattr(component, "children", ()))


def _event(event: discord.ScheduledEvent) -> EventInfo:
    return EventInfo(
        name=event.name,
        description=(event.description or "")[:300],
        start=_iso(event.start_time),
        time_tag=discord.utils.format_dt(event.start_time, "f"),
        active=event.status is discord.EventStatus.active,
        where=event.location or (event.channel.name if event.channel else None),
    )


def _member_name(guild: discord.Guild, user_id: int | None) -> str:
    member = guild.get_member(user_id) if user_id is not None else None
    # Discord shows the name for a mention; nobody is pinged by the bot's answers.
    return member.display_name if member is not None else f"<@{user_id}>"


def _ref(channel: Any) -> ChannelRef:
    return ChannelRef(id=str(channel.id), name=channel.name)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
