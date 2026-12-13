"""Tests for lazy scene loading and subtitle search."""

from __future__ import annotations

from pathlib import Path

import pytest

from rosetta.mygo.scenes import SceneStore

from .helpers import create_scene_dir, record, write_data

RECORDS = [
    record(0, "Hello World", season=1, episode=1),
    record(1, "HELLO", season=1, episode=2),
    record(2, "Ｈｅｌｌｏ　ｗｏｒｌｄ", season=2, episode=3),
    record(3, "world hello", season=1, episode=4),
    record(4, "Hello there", season=1, episode=5),
    record(5, "H e l l o", season=1, episode=6),
    record(6, "hello world!", season=1, episode=7),
]


@pytest.mark.anyio
async def test_search_normalises_and_ranks(tmp_path: Path) -> None:
    store = SceneStore(create_scene_dir(tmp_path / "mygo", RECORDS))
    index = await store.index()
    assert index is not None

    assert [scene.segment_id for scene in index.search("hello", 10)] == [
        1,
        5,
        0,
        2,
        3,
        4,
        6,
    ]
    assert [
        scene.segment_id for scene in index.search("ＨＥＬＬＯ　ＷＯＲＬＤ", 10)
    ] == [0, 2, 6]
    assert [scene.segment_id for scene in index.search("h e l l o", 10)] == [
        1,
        5,
        0,
        2,
        3,
        4,
        6,
    ]


@pytest.mark.anyio
async def test_search_limit_is_clamped(tmp_path: Path) -> None:
    store = SceneStore(create_scene_dir(tmp_path / "mygo", RECORDS))
    index = await store.index()
    assert index is not None

    assert [scene.segment_id for scene in index.search("hello", 2)] == [1, 5]
    assert [scene.segment_id for scene in index.search("hello", 0)] == [1]
    assert len(index.search("hello", 100)) == 7

    many = [
        record(segment_id, f"scene {segment_id}", episode=segment_id + 1)
        for segment_id in range(30)
    ]
    many_index = await SceneStore(create_scene_dir(tmp_path / "many", many)).index()
    assert many_index is not None
    assert len(many_index.search("", 100)) == 25


@pytest.mark.anyio
async def test_search_skips_missing_videos(tmp_path: Path) -> None:
    directory = create_scene_dir(tmp_path / "mygo", RECORDS)
    (directory / "1-1.mp4").unlink()

    index = await SceneStore(directory).index()
    assert index is not None
    assert [scene.segment_id for scene in index.search("hello", 10)] == [
        1,
        5,
        2,
        3,
        4,
        6,
    ]


@pytest.mark.anyio
async def test_missing_data_is_unavailable_until_created(tmp_path: Path) -> None:
    directory = tmp_path / "mygo"
    directory.mkdir()
    store = SceneStore(directory)

    assert await store.index() is None

    write_data(directory, [record(1, "later")])
    (directory / "1-1.mp4").touch()
    index = await store.index()
    assert index is not None
    assert [scene.segment_id for scene in index.search("later", 10)] == [1]


@pytest.mark.anyio
async def test_broken_data_is_unavailable_until_fixed(tmp_path: Path) -> None:
    directory = tmp_path / "mygo"
    directory.mkdir()
    store = SceneStore(directory)
    (directory / "data.json").write_text("{not json", encoding="utf-8")

    assert await store.index() is None

    write_data(directory, [record(1, "fixed")])
    (directory / "1-1.mp4").touch()
    index = await store.index()
    assert index is not None
    assert [scene.segment_id for scene in index.search("fixed", 10)] == [1]


@pytest.mark.anyio
async def test_data_reloads_when_file_changes(tmp_path: Path) -> None:
    directory = create_scene_dir(tmp_path / "mygo", [record(1, "before")])
    store = SceneStore(directory)
    first = await store.index()
    assert first is not None
    assert first.search("before", 10)

    write_data(directory, [record(1, "after"), record(2, "second")])
    (directory / "1-2.mp4").touch()
    second = await store.index()
    assert second is not None
    assert not second.search("before", 10)
    assert [scene.segment_id for scene in second.search("after", 10)] == [1]


@pytest.mark.anyio
async def test_data_with_only_invalid_records_is_unavailable(tmp_path: Path) -> None:
    directory = tmp_path / "mygo"
    write_data(directory, ["junk", {"segment_id": 1}])

    assert await SceneStore(directory).index() is None

    write_data(directory, [record(1, "fixed")])
    (directory / "1-1.mp4").touch()
    index = await SceneStore(directory).index()
    assert index is not None
    assert [scene.segment_id for scene in index.search("fixed", 10)] == [1]


@pytest.mark.anyio
async def test_invalid_records_are_skipped(tmp_path: Path) -> None:
    duplicate = record(1, "duplicate")
    boolean_id = record(4, "boolean")
    boolean_id["segment_id"] = True
    records = [
        record(1, "valid"),
        record(3, "bad frames", frame_start=10, frame_end=5),
        boolean_id,
        duplicate,
        record(5, "negative season", season=0),
        "junk",
    ]
    index = await SceneStore(
        create_scene_dir(
            tmp_path / "mygo",
            records,
            videos={(1, 1)},
        )
    ).index()

    assert index is not None
    assert [scene.segment_id for scene in index.search("valid", 10)] == [1]
    assert not index.search("duplicate", 10)
    assert index.get(3) is None
    assert index.get(4) is None
    assert index.get(5) is None
