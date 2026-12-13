"""What a run reports to the code that shows it in Discord."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TextPreview:
    """All text so far of one assistant message. A new message_id starts over."""

    message_id: str
    text: str


@dataclass(frozen=True, slots=True)
class ToolStarted:
    name: str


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


type RunEvent = TextPreview | ToolStarted | Completed | Failed | Cancelled
