"""FastMCP tool definitions exposing Rosetta's music and MyGO services."""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import TYPE_CHECKING, Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ImageContent, TextContent
from pydantic import Field

from rosetta.attachments import ATTACHMENT_ID_PATTERN
from rosetta.guild import (
    GuildFailure,
    MessageSearchResult,
    MessagesResult,
    SearchHas,
    ServerInfo,
)
from rosetta.images import ImageFailure
from rosetta.music.models import (
    ActionResult,
    Failure,
    LoopMode,
    MoveResult,
    PlayResult,
    QueueResult,
    RemoveResult,
    SearchResult,
    SkipResult,
)
from rosetta.mygo.service import MygoFailure, SceneResult, SendResult
from rosetta.workspace import (
    FILE_ID_PATTERN,
    FileSent,
    FileUploaded,
    WorkspaceFailure,
)

if TYPE_CHECKING:
    from rosetta.guild import GuildReader
    from rosetta.images import ImageViewer
    from rosetta.music.service import MusicService
    from rosetta.mygo.service import MygoService
    from rosetta.workspace import WorkspaceFiles

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"[0-9]{1,20}", re.ASCII)

_UserId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,20}$",
        description="Discord user ID (filled in by the bot).",
    ),
]
_VoiceChannelId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,20}$",
        description="Discord voice channel ID (filled in by the bot).",
    ),
]
_GuildId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,20}$",
        description="Discord guild ID (filled in by the bot).",
    ),
]
_ChannelId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,20}$",
        description="Discord text channel ID (filled in by the bot).",
    ),
]
_MessageId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,20}$",
        description="Discord message ID (filled in by the bot).",
    ),
]
_Limit = Annotated[
    int,
    Field(ge=1, le=25, description="Maximum number of items to return (1 to 25)."),
]
_Position = Annotated[
    int, Field(ge=1, description="Position in the upcoming queue; 1 plays next.")
]
_Channel = Annotated[
    str | None,
    Field(
        max_length=200,
        description="Another channel or thread: name, ID, mention, or link. Leave out for the current one.",
    ),
]
_SinceHours = Annotated[
    float | None,
    Field(gt=0, le=87600, description="Only messages from the last so many hours."),
]
_Resolution = Annotated[
    Literal[240, 360, 720],
    Field(description="Target GIF height in pixels (240, 360, or 720)."),
]


def _parse_discord_id(value: str, name: str) -> int:
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        raise ToolError(f"Invalid {name}: expected 1 to 20 ASCII digits.")
    return int(value)


def _validate_non_blank(value: str, name: str, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"Invalid {name}: must not be blank.")
    if len(value) > max_length:
        raise ToolError(f"Invalid {name}: must be at most {max_length} characters.")
    return value


