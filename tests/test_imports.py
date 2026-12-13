"""Verify importing Rosetta modules has no side effects and requires no environment."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_import_all_rosetta_modules_in_clean_env(tmp_path: Path) -> None:
    script = f"""
import importlib
import pkgutil
import sys

sys.path.insert(0, {str(REPO_ROOT)!r})

import rosetta

imported = [rosetta.__name__]
for module_info in pkgutil.walk_packages(rosetta.__path__, prefix=rosetta.__name__ + "."):
    importlib.import_module(module_info.name)
    imported.append(module_info.name)

assert "rosetta.config" in imported
assert "rosetta.log" in imported
assert "rosetta.music.models" in imported
print("\\n".join(sorted(imported)))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Clean import failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


@pytest.mark.anyio
async def test_anyio_uses_asyncio_backend() -> None:
    import asyncio

    loop = asyncio.get_running_loop()
    assert loop.is_running()
