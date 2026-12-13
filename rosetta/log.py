"""Standard-library logging setup backed by Rich console output."""

from __future__ import annotations

import logging

from rich.logging import RichHandler

_QUIET_LOGGERS = (
    "discord",
    "discord.http",
    "discord.gateway",
    "lava_lyra",
    "httpx",
    "httpcore",
    "uvicorn",
    "uvicorn.access",
    "uvicorn.error",
    "websockets",
    "mcp",
)


def setup_logging(debug: bool) -> None:
    """Configure console logging for Rosetta and quiet noisy third-party libraries."""
    handler = RichHandler(
        rich_tracebacks=True,
        show_path=debug,
        markup=False,
    )
    logging.basicConfig(
        level=logging.WARNING,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[handler],
        force=True,
    )

    rosetta_level = logging.DEBUG if debug else logging.INFO
    logging.getLogger("rosetta").setLevel(rosetta_level)

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
