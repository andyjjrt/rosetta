#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.30,<2", "pyyaml"]
# ///
"""Read-only MCP server exposing skills from a directory.

Copied from plugins/skills/skills.py in lumewarp/weftline (commit e6d0ee5). The
only changes are SKILLS_HOST, so that it can run in its own container, and the
default of SKILLS_DIR. skills.py.lock pins what it installs; after changing the
dependencies above, run `uv lock --script weftline/plugins/skills.py`.

    uv run weftline/plugins/skills.py

Environment:
    SKILLS_DIR   Directory containing skill folders (default: weftline/skills)
    SKILLS_HOST  Address to listen on (default: 127.0.0.1)
    SKILLS_PORT  Port (default: 8002)
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import sys
import weakref
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import NotificationOptions
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from mcp.types import Tool as MCPTool

MAX_FILE_BYTES = 60 * 1024
MAX_CATALOG_CHARS = 15_999
MAX_LISTED_FILES = 100
# Core cuts a tool result at 64 KiB by default. Leaves room for the last two lines.
MAX_REPLY_BYTES = 63 * 1024
POLL_SECONDS = 2.0
NOTIFY_TIMEOUT_SECONDS = 2.0
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True
)


def _log(message: str) -> None:
    print(f"skills: {message}", file=sys.stderr, flush=True)


class FileSafetyError(Exception):
    pass


class SkillInvalidError(Exception):
    pass


def _is_utf8(text: str) -> bool:
    """False for lone surrogates, which cannot be sent: they would break the reply."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _text_result(text: str, *, is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)], isError=is_error
    )


def read_safe_text(root_real: Path, rel_path: str) -> str:
    """Read a regular UTF-8 file inside root_real without blocking on FIFOs."""
    if not rel_path:
        raise FileSafetyError("path must not be empty")
    if "\x00" in rel_path:
        raise FileSafetyError("path contains NUL byte")
    if rel_path.startswith("/") or os.path.isabs(rel_path):
        raise FileSafetyError("absolute paths are not allowed")
    if ".." in PurePosixPath(rel_path).parts or ".." in rel_path.split("\\"):
        raise FileSafetyError("parent directory traversal ('..') is not allowed")

    if any(part.startswith(".") for part in PurePosixPath(rel_path).parts):
        raise FileSafetyError("hidden files are not part of a skill")

    candidate = root_real / rel_path
    # Check non-strict first so broken symlinks pointing outside are refused, not 404.
    if not candidate.resolve(strict=False).is_relative_to(root_real):
        raise FileSafetyError("path escapes skill directory")

    try:
        target = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise FileNotFoundError(rel_path) from None
    except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop, Python < 3.13
        reason = getattr(exc, "strerror", None) or "symlink loop"
        raise FileSafetyError(f"cannot access path: {reason}") from exc

    if not target.is_relative_to(root_real):
        raise FileSafetyError("path escapes skill directory")

    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        raise FileNotFoundError(rel_path) from None
    except OSError as exc:
        raise FileSafetyError(f"cannot open file: {exc.strerror or exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileSafetyError("not a regular file")
        if st.st_size > MAX_FILE_BYTES:
            raise FileSafetyError(f"file exceeds {MAX_FILE_BYTES // 1024} KiB limit")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, MAX_FILE_BYTES + 1 - total):
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise FileSafetyError(
                    f"file exceeds {MAX_FILE_BYTES // 1024} KiB limit"
                )
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)

    if b"\x00" in raw:
        raise FileSafetyError("file appears to be binary (contains NUL bytes)")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise FileSafetyError("file is not valid UTF-8 text") from None


def parse_frontmatter(text: str, folder_name: str) -> tuple[str, str]:
    """Validate agentskills.io YAML frontmatter and return (name, description)."""
    cleaned = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = cleaned.split("\n")
    if not lines or lines[0].rstrip(" \t") != "---":
        raise SkillInvalidError("missing YAML frontmatter")

    end_idx = next(
        (i for i in range(1, len(lines)) if lines[i].rstrip(" \t") == "---"), None
    )
    if end_idx is None:
        raise SkillInvalidError("unclosed YAML frontmatter")

    try:
        data = yaml.safe_load("\n".join(lines[1:end_idx]))
    except Exception:  # noqa: BLE001 - a bad tag can raise nearly anything
        raise SkillInvalidError("invalid YAML frontmatter") from None
    if not isinstance(data, dict):
        raise SkillInvalidError("YAML frontmatter must be a mapping")

    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise SkillInvalidError("missing or non-string name")
    if len(name) > 64 or not SKILL_NAME_RE.fullmatch(name):
        raise SkillInvalidError("invalid name format")
    if name != folder_name:
        raise SkillInvalidError(f"name {name!r} does not match folder {folder_name!r}")

    desc = data.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise SkillInvalidError("missing or empty description")
    if not _is_utf8(desc):
        raise SkillInvalidError("description has characters that are not valid Unicode")
    if len(desc) > 1024:
        raise SkillInvalidError("description exceeds 1024 characters")
    return name, desc


