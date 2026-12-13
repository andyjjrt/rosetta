"""Tests for the ffmpeg GIF renderer."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from rosetta.mygo.gif import GifRenderer, GifRenderError, GifTooLarge


def install_executable(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\nset -u\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def prepend_path(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def wait_for_file(path: Path, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if path.exists():
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"timed out waiting for {path}")


@pytest.mark.anyio
async def test_render_produces_a_real_gif(
    sample_video: Path,
    tmp_path: Path,
) -> None:
    renderer = GifRenderer(timeout=30)
    data = await renderer.render(
        sample_video,
        frame_start=0,
        frame_end=19,
        resolution=240,
        max_bytes=10_000_000,
    )

    assert data.startswith((b"GIF87a", b"GIF89a"))
    gif_path = tmp_path / "out.gif"
    gif_path.write_bytes(data)
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height",
            "-of",
            "json",
            str(gif_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert stream["codec_name"] == "gif"
    assert stream["height"] == 240
    assert stream["width"] == 240


@pytest.mark.anyio
async def test_render_caps_the_clip_at_300_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args_file = tmp_path / "ffmpeg.args"
    install_executable(
        bin_dir,
        "ffprobe",
        'printf \'{"streams":[{"r_frame_rate":"10/1"}]}\'\n',
    )
    install_executable(
        bin_dir,
        "ffmpeg",
        'printf "%s\\n" "$*" > "$ARGS_FILE"\nprintf "GIF89a"\n',
    )
    prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("ARGS_FILE", str(args_file))

    renderer = GifRenderer(timeout=5)
    data = await renderer.render(
        tmp_path / "video.mp4",
        frame_start=0,
        frame_end=9_999,
        resolution=160,
        max_bytes=1_000_000,
    )

    assert data == b"GIF89a"
    arguments = args_file.read_text(encoding="utf-8")
    assert "end_frame=300" in arguments
    assert "-vframes 300" in arguments


@pytest.mark.anyio
async def test_missing_ffprobe_is_a_render_error(tmp_path: Path) -> None:
    renderer = GifRenderer(ffprobe=str(tmp_path / "missing-ffprobe"))

    with pytest.raises(GifRenderError):
        await renderer.render(
            tmp_path / "video.mp4",
            frame_start=0,
            frame_end=9,
            resolution=240,
            max_bytes=1_000_000,
        )


@pytest.mark.anyio
async def test_at_most_two_renders_run_at_once(tmp_path: Path) -> None:
    class TrackingRenderer(GifRenderer):
        def __init__(self) -> None:
            super().__init__(timeout=5, max_concurrent=2)
            self.active = 0
            self.max_active = 0
            self.started = 0
            self.two_started = asyncio.Event()
            self.release = asyncio.Event()

        async def _probe(self, video: Path) -> float:
            self.started += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.active == 2:
                self.two_started.set()
            await self.release.wait()
            self.active -= 1
            return 10.0

        async def _encode(self, *args: object, **kwargs: object) -> bytes:
            return b"GIF89a"

    renderer = TrackingRenderer()
    tasks = [
        asyncio.create_task(
            renderer.render(
                tmp_path / f"{index}.mp4",
                frame_start=0,
                frame_end=9,
                resolution=160,
                max_bytes=1_000,
            )
        )
        for index in range(3)
    ]
    await asyncio.wait_for(renderer.two_started.wait(), timeout=1)
    await asyncio.sleep(0)
    assert renderer.started == 2

    renderer.release.set()
    results = await asyncio.gather(*tasks)

    assert results == [b"GIF89a", b"GIF89a", b"GIF89a"]
    assert renderer.started == 3
    assert renderer.max_active == 2


@pytest.mark.anyio
async def test_timeout_kills_ffprobe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "ffprobe.pid"
    install_executable(
        bin_dir,
        "ffprobe",
        'printf "%s" "$$" > "$PID_FILE"\nexec sleep 30\n',
    )
    prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("PID_FILE", str(pid_file))

    renderer = GifRenderer(timeout=1.0)
    with pytest.raises(GifRenderError, match="timed out"):
        await renderer.render(
            tmp_path / "video.mp4",
            frame_start=0,
            frame_end=9,
            resolution=240,
            max_bytes=1_000_000,
        )

    assert not pid_is_alive(int(pid_file.read_text(encoding="utf-8")))


@pytest.mark.anyio
async def test_cancellation_kills_ffmpeg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "ffmpeg.pid"
    install_executable(
        bin_dir,
        "ffprobe",
        'printf \'{"streams":[{"r_frame_rate":"10/1"}]}\'\n',
    )
    install_executable(
        bin_dir,
        "ffmpeg",
        'printf "%s" "$$" > "$PID_FILE"\nexec sleep 30\n',
    )
    prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("PID_FILE", str(pid_file))

    renderer = GifRenderer(timeout=30)
    task = asyncio.create_task(
        renderer.render(
            tmp_path / "video.mp4",
            frame_start=0,
            frame_end=9,
            resolution=240,
            max_bytes=1_000_000,
        )
    )
    await wait_for_file(pid_file)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not pid_is_alive(int(pid_file.read_text(encoding="utf-8")))


@pytest.mark.anyio
async def test_oversized_output_is_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "ffmpeg.pid"
    install_executable(
        bin_dir,
        "ffprobe",
        'printf \'{"streams":[{"r_frame_rate":"10/1"}]}\'\n',
    )
    install_executable(
        bin_dir,
        "ffmpeg",
        'printf "%s" "$$" > "$PID_FILE"\nhead -c 5000 /dev/zero\nexec sleep 30\n',
    )
    prepend_path(monkeypatch, bin_dir)
    monkeypatch.setenv("PID_FILE", str(pid_file))

    renderer = GifRenderer(timeout=30)
    with pytest.raises(GifTooLarge):
        await asyncio.wait_for(
            renderer.render(
                tmp_path / "video.mp4",
                frame_start=0,
                frame_end=9,
                resolution=240,
                max_bytes=100,
            ),
            timeout=5,
        )

    assert not pid_is_alive(int(pid_file.read_text(encoding="utf-8")))
