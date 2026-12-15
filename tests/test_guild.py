"""Reading and searching messages, with discord.py's real models and a fake API."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord.ext import commands

from rosetta.guild import (
    GuildErrorCode,
    GuildFailure,
    GuildReader,
    MessageSearchResult,
    MessagesResult,
    ServerInfo,
)

pytestmark = pytest.mark.anyio

BASE = 100000000000000000
GUILD, OWNER, MEMBER, BOT = BASE + 1, BASE + 2, BASE + 3, BASE + 4
HERE, SECRET, HIDDEN, VOICE, FORUM = (BASE + n for n in range(10, 15))
ASKED = discord.utils.time_snowflake(datetime.now(UTC)) + 1000


def _user(user_id: int, name: str) -> dict[str, Any]:
    return {
        "id": str(user_id),
        "username": name,
        "discriminator": "0",
        "global_name": name.title(),
        "avatar": None,
    }


def _channel(channel_id: int, name: str, kind: int = 0, deny: int = 0) -> dict:
    overwrites = [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(deny)}]
    return {
        "id": str(channel_id),
        "name": name,
        "type": kind,
        "position": 0,
        "permission_overwrites": overwrites if deny else [],
        "bitrate": 64000,
        "user_limit": 0,
        "flags": 0,
        "available_tags": [],
    }


def message(message_id: int, text: str = "", channel: int = HERE, **extra: Any) -> dict:
    return {
        "id": str(message_id),
        "channel_id": str(channel),
        "author": _user(MEMBER, "amy"),
        "content": text,
        "timestamp": "2026-12-15T10:00:00+00:00",
        "edited_timestamp": None,
        "tts": False,
        "mention_everyone": False,
        "mentions": [],
        "mention_roles": [],
        "attachments": [],
        "embeds": [],
        "pinned": False,
        "type": 0,
    } | extra


class Api:
    """Stands in for Discord's HTTP API."""

    def __init__(self) -> None:
        self.history: list[dict] = []
        self.history_calls: list[tuple[int, dict[str, Any]]] = []
        self.answers: list[Any] = []
        self.searches: list[list[tuple[str, str]]] = []

    async def logs_from(self, channel_id: int, limit: int, **kwargs: Any) -> list[dict]:
        self.history_calls.append((channel_id, kwargs))
        found = sorted(self.history, key=lambda m: -int(m["id"]))
        if kwargs.get("before"):
            found = [m for m in found if int(m["id"]) < kwargs["before"]]
        return found[:limit]

    async def request(self, route: Any, *, params: list[tuple[str, str]]) -> Any:
        assert route.url.endswith(f"/guilds/{GUILD}/messages/search")
        self.searches.append(params)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def api() -> Api:
    return Api()


@pytest.fixture
def bot(api: Api, monkeypatch: pytest.MonkeyPatch) -> commands.Bot:
    bot = commands.Bot(
        command_prefix=(), intents=discord.Intents.default(), owner_id=OWNER
    )
    view = discord.Permissions(view_channel=True).value
    read = discord.Permissions(read_message_history=True).value
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=_user(BOT, "rosetta"))  # type: ignore[arg-type]
    guild = discord.Guild(
        state=state,
        data={
            "id": str(GUILD),
            "name": "Ring",
            "owner_id": str(OWNER),
            "member_count": 3,
            "roles": [
                {
                    "id": str(GUILD),
                    "name": "@everyone",
                    "permissions": str(view | read),
                    "position": 0,
                    "color": 0,
                    "colors": {"primary_color": 0},
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                }
            ],
            "channels": [
                _channel(HERE, "general"),
                _channel(SECRET, "secret-plans"),
                _channel(HIDDEN, "hidden-plans", deny=view),
                _channel(VOICE, "Lounge", kind=2),
                _channel(VOICE + 100, "Hidden lounge", kind=2, deny=view),
                _channel(FORUM, "forum", kind=15),
            ],
            "members": [
                {"user": _user(u, n), "roles": [], "joined_at": None, "flags": 0}
                for u, n in ((BOT, "rosetta"), (OWNER, "boss"), (MEMBER, "amy"))
            ],
            "voice_states": [
                {
                    "channel_id": str(channel),
                    "user_id": str(user),
                    "session_id": "x",
                    **dict.fromkeys(
                        ("deaf", "mute", "self_deaf", "self_mute", "suppress"), False
                    ),
                }
                for channel, user in ((VOICE, MEMBER), (VOICE + 100, OWNER))
            ],
        },  # type: ignore[arg-type]
    )
    state._add_guild(guild)
    monkeypatch.setattr(bot.http, "logs_from", api.logs_from)
    monkeypatch.setattr(bot.http, "request", api.request)
    return bot


