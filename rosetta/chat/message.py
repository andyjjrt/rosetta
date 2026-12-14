"""Parse Discord messages into normalized chat turns."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Final

import discord

from rosetta.attachments import attachment_id, attachments_of

QUOTE_LIMIT: Final = 2000
QUOTE_TRUNCATED_MARKER: Final = "… [truncated]"
_QUOTE_TAG: Final = "quoted-message"
_ATTACHMENTS_TAG: Final = "attachments"
_QUOTE_TAG_LOOKALIKE: Final = re.compile(
    rf"<(\s*/?\s*(?:{re.escape(_QUOTE_TAG)}|{_ATTACHMENTS_TAG}))", re.IGNORECASE
)
_FILENAME_LIMIT: Final = 150
_MAX_LISTED_ATTACHMENTS: Final = 20
_WHITESPACE_EXCEPT_NEWLINE: Final = re.compile(r"[ \t\f\v\r]+")


@dataclass(frozen=True, slots=True)
class ParsedMessage:
    message_id: int
    guild_id: int
    channel_id: int
    policy_channel_id: int
    user_id: int
    voice_channel_id: int | None
    text: str

    @property
    def session(self) -> str:
        return f"{self.guild_id}:{self.channel_id}:{self.user_id}"

    @property
    def context(self) -> dict[str, str]:
        data = {
            "user_id": str(self.user_id),
            "guild_id": str(self.guild_id),
            "channel_id": str(self.channel_id),
            "message_id": str(self.message_id),
        }
        if self.voice_channel_id is not None:
            data["voice_channel_id"] = str(self.voice_channel_id)
        return data

    @property
    def metadata(self) -> dict[str, str]:
        return {
            "channel_id": str(self.channel_id),
            "message_id": str(self.message_id),
        }


@dataclass(frozen=True, slots=True)
class _ReplyContext:
    author_id: int
    content: str


def parse_message(message: discord.Message, bot_user_id: int) -> ParsedMessage | None:
    if message.guild is None or message.author.bot or message.webhook_id is not None:
        return None

    reply = _reply_context(message)
    user_text = _strip_bot_mentions(message.content, bot_user_id)
    if user_text is None:
        if reply is None or reply.author_id != bot_user_id:
            return None
        user_text = _normalize_user_text(message.content)
    attachments = _format_attachments(message)
    if not user_text and not attachments:
        return None

    text = _format_text(
        user_text, reply if reply and reply.author_id != bot_user_id else None
    )
    if attachments:
        text = f"{attachments}\n\n{text}".strip()
    channel_id = message.channel.id
    return ParsedMessage(
        message_id=message.id,
        guild_id=message.guild.id,
        channel_id=channel_id,
        policy_channel_id=_policy_channel_id(message.channel),
        user_id=message.author.id,
        voice_channel_id=_author_voice_channel_id(message.author),
        text=text,
    )


def _strip_bot_mentions(content: str, bot_user_id: int) -> str | None:
    exact_mention = rf"<@!?{bot_user_id}>"
    if re.search(exact_mention, content) is None:
        return None
    mention_with_padding = re.compile(rf"[ \t\r\n\f\v]*{exact_mention}[ \t\r\n\f\v]*")
    return _normalize_user_text(mention_with_padding.sub(" ", content))


def _normalize_user_text(content: str) -> str:
    return _WHITESPACE_EXCEPT_NEWLINE.sub(" ", content.strip())


def _reply_context(message: discord.Message) -> _ReplyContext | None:
    reference = getattr(message, "reference", None)
    resolved = getattr(reference, "resolved", None)
    author = getattr(resolved, "author", None)
    author_id = getattr(author, "id", None)
    content = getattr(resolved, "content", None)
    if not isinstance(author_id, int) or not isinstance(content, str):
        return None
    return _ReplyContext(author_id=author_id, content=content)


def _author_voice_channel_id(author: discord.abc.User) -> int | None:
    voice_state = getattr(author, "voice", None)
    channel = getattr(voice_state, "channel", None)
    channel_id = getattr(channel, "id", None)
    return channel_id if isinstance(channel_id, int) else None


def _policy_channel_id(channel: discord.abc.MessageableChannel) -> int:
    parent = getattr(channel, "parent", None)
    parent_id = getattr(parent, "id", None)
    return parent_id if isinstance(parent_id, int) else channel.id


def _escape_quote_delimiters(text: str) -> str:
    return _QUOTE_TAG_LOOKALIKE.sub(r"&lt;\1", text)


def _format_attachments(message: discord.Message) -> str:
    """Describe the files on the message and on the one it replies to."""
    replied_to = getattr(getattr(message, "reference", None), "resolved", None)
    lines: list[str] = []
    for source, note in ((message, ""), (replied_to, ", on the replied-to message")):
        for index, attachment in enumerate(attachments_of(source)):
            # JSON keeps a name with quotes or line breaks inside its own line.
            name = json.dumps(attachment.filename[:_FILENAME_LIMIT], ensure_ascii=False)
            kind = "image" if _is_image(attachment) else "file"
            lines.append(
                f"- {attachment_id(source.id, index)}: {kind} "
                f"{_escape_quote_delimiters(name)}, {attachment.size} bytes{note}"
            )
    if not lines:
        return ""
    body = "\n".join(lines[:_MAX_LISTED_ATTACHMENTS])
    return f"<{_ATTACHMENTS_TAG}>\n{body}\n</{_ATTACHMENTS_TAG}>"


def _is_image(attachment: discord.Attachment) -> bool:
    return (attachment.content_type or "").startswith("image/")


def _format_text(user_text: str, reply: _ReplyContext | None) -> str:
    # Escape look-alike delimiters in user text too so it cannot forge a quote block.
    safe_user_text = _escape_quote_delimiters(user_text)
    if reply is None:
        return safe_user_text

    # Escape before truncating so escaping cannot push the quote over QUOTE_LIMIT
    # and taking a prefix can never introduce a new delimiter match.
    safe_quote = _escape_quote_delimiters(reply.content)
    if len(safe_quote) > QUOTE_LIMIT:
        cutoff = QUOTE_LIMIT - len(QUOTE_TRUNCATED_MARKER)
        safe_quote = f"{safe_quote[:cutoff]}{QUOTE_TRUNCATED_MARKER}"

    return (
        f'<{_QUOTE_TAG} author_id="{reply.author_id}">\n'
        f"{safe_quote}\n"
        f"</{_QUOTE_TAG}>\n\n"
        f"{safe_user_text}"
    )