def list_skill_files(skill_real: Path) -> list[str]:
    """Return sorted relative POSIX paths of regular non-hidden files other than SKILL.md."""
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(skill_real, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and _is_utf8(d)
        )
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith(".") or not _is_utf8(fname):
                continue
            full = base / fname
            rel = full.relative_to(skill_real).as_posix()
            if rel == "SKILL.md":
                continue
            try:
                resolved = full.resolve(strict=True)
                if resolved.is_relative_to(skill_real) and stat.S_ISREG(
                    os.stat(resolved).st_mode
                ):
                    files.append(rel)
            except (OSError, RuntimeError):
                continue
    return sorted(files)


def scan_skills(
    skills_dir: Path, logged_errors: dict[str, str] | None = None
) -> dict[str, str]:
    """Scan skills_dir and return {name: description} for valid skills."""
    root_real = skills_dir.resolve(strict=True)
    catalog: dict[str, str] = {}
    errors: dict[str, str] = {}

    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        try:
            skill_real = entry.resolve()
            if not skill_real.is_relative_to(root_real) or skill_real == root_real:
                raise SkillInvalidError("symlink points outside SKILLS_DIR")
            if not skill_real.is_dir():
                continue
            text = read_safe_text(skill_real, "SKILL.md")
            name, desc = parse_frontmatter(text, entry.name)
            catalog[name] = desc
        except FileNotFoundError:
            errors[entry.name] = "missing SKILL.md"
        except (FileSafetyError, SkillInvalidError) as exc:
            errors[entry.name] = str(exc)
        except Exception as exc:  # noqa: BLE001 - one bad folder must not hide the others
            errors[entry.name] = f"cannot read it: {type(exc).__name__}"

    if logged_errors is not None:
        for folder, reason in errors.items():
            if logged_errors.get(folder) != reason:
                _log(f"skipping {folder!r}: {reason}")
                logged_errors[folder] = reason
        for folder in list(logged_errors):
            if folder not in errors:
                del logged_errors[folder]
    return catalog


def _truncate(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] if cap <= 1 else text[: cap - 1].rstrip() + "…"


def build_catalog_description(catalog: dict[str, str]) -> str:
    header = (
        "Read a skill's instructions or one of its bundled files. "
        "A skill only gives instructions; do the work with your other tools. "
        "When a task matches a skill, read it before you start."
    )
    if not catalog:
        return f"{header}\n\nNo skills are currently available."

    items = [(name, " ".join(desc.split())) for name, desc in sorted(catalog.items())]
    prefix = f"{header}\n\nAvailable skills:\n"

    def render(cap: int | None) -> str:
        return prefix + "\n".join(
            f"- {n}: {d if cap is None else _truncate(d, cap)}" for n, d in items
        )

    if len(full := render(None)) <= MAX_CATALOG_CHARS:
        return full

    # Binary search for the largest uniform description cap that fits the budget.
    lo, hi, best = 0, max(len(d) for _, d in items), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(render(mid)) <= MAX_CATALOG_CHARS:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    result = render(best)
    if len(result) <= MAX_CATALOG_CHARS:
        return result
    _log(f"{len(items)} skills are too many: the tool description gets long")
    return prefix + "\n".join(f"- {n}" for n, _ in items)


def view_skill_sync(
    skills_dir: Path, name: str, path: str | None = None
) -> CallToolResult:
    """Read a skill's SKILL.md or one of its files directly from disk."""
    root_real = skills_dir.resolve(strict=True)

    def unknown_skill(detail: str | None = None) -> CallToolResult:
        known = sorted(scan_skills(skills_dir))
        hint = (
            "Known skills: " + ", ".join(known)
            if known
            else "No skills are currently available."
        )
        return _text_result(
            f"{detail or f'Unknown skill {name!r}.'} {hint}", is_error=True
        )

    if len(name) > 64 or not SKILL_NAME_RE.fullmatch(name):
        return unknown_skill()

    entry = skills_dir / name
    if entry.is_symlink() and not entry.resolve(strict=False).is_relative_to(root_real):
        return unknown_skill(f"Refused skill {name!r}: symlink escapes SKILLS_DIR.")
    if not entry.is_dir():
        return unknown_skill()

    try:
        skill_real = entry.resolve(strict=True)
    except OSError:
        return unknown_skill()
    if not skill_real.is_relative_to(root_real) or skill_real == root_real:
        return unknown_skill(f"Refused skill {name!r}: symlink escapes SKILLS_DIR.")

    try:
        skill_md = read_safe_text(skill_real, "SKILL.md")
        parse_frontmatter(skill_md, name)
    except (FileNotFoundError, FileSafetyError, SkillInvalidError):
        return unknown_skill()

    if path is None:
        extras = list_skill_files(skill_real)
        if not extras:
            return _text_result(skill_md)
        lines = [skill_md.rstrip("\n"), "", "---", "Additional files in this skill:"]
        room = MAX_REPLY_BYTES - len("\n".join(lines).encode())
        listed = 0
        for rel in extras[:MAX_LISTED_FILES]:
            room -= len(rel.encode()) + 3
            if room < 0:
                break
            lines.append(f"- {rel}")
            listed += 1
        if listed < len(extras):
            lines.append(f"... and {len(extras) - listed} more files")
        lines.append(f'Read one with this tool: name="{name}", path="<path>".')
        return _text_result("\n".join(lines))

    try:
        return _text_result(read_safe_text(skill_real, path))
    except FileNotFoundError:
        extras = list_skill_files(skill_real)
        more = (
            f" (and {len(extras) - MAX_LISTED_FILES} more)"
            if len(extras) > MAX_LISTED_FILES
            else ""
        )
        hint = (
            f"Available files: {', '.join(extras[:MAX_LISTED_FILES])}{more}"
            if extras
            else "This skill has no additional files."
        )
        return _text_result(
            f"File {path!r} not found in skill {name!r}. {hint}", is_error=True
        )
    except FileSafetyError as exc:
        return _text_result(f"Refused path {path!r}: {exc}", is_error=True)