def _who(user_id: int = MEMBER) -> dict[str, int]:
    return {
        "user_id": user_id,
        "guild_id": GUILD,
        "channel_id": HERE,
        "message_id": ASKED,
    }


def _code(result: Any) -> GuildErrorCode:
    assert isinstance(result, GuildFailure), result
    return result.code


async def test_reads_oldest_first_without_the_question(
    bot: commands.Bot, api: Api
) -> None:
    api.history = [
        message(ASKED + 1, "thinking"),
        message(ASKED, "what did I miss?"),
        message(ASKED - 1, f"hi <@{BOT}>", mentions=[_user(BOT, "rosetta")]),
        message(ASKED - 2, "lunch?"),
    ]
    result = await GuildReader(bot).read(**_who())
    assert isinstance(result, MessagesResult)
    assert [m.text for m in result.messages] == ["lunch?", "hi @Rosetta"]
    assert result.messages[0].author == "Amy"
    asked_at = discord.utils.snowflake_time(ASKED).strftime("%Y-%m-%dT%H:%M")
    assert result.messages[0].time.startswith(asked_at)
    assert re.fullmatch(r"<t:\d+:f>", result.messages[0].time_tag)
    assert result.messages[0].link.endswith(f"/{GUILD}/{HERE}/{ASKED - 2}")
    assert result.older_before is None


async def test_pages_and_size(bot: commands.Bot, api: Api) -> None:
    reader = GuildReader(bot)
    api.history = [message(ASKED - n, "春" * 3000) for n in range(1, 60)]
    result = await reader.read(**_who())
    assert isinstance(result, MessagesResult)
    assert len(result.model_dump_json().encode()) < 16_000
    # The newest are kept.
    assert result.messages[-1].id == str(ASKED - 1)
    assert result.messages[0].text.endswith("[truncated]")
    assert result.older_before == result.messages[0].id

    older = await reader.read(**_who(), before=result.older_before)
    assert isinstance(older, MessagesResult)
    assert int(older.messages[-1].id) == int(result.older_before) - 1


async def test_around_and_time_window(bot: commands.Bot, api: Api) -> None:
    reader = GuildReader(bot)
    api.history = [message(ASKED - n, "長" * 1500) for n in range(1, 41)]
    link = f"https://discord.com/channels/{GUILD}/{HERE}/{ASKED - 20}"
    result = await reader.read(**_who(), around=link)
    assert isinstance(result, MessagesResult)
    assert str(ASKED - 20) in {m.id for m in result.messages}
    assert api.history_calls[-1][1]["around"] == ASKED - 20

    long_ago = discord.utils.time_snowflake(datetime.now(UTC) - timedelta(days=2))
    api.history = [message(ASKED - 1, "new"), message(long_ago, "old")]
    result = await reader.read(**_who(), since_hours=24)
    assert isinstance(result, MessagesResult)
    assert [m.text for m in result.messages] == ["new"]

    assert _code(await reader.read(**_who(), around="x")) == "message_not_found"


@pytest.mark.parametrize(
    "channel",
    [
        "secret-plans",
        f"<#{SECRET}>",
        str(SECRET),
        f"https://discord.com/channels/{GUILD}/{SECRET}/{ASKED}",
        "does-not-exist",
    ],
)
async def test_only_the_owner_reads_other_channels(
    bot: commands.Bot, api: Api, channel: str
) -> None:
    reader = GuildReader(bot)
    assert _code(await reader.read(**_who(), channel=channel)) == "not_allowed"
    assert _code(await reader.search(**_who(), channel=channel)) == "not_allowed"
    assert api.history_calls == [] and api.searches == []
    if channel != "does-not-exist":
        result = await reader.read(**_who(OWNER), channel=channel)
        assert isinstance(result, MessagesResult)
        assert result.channel.name == "secret-plans"


