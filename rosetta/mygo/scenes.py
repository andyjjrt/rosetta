"""Lazy, cached index of MyGO subtitle scenes."""

from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

_DATA_FILE = "data.json"
_MAX_LIMIT = 25


class Scene(BaseModel):
    """A public scene record, safe to return from a tool."""

    model_config = ConfigDict(frozen=True)

    segment_id: int
    text: str
    season: int
    episode: int


@dataclass(frozen=True, slots=True)
class SceneEntry:
    """A validated scene plus the frame range used for GIF rendering."""

    scene: Scene
    frame_start: int
    frame_end: int


@dataclass(frozen=True, slots=True)
class SceneIndex:
    """An immutable snapshot of the validated data file."""

    directory: Path
    entries: tuple[SceneEntry, ...]
    by_id: dict[int, SceneEntry]

    def get(self, segment_id: int) -> SceneEntry | None:
        return self.by_id.get(segment_id)

    def video_path(self, entry: SceneEntry) -> Path:
        return self.directory / f"{entry.scene.season}-{entry.scene.episode}.mp4"

    def search(self, text: str, limit: int) -> tuple[Scene, ...]:
        limit = max(1, min(_MAX_LIMIT, limit))
        needle = _normalise(text)
        ranked: list[tuple[int, int, int, SceneEntry]] = []
        for entry in self.entries:
            haystack = _normalise(entry.scene.text)
            if needle not in haystack:
                continue
            ranked.append(
                (
                    0 if haystack == needle else 1,
                    len(haystack),
                    entry.scene.segment_id,
                    entry,
                )
            )
        ranked.sort(key=lambda item: item[:3])

        existing: dict[Path, bool] = {}
        scenes: list[Scene] = []
        for _, _, _, entry in ranked:
            path = self.video_path(entry)
            if path not in existing:
                existing[path] = path.is_file()
            if existing[path]:
                scenes.append(entry.scene)
                if len(scenes) == limit:
                    break
        return tuple(scenes)


class SceneStore:
    """Loads ``data.json`` on demand and reloads it when the file changes."""

    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)
        self._data_path = self._directory / _DATA_FILE
        self._lock = asyncio.Lock()
        self._index: SceneIndex | None = None
        self._fingerprint: tuple[int, int] | None = None

    async def index(self) -> SceneIndex | None:
        """Return the current index, or ``None`` when the data is unavailable."""
        async with self._lock:
            index, fingerprint = await asyncio.to_thread(self._load)
            self._index = index
            self._fingerprint = fingerprint
            return index

    def _load(self) -> tuple[SceneIndex | None, tuple[int, int] | None]:
        try:
            stat = self._data_path.stat()
        except OSError:
            return None, None

        fingerprint = (stat.st_mtime_ns, stat.st_size)
        if self._index is not None and fingerprint == self._fingerprint:
            return self._index, fingerprint

        try:
            raw = self._data_path.read_text(encoding="utf-8")
            records = json.loads(raw)
        except (OSError, ValueError):
            logger.warning("MyGO data file could not be read")
            return None, None

        if not isinstance(records, list):
            logger.warning("MyGO data file is not a list")
            return None, None

        entries: list[SceneEntry] = []
        by_id: dict[int, SceneEntry] = {}
        for record in records:
            entry = _parse_entry(record)
            if entry is None or entry.scene.segment_id in by_id:
                continue
            entries.append(entry)
            by_id[entry.scene.segment_id] = entry

        if records and not entries:
            logger.warning("MyGO data file has no valid scenes")
            return None, None

        index = SceneIndex(
            directory=self._directory,
            entries=tuple(entries),
            by_id=by_id,
        )
        return index, fingerprint


def _normalise(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _parse_entry(record: Any) -> SceneEntry | None:
    if not isinstance(record, dict):
        return None

    segment_id = _int_field(record, "segment_id")
    season = _int_field(record, "season")
    episode = _int_field(record, "episode")
    frame_start = _int_field(record, "frame_start")
    frame_end = _int_field(record, "frame_end")
    text = record.get("text")

    if segment_id is None or season is None or episode is None:
        return None
    if season < 1 or episode < 1:
        return None
    if frame_start is None or frame_end is None or frame_start < 0:
        return None
    if frame_end < frame_start:
        return None
    if not isinstance(text, str) or not text.strip():
        return None

    return SceneEntry(
        scene=Scene(
            segment_id=segment_id,
            text=text,
            season=season,
            episode=episode,
        ),
        frame_start=frame_start,
        frame_end=frame_end,
    )


def _int_field(record: dict[str, Any], field: str) -> int | None:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
