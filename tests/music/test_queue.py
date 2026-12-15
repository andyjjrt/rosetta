"""Unit tests for rosetta.music.queue."""

from __future__ import annotations

import pytest

from rosetta.music.models import LoopMode
from rosetta.music.queue import MusicQueue


def test_off_mode_natural_end_and_skip() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B"])

    assert q.advance() == "A"
    assert q.now_playing == "A"
    assert q.upcoming == ("B",)

    assert q.advance(force=False) == "B"
    assert q.now_playing == "B"
    assert q.upcoming == ()

    assert q.advance(force=True) is None
    assert q.now_playing is None
    assert q.upcoming == ()


def test_one_mode_repeats_on_natural_end_and_advances_on_skip() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B"])
    q.set_loop(LoopMode.ONE)

    assert q.advance() == "A"
    assert q.advance(force=False) == "A"
    assert q.upcoming == ("B",)

    assert q.advance(force=True) == "B"
    assert q.now_playing == "B"
    assert q.upcoming == ()

    assert q.advance(force=True) is None
    assert q.now_playing is None


def test_queue_mode_rotates_and_never_inserts_none() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B"])
    q.set_loop(LoopMode.QUEUE)

    # First advance when nothing was playing must not rotate None into upcoming.
    assert q.advance() == "A"
    assert q.upcoming == ("B",)
    assert None not in q.upcoming

    assert q.advance(force=False) == "B"
    assert q.upcoming == ("A",)

    assert q.advance(force=False) == "A"
    assert q.upcoming == ("B",)

    # Skip in QUEUE rotates current to back as well.
    assert q.advance(force=True) == "B"
    assert q.upcoming == ("A",)


def test_queue_mode_single_track_repeats() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["Solo"])
    q.set_loop(LoopMode.QUEUE)

    assert q.advance() == "Solo"
    assert q.upcoming == ()
    assert q.advance(force=False) == "Solo"
    assert q.upcoming == ()


def test_failed_track_is_not_repeated_or_rotated() -> None:
    for mode in (LoopMode.OFF, LoopMode.ONE, LoopMode.QUEUE):
        q: MusicQueue[str] = MusicQueue()
        q.enqueue(["Bad", "Good"])
        q.set_loop(mode)

        assert q.advance() == "Bad"
        assert q.advance(failed=True) == "Good"
        assert "Bad" not in q.upcoming
        assert q.advance(failed=True) is None
        assert q.now_playing is None
        assert q.upcoming == ()


def test_enqueue_top_preserves_order_and_clear_resets() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B"])
    q.enqueue(["X", "Y"], top=True)
    assert q.upcoming == ("X", "Y", "A", "B")

    q.set_loop(LoopMode.QUEUE)
    q.advance()
    q.clear()
    assert q.now_playing is None
    assert q.upcoming == ()
    assert q.loop is LoopMode.OFF


def test_remove_takes_all_positions_from_the_same_listing() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["now", "A", "B", "C", "D"])
    q.advance()

    assert q.remove([3, 1, 3]) == ("A", "C")
    assert q.upcoming == ("B", "D")
    for bad in ([1, 3], [0], [-1]):
        with pytest.raises(IndexError):
            q.remove(bad)
    assert q.upcoming == ("B", "D")
    assert q.now_playing == "now"


def test_move_reaches_both_ends() -> None:
    q: MusicQueue[str] = MusicQueue()
    q.enqueue(["A", "B", "C"])

    assert q.move(3, 1) == ("C", 1)
    assert q.upcoming == ("C", "A", "B")
    assert q.move(1, 99) == ("C", 3)
    assert q.upcoming == ("A", "B", "C")
    assert q.move(1, 2) == ("A", 2)
    assert q.upcoming == ("B", "A", "C")
    with pytest.raises(IndexError):
        q.move(4, 1)
