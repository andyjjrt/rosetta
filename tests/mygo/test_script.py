"""Tests for the MyGO video preprocess script."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "mygo-ave-preprocess.sh"
FAKE_DATA = '[{"segment_id": 0, "text": "scene"}]'
FAIL_URL = "https://youtu.be/RONGNWb7OpQ"


def write_executable(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\nset -u\n" + body, encoding="utf-8")
    path.chmod(0o755)


def make_layout(tmp_path: Path) -> Path:
    layout = tmp_path / "repo"
    (layout / "scripts").mkdir(parents=True)
    (layout / "mygo-ave-video").mkdir()
    shutil.copy(SCRIPT, layout / "scripts" / SCRIPT.name)
    return layout


def make_fakes(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    log_dir = tmp_path / "logs"
    bin_dir.mkdir()
    log_dir.mkdir()

    write_executable(
        bin_dir / "yt-dlp",
        """
printf '%s\\n' "$*" >> "${FAKE_LOG}/yt-dlp.log"
url=$1
output=""
while (( $# )); do
  if [[ "$1" == "-o" ]]; then
    output=$2
    shift 2
  else
    shift
  fi
done
[[ -n "$output" ]] || exit 2
if [[ -n "${FAKE_FAIL_URL:-}" && "$url" == "$FAKE_FAIL_URL" ]]; then
  printf 'partial' > "$output"
  exit 1
fi
printf 'video:%s' "$url" > "$output"
""",
    )
    write_executable(
        bin_dir / "ffmpeg",
        """
printf '%s\\n' "$*" >> "${FAKE_LOG}/ffmpeg.log"
input=""
output=""
while (( $# )); do
  if [[ "$1" == "-i" ]]; then
    input=$2
    shift 2
  else
    output=$1
    shift
  fi
done
[[ -n "$input" && -n "$output" ]] || exit 2
cp -- "$input" "$output"
""",
    )
    write_executable(
        bin_dir / "wget",
        """
printf '%s\\n' "$*" >> "${FAKE_LOG}/wget.log"
output=""
while (( $# )); do
  if [[ "$1" == "-O" ]]; then
    output=$2
    shift 2
  else
    shift
  fi
done
[[ -n "$output" ]] || exit 2
printf '%s' "${FAKE_DATA_JSON:-[]}" > "$output"
""",
    )
    return bin_dir, log_dir


def script_env(
    bin_dir: Path,
    log_dir: Path,
    **extra: str,
) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["FAKE_LOG"] = str(log_dir)
    env["FAKE_DATA_JSON"] = FAKE_DATA
    env.update(extra)
    return env


def run_script(
    layout: Path,
    env: dict[str, str],
    cwd: Path,
    *,
    bash: str = "bash",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [bash, str(layout / "scripts" / SCRIPT.name)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def expected_names() -> set[str]:
    names = {f"1-{episode}.mp4" for episode in range(1, 14)}
    names |= {f"2-{episode}.mp4" for episode in range(1, 14)}
    names.add("data.json")
    return names


def test_downloads_the_full_episode_set(tmp_path: Path) -> None:
    layout = make_layout(tmp_path)
    bin_dir, log_dir = make_fakes(tmp_path)
    work = layout / "mygo-ave-video"
    run_dir = tmp_path / "elsewhere"
    run_dir.mkdir()

    result = run_script(layout, script_env(bin_dir, log_dir), run_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert {path.name for path in work.iterdir()} == expected_names()
    assert (work / "data.json").read_text(encoding="utf-8") == FAKE_DATA
    assert len((log_dir / "yt-dlp.log").read_text().splitlines()) == 24
    ffmpeg_calls = (log_dir / "ffmpeg.log").read_text().splitlines()
    assert len(ffmpeg_calls) == 3
    assert "00:23:50" in ffmpeg_calls[0]
    assert "00:47:30" in ffmpeg_calls[1]
    assert "00:47:30" in ffmpeg_calls[2]


def test_second_run_downloads_nothing_and_keeps_files(tmp_path: Path) -> None:
    layout = make_layout(tmp_path)
    bin_dir, log_dir = make_fakes(tmp_path)
    work = layout / "mygo-ave-video"
    run_dir = tmp_path / "elsewhere"
    run_dir.mkdir()
    env = script_env(bin_dir, log_dir)
    first = run_script(layout, env, run_dir)
    assert first.returncode == 0, first.stdout + first.stderr

    (work / "1-5.mp4").write_text("sentinel", encoding="utf-8")
    snapshot = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in work.glob("*.mp4")
    }
    downloads_before = len((log_dir / "yt-dlp.log").read_text().splitlines())

    second = run_script(layout, env, run_dir)

    assert second.returncode == 0, second.stdout + second.stderr
    assert len((log_dir / "yt-dlp.log").read_text().splitlines()) == downloads_before
    assert (work / "1-5.mp4").read_text(encoding="utf-8") == "sentinel"
    assert {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in work.glob("*.mp4")
    } == snapshot


def test_failed_episode_leaves_no_partial_file(tmp_path: Path) -> None:
    layout = make_layout(tmp_path)
    bin_dir, log_dir = make_fakes(tmp_path)
    work = layout / "mygo-ave-video"
    run_dir = tmp_path / "elsewhere"
    run_dir.mkdir()
    env = script_env(bin_dir, log_dir, FAKE_FAIL_URL=FAIL_URL)

    result = run_script(layout, env, run_dir)

    assert result.returncode != 0
    assert "Failed:" in result.stderr
    assert "2-7.mp4" in result.stderr
    assert not (work / "2-7.mp4").exists()
    assert (work / "2-8.mp4").exists()
    assert (work / "2-13.mp4").exists()
    assert (work / "1-1.mp4").exists()
    assert (work / "1-2.mp4").exists()
    assert (work / "1-3.mp4").exists()
    assert (work / "data.json").exists()
    assert [path.name for path in work.iterdir() if path.name.startswith(".")] == []


def test_missing_programs_are_reported(tmp_path: Path) -> None:
    layout = make_layout(tmp_path)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    env = os.environ.copy()
    env["PATH"] = str(empty_bin)
    bash = shutil.which("bash")
    assert bash is not None

    result = run_script(layout, env, tmp_path, bash=bash)

    assert result.returncode == 1
    assert "Missing required program(s)" in result.stderr
    assert "yt-dlp" in result.stderr
    assert "ffmpeg" in result.stderr
    assert "wget" in result.stderr
