"""What members see while the model uses tools."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

# Tool name in weftline.yaml to what it does. None: not worth showing.
TOOL_LABELS: Final[dict[str, str | None]] = {
    "skills.view": None,
    "rosetta.music_search": "🔎 Searching for music",
    "rosetta.music_play": "🎵 Adding to the queue",
    "rosetta.music_skip": "⏭️ Skipping the track",
    "rosetta.music_stop": "⏹️ Stopping the music",
    "rosetta.music_shuffle": "🔀 Shuffling the queue",
    "rosetta.music_set_loop": "🔁 Setting the loop mode",
    "rosetta.music_queue": "📜 Checking the queue",
    "rosetta.mygo_search": "🔎 Looking for the scene",
    "rosetta.mygo_send": "🎞️ Making the GIF",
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
_OTHER_TOOL: Final = "🔧 Using a tool"
_MAX_LINES: Final = 6


@dataclass(slots=True)
class _Step:
    label: str
    ok: bool | None = None


@dataclass(slots=True)
class Steps:
    """The tool calls of one run, as small grey lines."""

    _calls: dict[str, _Step] = field(default_factory=dict)

    def start(self, call_id: str, tool: str) -> bool:
        """Return whether there is something new to show."""
        label = TOOL_LABELS.get(tool, _OTHER_TOOL)
        if label is None:
            return False
        self._calls[call_id] = _Step(label)
        return True

    def finish(self, call_id: str, ok: bool) -> bool:
        step = self._calls.get(call_id)
        if step is None:
            return False
        step.ok = ok
        return True

    def __str__(self) -> str:
        lines = []
        for step in list(self._calls.values())[-_MAX_LINES:]:
            mark = {None: "…", True: " ✓", False: " ✗"}[step.ok]
            lines.append(f"-# {step.label}{mark}")
        return "\n".join(lines)