class SkillsMCP(FastMCP):
    """FastMCP server that tracks sessions and broadcasts skill catalog changes."""

    def __init__(self, skills_dir: Path, port: int, host: str = "127.0.0.1") -> None:
        self.skills_dir = skills_dir
        self._sessions: weakref.WeakSet[Any] = weakref.WeakSet()
        self._logged_errors: dict[str, str] = {}
        self._catalog = scan_skills(skills_dir, self._logged_errors)
        self._description = build_catalog_description(self._catalog)

        super().__init__(
            "skills",
            host=host,
            port=port,
            streamable_http_path="/mcp",
            log_level="WARNING",
        )

        # Declare tools.listChanged=true so MCP clients subscribe to catalog updates.
        orig_init = self._mcp_server.create_initialization_options

        def _create_init_options(
            notification_options: NotificationOptions | None = None,
            experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        ) -> Any:
            opts = notification_options or NotificationOptions()
            opts.tools_changed = True
            return orig_init(opts, experimental_capabilities)

        self._mcp_server.create_initialization_options = _create_init_options

        @self.tool(name="view", description=self._description, annotations=READ_ONLY)
        async def view(name: str, path: str | None = None) -> CallToolResult:
            try:
                return await asyncio.to_thread(
                    view_skill_sync, self.skills_dir, name, path
                )
            except (OSError, RuntimeError, ValueError) as exc:
                # The message of an OSError holds paths of this machine.
                _log(f"cannot read skill {name!r}: {exc}")
                return _text_result("The skill cannot be read.", is_error=True)

    async def list_tools(self) -> list[MCPTool]:
        with contextlib.suppress(ValueError, LookupError):
            if (session := self.get_context().session) is not None:
                self._sessions.add(session)
        tools = await super().list_tools()
        for tool in tools:
            if tool.name == "view":
                tool.description = self._description
        return tools

    async def _notify_session(self, session: Any) -> None:
        try:
            await asyncio.wait_for(
                session.send_tool_list_changed(), timeout=NOTIFY_TIMEOUT_SECONDS
            )
        except Exception:  # noqa: BLE001 — closed or stalled sessions vary by transport
            self._sessions.discard(session)

    async def serve(self) -> None:
        # Not a `lifespan` of FastMCP: that one runs once per session, and the end of
        # one session would stop an update for the others.
        watcher = asyncio.create_task(self._watch_loop())
        try:
            await self.run_streamable_http_async()
        finally:
            watcher.cancel()

    async def _watch_loop(self) -> None:
        failed = False
        while True:
            await asyncio.sleep(POLL_SECONDS)
            try:
                new_catalog = await asyncio.to_thread(
                    scan_skills, self.skills_dir, self._logged_errors
                )
            except Exception as exc:  # noqa: BLE001 - the loop must go on
                if not failed:
                    _log(f"cannot read the skills folder: {exc}")
                failed = True
                continue
            failed = False
            if new_catalog != self._catalog:
                self._catalog = new_catalog
                self._description = build_catalog_description(new_catalog)
                if sessions := list(self._sessions):
                    await asyncio.gather(
                        *(self._notify_session(s) for s in sessions),
                        return_exceptions=True,
                    )


def main() -> None:
    default_dir = Path(__file__).resolve().parents[1] / "skills"
    skills_dir = Path(os.environ.get("SKILLS_DIR", str(default_dir)))
    if not skills_dir.exists() or not skills_dir.is_dir():
        print(
            f"skills: SKILLS_DIR does not exist or is not a directory: {skills_dir}",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)

    raw_port = os.environ.get("SKILLS_PORT", "8002").strip()
    try:
        port = int(raw_port)
        if not (1 <= port <= 65535):
            raise ValueError
    except ValueError:
        print(f"skills: invalid SKILLS_PORT {raw_port!r}", file=sys.stderr, flush=True)
        sys.exit(1)

    host = os.environ.get("SKILLS_HOST", "127.0.0.1").strip()
    server = SkillsMCP(skills_dir, port, host)
    print(
        f"skills: http://{host}:{port}/mcp ({len(server._catalog)} skills)",
        file=sys.stderr,
        flush=True,
    )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(server.serve())


if __name__ == "__main__":
    main()