async def test_a_link_cannot_go_around_the_owner_check(
    bot: commands.Bot, api: Api
) -> None:
    link = f"https://discord.com/channels/{GUILD}/{SECRET}/{ASKED - 5}"
    reader = GuildReader(bot)
    assert _code(await reader.read(**_who(), around=link)) == "not_allowed"
    assert _code(await reader.read(**_who(), before=link)) == "not_allowed"
    assert _code(await reader.search(**_who(), everywhere=True)) == "not_allowed"
    assert api.history_calls == [] and api.searches == []


async def test_channel_lookup(bot: commands.Bot) -> None:
    reader = GuildReader(bot)
    for name in ("general", "#General", f"<#{HERE}>"):
        assert isinstance(await reader.read(**_who(), channel=name), MessagesResult)
    # Only one of the two channels with "plans" is visible to the bot.
    result = await reader.read(**_who(OWNER), channel="plans")
    assert isinstance(result, MessagesResult) and result.channel.id == str(SECRET)
    many = await reader.read(**_who(OWNER), channel="e")
    assert _code(many) == "ambiguous_channel"
    assert isinstance(many, GuildFailure) and len(many.candidates) == 3

    other_server = f"https://discord.com/channels/{GUILD + 1}/{HERE}/{ASKED}"
    for channel, code in (
        ("nope", "channel_not_found"),
        (other_server, "channel_not_found"),
        (str(HIDDEN), "no_access"),
        (str(FORUM), "no_access"),
    ):
        assert _code(await reader.read(**_who(OWNER), channel=channel)) == code


async def test_every_kind_of_message_has_text(bot: commands.Bot, api: Api) -> None:
    file = {"id": "1", "filename": "a.png", "size": 1, "url": "u", "proxy_url": "u"}
    poll = {
        "question": {"text": "Dinner?"},
        "answers": [{"answer_id": 1, "poll_media": {"text": "Ramen"}}],
        "expiry": "2026-12-16T10:00:00+00:00",
        "allow_multiselect": False,
        "layout_type": 1,
    }
    forwarded = message(1, "from elsewhere", embeds=[{"title": "T"}])
    text = {"type": 10, "id": 2, "content": "in a box"}
    api.history = [
        message(ASKED - 1, embeds=[{"title": "News", "description": "Body"}]),
        message(ASKED - 2, poll=poll),
        message(ASKED - 3, message_snapshots=[{"message": forwarded}]),
        message(ASKED - 4, components=[{"type": 17, "id": 1, "components": [text]}]),
        message(ASKED - 5, sticker_items=[{"id": "1", "name": "Hi", "format_type": 1}]),
        message(ASKED - 6, attachments=[file]),
        message(ASKED - 7, type=7),
        message(
            ASKED - 8,
            "yes",
            type=19,
            message_reference={"message_id": "77", "channel_id": str(HERE)},
        ),
    ]
    result = await GuildReader(bot).read(**_who())
    assert isinstance(result, MessagesResult)
    reply, joined, with_file, sticker, box, forward, dinner, news = result.messages
    assert reply.reply_to == "77"
    assert "amy" in joined.text
    assert with_file.attachments == (f"att_{ASKED - 6}_1 a.png",)
    assert sticker.text == "[sticker] Hi"
    assert box.text == "in a box"
    assert forward.text == "[forwarded] from elsewhere\nT"
    assert dinner.text == "[poll] Dinner?\n- Ramen (0)"
    assert news.text == "News\nBody"


