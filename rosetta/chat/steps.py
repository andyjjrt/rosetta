"""What members see while the model uses tools."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

# Tool name in weftline.yaml to what it does. None: not worth showing.
TOOL_LABELS: Final[dict[str, str | None]] = {
    "skills.view": None,
    "rosetta.music_search": "🔎 Searching for music",
    "rosetta.music_play": "🎵 Adding to the queue",
    "rosetta.music_skip": "⏭️ Skipping the track",
    "rosetta.music_stop": "⏹️ Stopping the music",
    "rosetta.music_shuffle": "🔀 Shuffling the queue",
    "rosetta.music_set_loop": "🔁 Setting the loop mode",
    "rosetta.music_remove": "🗑️ Removing from the queue",
    "rosetta.music_move": "↕️ Moving a track in the queue",
    "rosetta.music_queue": "📜 Checking the queue",
    "rosetta.mygo_search": "🔎 Looking for the scene",
    "rosetta.mygo_send": "🎞️ Making the GIF",
    "rosetta.discord_read_messages": "💬 Reading messages",
    "rosetta.discord_search_messages": "🔎 Searching messages",
    "rosetta.discord_server_info": "🏠 Looking at the server",
    "rosetta.image_view": "👀 Looking at the picture",
    "rosetta.workspace_upload": "📥 Fetching the file",
    "rosetta.workspace_send": "📤 Sending the file",
    "workspace.run": "💻 Running code",
    "workspace.view": "👀 Checking the picture",
    "workspace.import": "📂 Opening the file",
    "workspace.export": "📦 Packing the file",
    "browser.open": "🌐 Opening a web page",
    "browser.snapshot": "📖 Reading the page",
    "browser.click": "🖱️ Clicking on the page",
    "browser.type": "⌨️ Typing on the page",
    "browser.scroll": "📜 Scrolling the page",
    "browser.screenshot": "👀 Looking at the page",
}
# The arguments that tell members what a step is about; the first one present is
# shown. Everything else stays hidden, above all the IDs that the bot fills in.
TOOL_DETAILS: Final[dict[str, tuple[str, ...]]] = {
    "rosetta.music_search": ("keyword",),
    "rosetta.music_play": ("url",),
    "rosetta.music_set_loop": ("loop",),
    "rosetta.mygo_search": ("text",),
    "rosetta.discord_read_messages": ("channel",),
    "rosetta.discord_search_messages": ("query", "author", "has"),
    # The workspace takes shell commands, its slim version Python code.
    "workspace.run": ("command", "code"),
    "workspace.view": ("path",),
    "workspace.import": ("path",),
    "workspace.export": ("path",),
    "browser.open": ("url",),
    "browser.type": ("text",),
    "browser.scroll": ("direction",),
}
_OTHER_TOOL: Final = "🔧 Using a tool"
_MAX_LINES: Final = 6
_DETAIL_LIMIT: Final = 80


@dataclass(slots=True)
class _Step:
    label: str
    ok: bool | None = None
    code: str | None = None


@dataclass(slots=True)
class Steps:
    """The tool calls of one run, as small grey lines."""

    _calls: dict[str, _Step] = field(default_factory=dict)

    def start(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> bool:
        """Return whether there is something new to show."""
        label = TOOL_LABELS.get(tool, _OTHER_TOOL)
        if label is None:
            return False
        self._calls[call_id] = _Step(label + _detail(tool, arguments))
        return True

    def finish(self, call_id: str, ok: bool, code: str | None = None) -> bool:
        step = self._calls.get(call_id)
        if step is None:
            return False
        step.ok = ok
        step.code = code
        return True

    def summary(self, seconds: float) -> str:
        """Return one line for the finished answer, or nothing without tool calls."""
        count = len(self._calls)
        if count == 0:
            return ""
        line = f"-# 🔧 {count} tool call{'' if count == 1 else 's'}"
        failed = sum(step.ok is False for step in self._calls.values())
        if failed:
            line += f" ({failed} failed)"
        return f"{line} · {_duration(seconds)}"

    def __str__(self) -> str:
        lines = []
        hidden = len(self._calls) - _MAX_LINES
        if hidden > 0:
            lines.append(f"-# +{hidden} earlier")
        for step in list(self._calls.values())[-_MAX_LINES:]:
            mark = {None: "…", True: " ✓", False: " ✗"}[step.ok]
            reason = f" {step.code.replace('_', ' ')}" if step.code else ""
            lines.append(f"-# {step.label}{mark}{reason}")
        return "\n".join(lines)


def _duration(seconds: float) -> str:
    if seconds < 9.95:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest}s" if minutes else f"{rest}s"


def _detail(tool: str, arguments: Mapping[str, Any]) -> str:
    """Return the argument worth showing as inline code, which Discord leaves as is."""
    for name in TOOL_DETAILS.get(tool, ()):
        value = arguments.get(name)
        if not isinstance(value, str):
            continue
        # One line, without characters that end the code or reorder the text.
        clean = "".join(c if c.isprintable() else " " for c in value)
        clean = " ".join(clean.replace("`", "'").split())
        if len(clean) > _DETAIL_LIMIT:
            clean = f"{clean[: _DETAIL_LIMIT - 1]}…"
        if clean:
            return f": `{clean}`"
    return ""
