"""CLI entry point for running Rosetta (`python -m rosetta`)."""

from __future__ import annotations

import sys

from rosetta.config import ConfigError, load_settings
from rosetta.log import setup_logging


def main() -> int:
    """Load configuration, initialize logging, run the bot, and return exit code."""
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # Configure logging before importing/constructing FastMCP or bot components.
    setup_logging(settings.bot.DEBUG)

    from rosetta.app import run

    return run(settings)


if __name__ == "__main__":
    raise SystemExit(main())