async def test_search_stays_in_the_channel(bot: commands.Bot, api: Api) -> None:
    api.answers = [
        {
            "total_results": 60,
            "messages": [
                [message(ASKED - 1, "lunch")],
                [message(ASKED - 2, "leak", channel=SECRET)],
            ],
        }
    ]
    result = await GuildReader(bot).search(
        **_who(), query=" lunch ", author="me", has="link", since_hours=1, page=2
    )
    assert isinstance(result, MessageSearchResult)
    assert [(m.text, m.channel) for m in result.messages] == [("lunch", "general")]
    assert result.has_more is True
    params = dict(api.searches[0])
    assert int(params.pop("min_id")) < ASKED
    assert params == {
        "limit": "25",
        "offset": "25",
        "sort_by": "timestamp",
        "sort_order": "desc",
        "max_id": str(ASKED),
        "content": "lunch",
        "has": "link",
        "author_id": str(MEMBER),
        "channel_id": str(HERE),
    }


async def test_owner_searches_everywhere(bot: commands.Bot, api: Api) -> None:
    found = [[message(ASKED - 1, "plan", channel=SECRET)], [message(ASKED - 2, "hi")]]
    api.answers = [{"total_results": 2, "messages": found}]
    result = await GuildReader(bot).search(**_who(OWNER), query="x", everywhere=True)
    assert isinstance(result, MessageSearchResult)
    assert [m.channel for m in result.messages] == ["secret-plans", "general"]
    assert "channel_id" not in dict(api.searches[0])


async def test_authors_by_name(
    bot: commands.Bot, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    def person(user_id: int, name: str) -> Any:
        return SimpleNamespace(id=user_id, name=name, global_name=None, nick=None)

    people = [person(1, "amy"), person(2, "amyra")]

    async def query_members(_guild: Any, *, query: str, limit: int) -> list[Any]:
        return [p for p in people if p.name.startswith(query.casefold())]

    monkeypatch.setattr(discord.Guild, "query_members", query_members)
    reader = GuildReader(bot)
    for author, expected in (("@Amy", ["1"]), ("am", ["1", "2"]), (f"<@{BOT}>", None)):
        api.answers = [{"total_results": 0, "messages": []}]
        await reader.search(**_who(), author=author)
        ids = [value for key, value in api.searches[-1] if key == "author_id"]
        assert ids == (expected or [str(BOT)])
    assert _code(await reader.search(**_who(), author="zed")) == "member_not_found"


async def test_search_waits_for_the_index(
    bot: commands.Bot, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("rosetta.guild.asyncio.sleep", sleep)
    reader = GuildReader(bot)
    not_ready = {"code": 110000, "retry_after": 60}
    api.answers = [not_ready, {"total_results": 0, "messages": []}]
    assert isinstance(await reader.search(**_who(), query="x"), MessageSearchResult)
    assert waits == [5.0]
    api.answers = [not_ready] * 3
    assert _code(await reader.search(**_who(), query="x")) == "search_not_ready"


async def test_discord_errors_are_reported_without_the_query(
    bot: commands.Bot, api: Api, caplog: pytest.LogCaptureFixture
) -> None:
    reader = GuildReader(bot)
    response: Any = SimpleNamespace(status=500, reason="SECRET")
    api.answers = [discord.HTTPException(response, "SECRET"), TimeoutError()]
    with caplog.at_level(logging.DEBUG, logger="rosetta"):
        for _ in range(2):
            assert _code(await reader.search(**_who(), query="SECRET")) == "unavailable"
    assert "status=500" in caplog.text
    assert "SECRET" not in caplog.text
    response.status = 403
    api.answers = [discord.Forbidden(response, "x")]
    assert _code(await reader.search(**_who(), query="x")) == "no_access"


async def test_server_info_leaves_out_rooms_the_bot_cannot_see(
    bot: commands.Bot,
) -> None:
    info = await GuildReader(bot).server_info(guild_id=GUILD)
    assert isinstance(info, ServerInfo)
    assert (info.name, info.members, info.owner) == ("Ring", 3, "Boss")
    assert [(room.channel, room.members) for room in info.voice] == [
        ("Lounge", ("Amy",))
    ]
    assert _code(await GuildReader(bot).server_info(guild_id=1)) == "unavailable"