def build_server(
    music: MusicService,
    mygo: MygoService,
    workspace: WorkspaceFiles,
    images: ImageViewer,
    guild: GuildReader,
) -> FastMCP:
    """Create the stateless JSON-HTTP FastMCP server with all Rosetta tools."""
    mcp = FastMCP(
        name="rosetta",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )

    @mcp.tool(
        name="music_search",
        description="Search for playable music tracks by keyword. Use when the user asks to find or list songs before playing.",
    )
    async def music_search(
        keyword: Annotated[
            str,
            Field(min_length=1, max_length=500, description="Search query keywords."),
        ],
        limit: _Limit = 10,
    ) -> SearchResult | Failure:
        clean_keyword = _validate_non_blank(keyword, "keyword", 500)
        try:
            return await music.search(clean_keyword, limit=limit)
        except Exception:
            logger.exception("Unexpected error in tool music_search")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_play",
        description="Play or enqueue a track or playlist from a URL or search query in the user's voice channel.",
    )
    async def music_play(
        url: Annotated[
            str,
            Field(
                min_length=1,
                max_length=2000,
                description="Track or playlist URL, or a song search query.",
            ),
        ],
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
        loop: Annotated[
            LoopMode | None,
            Field(description="Optional loop mode: off, one, or queue."),
        ] = None,
        shuffle: Annotated[
            bool,
            Field(description="Shuffle upcoming tracks after enqueuing."),
        ] = False,
        top: Annotated[
            bool,
            Field(description="Insert tracks at the front of the upcoming queue."),
        ] = False,
    ) -> PlayResult | Failure:
        clean_url = _validate_non_blank(url, "url", 2000)
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.play(
                user_id=uid,
                voice_channel_id=vcid,
                url=clean_url,
                loop=loop,
                shuffle=shuffle,
                top=top,
            )
        except Exception:
            logger.exception("Unexpected error in tool music_play")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_skip",
        description="Skip the currently playing track and move to the next one in the queue.",
    )
    async def music_skip(
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> SkipResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.skip(user_id=uid, voice_channel_id=vcid)
        except Exception:
            logger.exception("Unexpected error in tool music_skip")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_stop",
        description="Stop music playback, clear the queue, and disconnect from the voice channel.",
    )
    async def music_stop(
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> ActionResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.stop(user_id=uid, voice_channel_id=vcid)
        except Exception:
            logger.exception("Unexpected error in tool music_stop")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_shuffle",
        description="Randomly shuffle the upcoming tracks in the current guild queue.",
    )
    async def music_shuffle(
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> ActionResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.shuffle(user_id=uid, voice_channel_id=vcid)
        except Exception:
            logger.exception("Unexpected error in tool music_shuffle")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_set_loop",
        description="Set the playback loop mode (off, one, or queue) for the active voice session.",
    )
    async def music_set_loop(
        loop: Annotated[
            LoopMode,
            Field(description="Loop mode to set: off, one, or queue."),
        ],
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> ActionResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.set_loop(user_id=uid, voice_channel_id=vcid, loop=loop)
        except Exception:
            logger.exception("Unexpected error in tool music_set_loop")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_remove",
        description="Remove upcoming tracks from the queue by position. Look the positions up with music_queue first, and remove several tracks in one call, because positions change afterwards.",
    )
    async def music_remove(
        positions: Annotated[
            list[_Position],
            Field(min_length=1, max_length=100, description="Positions to remove."),
        ],
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> RemoveResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.remove(
                user_id=uid, voice_channel_id=vcid, positions=positions
            )
        except Exception:
            logger.exception("Unexpected error in tool music_remove")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_move",
        description="Move one upcoming track to another position in the queue. Look the position up with music_queue first.",
    )
    async def music_move(
        position: _Position,
        to: Annotated[
            int,
            Field(ge=1, description="New position; 1 plays next, a large number last."),
        ],
        user_id: _UserId,
        voice_channel_id: _VoiceChannelId,
    ) -> MoveResult | Failure:
        uid = _parse_discord_id(user_id, "user_id")
        vcid = _parse_discord_id(voice_channel_id, "voice_channel_id")
        try:
            return await music.move(
                user_id=uid, voice_channel_id=vcid, position=position, to=to
            )
        except Exception:
            logger.exception("Unexpected error in tool music_move")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="music_queue",
        description="Show the currently playing track, playback state, and upcoming queue for this server.",
    )
    async def music_queue(
        guild_id: _GuildId,
        limit: Annotated[
            int, Field(ge=1, le=100, description="How many upcoming tracks to show.")
        ] = 10,
    ) -> QueueResult | Failure:
        gid = _parse_discord_id(guild_id, "guild_id")
        try:
            return await music.queue(guild_id=gid, limit=limit)
        except Exception:
            logger.exception("Unexpected error in tool music_queue")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="mygo_search",
        description="Search BanG Dream! It's MyGO!!!!! / Ave Mujica subtitle lines to find matching scene IDs.",
    )
    async def mygo_search(
        text: Annotated[
            str,
            Field(
                min_length=1, max_length=500, description="Dialogue text to search for."
            ),
        ],
        limit: _Limit = 10,
    ) -> SceneResult | MygoFailure:
        clean_text = _validate_non_blank(text, "text", 500)
        try:
            return await mygo.search(clean_text, limit=limit)
        except Exception:
            logger.exception("Unexpected error in tool mygo_search")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="mygo_send",
        description="Render a MyGO scene segment as a GIF and attach it to your answer in Discord.",
    )
    async def mygo_send(
        segment_id: Annotated[
            int,
            Field(ge=0, description="Scene segment ID from mygo_search."),
        ],
        guild_id: _GuildId,
        channel_id: _ChannelId,
        message_id: _MessageId,
        resolution: _Resolution = 240,
    ) -> SendResult | MygoFailure:
        gid = _parse_discord_id(guild_id, "guild_id")
        cid = _parse_discord_id(channel_id, "channel_id")
        mid = _parse_discord_id(message_id, "message_id")
        try:
            return await mygo.send(
                guild_id=gid,
                channel_id=cid,
                message_id=mid,
                segment_id=segment_id,
                resolution=resolution,
            )
        except Exception:
            logger.exception("Unexpected error in tool mygo_send")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="image_view",
        description="Look at a picture that was attached in this channel (PNG, JPEG, WebP, or GIF). Of an animation you get several frames in one grid.",
        structured_output=False,
    )
    async def image_view(
        attachment_id: Annotated[
            str,
            Field(
                pattern=ATTACHMENT_ID_PATTERN,
                description="ID from the attachments list of a message (att_...).",
            ),
        ],
        guild_id: _GuildId,
        channel_id: _ChannelId,
    ) -> list[TextContent | ImageContent]:
        gid = _parse_discord_id(guild_id, "guild_id")
        cid = _parse_discord_id(channel_id, "channel_id")
        try:
            result = await images.view(
                guild_id=gid, channel_id=cid, attachment_id=attachment_id
            )
        except Exception:
            logger.exception("Unexpected error in tool image_view")
            raise ToolError("An internal error occurred.") from None
        if isinstance(result, ImageFailure):
            return [TextContent(type="text", text=result.model_dump_json())]
        info: dict[str, object] = {"ok": True}
        if result.frames > 1:
            info["note"] = (
                f"An animation: {result.frames} frames in order, "
                "left to right, then top to bottom."
            )
        return [
            TextContent(type="text", text=json.dumps(info)),
            ImageContent(
                type="image",
                data=base64.b64encode(result.data).decode("ascii"),
                mimeType=result.mime_type,
            ),
        ]

    @mcp.tool(
        name="workspace_upload",
        description="Make a file that a member attached in this channel available to the workspace. Returns a file_id for the workspace import tool.",
    )
    async def workspace_upload(
        attachment_id: Annotated[
            str,
            Field(
                pattern=ATTACHMENT_ID_PATTERN,
                description="ID from the attachments list of a message (att_...).",
            ),
        ],
        guild_id: _GuildId,
        channel_id: _ChannelId,
    ) -> FileUploaded | WorkspaceFailure:
        gid = _parse_discord_id(guild_id, "guild_id")
        cid = _parse_discord_id(channel_id, "channel_id")
        try:
            return await workspace.upload(
                guild_id=gid, channel_id=cid, attachment_id=attachment_id
            )
        except Exception:
            logger.exception("Unexpected error in tool workspace_upload")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="workspace_send",
        description="Post a file exported from the workspace, such as a chart or a document, by attaching it to your answer in Discord.",
    )
    async def workspace_send(
        file_id: Annotated[
            str,
            Field(
                pattern=FILE_ID_PATTERN,
                description="The file_id returned by the workspace export tool.",
            ),
        ],
        guild_id: _GuildId,
        channel_id: _ChannelId,
        message_id: _MessageId,
    ) -> FileSent | WorkspaceFailure:
        gid = _parse_discord_id(guild_id, "guild_id")
        cid = _parse_discord_id(channel_id, "channel_id")
        mid = _parse_discord_id(message_id, "message_id")
        try:
            return await workspace.send(
                guild_id=gid, channel_id=cid, message_id=mid, file_id=file_id
            )
        except Exception:
            logger.exception("Unexpected error in tool workspace_send")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="discord_read_messages",
        description="Read messages of the current Discord channel or thread, oldest first. Use it to summarise or to see what people were talking about.",
    )
    async def discord_read_messages(
        user_id: _UserId,
        guild_id: _GuildId,
        channel_id: _ChannelId,
        message_id: _MessageId,
        limit: Annotated[
            int, Field(ge=1, le=100, description="Maximum number of messages.")
        ] = 50,
        since_hours: _SinceHours = None,
        before: Annotated[
            str | None,
            Field(
                max_length=200,
                description="Message ID or link: read what came before it. Use older_before of the last result to go further back.",
            ),
        ] = None,
        around: Annotated[
            str | None,
            Field(
                max_length=200,
                description="Message ID or link: read what was said around it.",
            ),
        ] = None,
        channel: _Channel = None,
    ) -> MessagesResult | GuildFailure:
        try:
            return await guild.read(
                user_id=_parse_discord_id(user_id, "user_id"),
                guild_id=_parse_discord_id(guild_id, "guild_id"),
                channel_id=_parse_discord_id(channel_id, "channel_id"),
                message_id=_parse_discord_id(message_id, "message_id"),
                channel=channel,
                limit=limit,
                since_hours=since_hours,
                before=before,
                around=around,
            )
        except ToolError:
            raise
        except Exception:
            logger.exception("Unexpected error in tool discord_read_messages")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="discord_search_messages",
        description="Search the messages of the current Discord channel or thread by words, author, or kind of content.",
    )
    async def discord_search_messages(
        user_id: _UserId,
        guild_id: _GuildId,
        channel_id: _ChannelId,
        message_id: _MessageId,
        query: Annotated[
            str | None, Field(max_length=500, description="Words to search for.")
        ] = None,
        author: Annotated[
            str | None,
            Field(
                max_length=100,
                description="Who wrote it: name, ID, mention, or me for the user who asks.",
            ),
        ] = None,
        has: Annotated[
            SearchHas | None, Field(description="Only messages that contain this.")
        ] = None,
        since_hours: _SinceHours = None,
        oldest_first: Annotated[
            bool, Field(description="Start with the oldest match, not the newest.")
        ] = False,
        page: Annotated[int, Field(ge=1, le=40, description="Page of 25 results.")] = 1,
        channel: _Channel = None,
        everywhere: Annotated[
            bool, Field(description="Search the whole server.")
        ] = False,
    ) -> MessageSearchResult | GuildFailure:
        try:
            return await guild.search(
                user_id=_parse_discord_id(user_id, "user_id"),
                guild_id=_parse_discord_id(guild_id, "guild_id"),
                channel_id=_parse_discord_id(channel_id, "channel_id"),
                message_id=_parse_discord_id(message_id, "message_id"),
                query=query,
                author=author,
                channel=channel,
                everywhere=everywhere,
                has=has,
                since_hours=since_hours,
                oldest_first=oldest_first,
                page=page,
            )
        except ToolError:
            raise
        except Exception:
            logger.exception("Unexpected error in tool discord_search_messages")
            raise ToolError("An internal error occurred.") from None

    @mcp.tool(
        name="discord_server_info",
        description="Show facts about this Discord server, who is in which voice channel right now, and upcoming events.",
    )
    async def discord_server_info(guild_id: _GuildId) -> ServerInfo | GuildFailure:
        gid = _parse_discord_id(guild_id, "guild_id")
        try:
            return await guild.server_info(guild_id=gid)
        except Exception:
            logger.exception("Unexpected error in tool discord_server_info")
            raise ToolError("An internal error occurred.") from None

    return mcp
