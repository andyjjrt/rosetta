"""Pure synchronous music playback queue."""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from rosetta.music.models import LoopMode


@dataclass(frozen=True, slots=True)
class QueueSnapshot[T]:
    now_playing: T | None
    upcoming: tuple[T, ...]
    loop: LoopMode


class MusicQueue[T]:
    """Queue storing the active track, upcoming tracks, and loop mode."""

    def __init__(self) -> None:
        self._now_playing: T | None = None
        self._upcoming: deque[T] = deque()
        self._loop: LoopMode = LoopMode.OFF

    @property
    def now_playing(self) -> T | None:
        return self._now_playing

    @property
    def upcoming(self) -> tuple[T, ...]:
        return tuple(self._upcoming)

    @property
    def loop(self) -> LoopMode:
        return self._loop

    def __len__(self) -> int:
        return len(self._upcoming)

    def enqueue(self, tracks: Sequence[T], *, top: bool = False) -> int:
        if not tracks:
            return 0
        if top:
            for track in reversed(tracks):
                self._upcoming.appendleft(track)
        else:
            self._upcoming.extend(tracks)
        return len(tracks)

    def remove(self, positions: Sequence[int]) -> tuple[T, ...]:
        """Remove upcoming tracks by position, where 1 plays next.

        Raise IndexError and remove nothing if one of them does not exist.
        """
        items = list(self._upcoming)
        chosen = {self._index(position) for position in positions}
        self._upcoming = deque(t for i, t in enumerate(items) if i not in chosen)
        return tuple(items[i] for i in sorted(chosen))

    def move(self, position: int, to: int) -> tuple[T, int]:
        """Move an upcoming track and return it with its new position.

        A target past the end means the end. Raise IndexError if there is no track.
        """
        index = self._index(position)
        track = self._upcoming[index]
        del self._upcoming[index]
        target = min(max(to, 1), len(self._upcoming) + 1)
        self._upcoming.insert(target - 1, track)
        return track, target

    def _index(self, position: int) -> int:
        if not 1 <= position <= len(self._upcoming):
            raise IndexError(position)
        return position - 1

    def shuffle(self) -> None:
        items = list(self._upcoming)
        random.shuffle(items)
        self._upcoming = deque(items)

    def set_loop(self, mode: LoopMode) -> None:
        self._loop = mode

    def clear(self) -> None:
        self._now_playing = None
        self._upcoming.clear()
        self._loop = LoopMode.OFF

    def snapshot(self) -> QueueSnapshot[T]:
        return QueueSnapshot(
            now_playing=self._now_playing,
            upcoming=tuple(self._upcoming),
            loop=self._loop,
        )

    def restore(self, snapshot: QueueSnapshot[T]) -> None:
        self._now_playing = snapshot.now_playing
        self._upcoming = deque(snapshot.upcoming)
        self._loop = snapshot.loop

    def advance(self, *, force: bool = False, failed: bool = False) -> T | None:
        """Move to the next track according to loop mode and flags."""
        current = self._now_playing

        if current is None:
            self._now_playing = self._upcoming.popleft() if self._upcoming else None
            return self._now_playing

        if failed:
            self._now_playing = self._upcoming.popleft() if self._upcoming else None
            return self._now_playing

        if self._loop is LoopMode.ONE and not force:
            return current

        if self._loop is LoopMode.QUEUE:
            self._upcoming.append(current)
            self._now_playing = self._upcoming.popleft()
            return self._now_playing

        self._now_playing = self._upcoming.popleft() if self._upcoming else None
        return self._now_playing
