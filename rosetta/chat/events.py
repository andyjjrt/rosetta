"""What a run reports to the code that shows it in Discord."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class TextPreview:
    """All text so far of one assistant message. A new message_id starts over."""

    message_id: str
    text: str


@dataclass(frozen=True, slots=True)
class ToolStarted:
    call_id: str
    tool: str
    # Includes the IDs that the bot filled in. Never log them or show them as they are.
    arguments: Mapping[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class ToolFinished:
    call_id: str
    # False also when the tool worked but answered that it could not do it.
    ok: bool
    # The error code of such an answer, such as "not_playing".
    code: str | None = None


@dataclass(frozen=True, slots=True)
class Completed:
    """The final answer, or None when the run ended without any text."""

    text: str | None


@dataclass(frozen=True, slots=True)
class Failed:
    """The run failed. The reason is already in the log, never shown to users."""


@dataclass(frozen=True, slots=True)
class Cancelled:
    pass


type RunEvent = (
    TextPreview | ToolStarted | ToolFinished | Completed | Failed | Cancelled
)
