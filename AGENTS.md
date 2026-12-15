# Repository Guide

## Sources of truth

- This is a Python 3.12 `uv` project. `pyproject.toml` and `uv.lock` are authoritative; keep them synchronized. There is no `requirement.txt`.
- Runtime settings live in `rosetta/config.py`. `load_settings()` is called only from `rosetta/__main__.main()`. Importing a module must not read the environment or `.env`, and tests must not read `.env`: pass `env_file=None` and clear the `BOT_`, `WEFTLINE_`, `GOLALINK_`, `MCP_`, `MUSIC_`, `MYGO_`, `WORKSPACE_`, and `DATA_` variables.
- Prefer executable config over prose: `rosetta/`, `.env.example`, `docker-compose.yml`, `docker-compose.dev.yaml`, `Dockerfile`, `weftline/weftline.yaml`, `weftline/prompts/discord-bot.md`, `weftline/skills/`, `golalink/config.yaml`.
- When adding an environment variable, update `rosetta/config.py`, `.env.example` if operators need it, the Compose files if deployment needs it, and `docs/guide/configuration.md`.

## Commands

```bash
uv sync
uv sync --group docs
uv run python -m rosetta

# Tests
uv run pytest -q
uv run pytest -q tests/settings

# Non-mutating verification
uv run ruff check .
uv run ruff format --check .

# Docs must build into a temporary directory; do not write into site/.
uv run mkdocs build --strict --site-dir /tmp/rosetta-docs

# Local backing services
docker compose -f docker-compose.dev.yaml up -d
docker compose -f docker-compose.dev.yaml down
```

- Pre-commit runs Ruff with `--fix --extend-select I`, then formats. `uv run pre-commit run --all-files` mutates files; use the non-mutating commands when reviewing.
- There is no type-checker config and no test job in CI. Release CI only runs for `v*` tags and builds/pushes the Docker image. `docker-compose.yml` pins that image: before tagging, set the same version there and in `pyproject.toml` (without the beta suffix). Docs CI builds strictly on tags or manual dispatch.
- The Docker build uses `uv sync --frozen --no-dev`; a lockfile mismatch fails the image.

## Module map

- `rosetta/__main__.py`: CLI entry point. Loads settings, configures logging, imports `rosetta.app`, runs the bot. Configuration errors exit with status 2.
- `rosetta/app.py`: `RosettaBot` assembly, startup rollback, shutdown, signal handling, and fatal-error exit codes. This is the composition root.
- `rosetta/music/`: playback. `models.py` holds frozen result models; `nodes.py` parses `GOLALINK_URLS` and connects nodes in the background; `queue.py` owns queue and loop semantics; `player.py` is the `lava-lyra` subclass; `service.py` owns guild sessions, target validation, skip/stop/shuffle/loop, and node recovery.
- `rosetta/chat/`: conversation. `message.py` parses mentions and replies into a `ParsedMessage`; `weftline.py` is the plugin client and run handle; `pending.py` stores active runs and the ID of their answer; `render.py` streams events into Discord messages; `cog.py` is the `on_message` listener and recovery path. `events.py` defines the render events; `steps.py` has the label that members see for each tool, and every tool in `weftline.yaml` needs one; `TOOL_DETAILS` there lists the only arguments that members may see. Never add a bound ID to it.
- `rosetta/settings/`: `/settings`. `policy.py` is the fail-closed guild policy store; `view.py` is the view; `cog.py` is the only slash command, for the bot's owner (`bot.is_owner`).
- `rosetta/mygo/`: scene library and GIFs. `scenes.py` indexes and searches `data.json`; `gif.py` runs ffprobe and ffmpeg; `service.py` resolves channels, renders, sends, and deduplicates.
- `rosetta/tools/`: MCP server. `server.py` defines the seventeen tools; `auth.py` layers Host validation, bearer auth, and path routing; `runtime.py` owns the Uvicorn lifecycle.
- `rosetta/guild.py`: reads and searches messages and describes the server for the model. Search has no discord.py method, so it calls `bot.http.request`.
- `rosetta/workspace.py`: moves files between Discord and the workspace, when the model asks for it. `rosetta/attachments.py`: attachment IDs and contents. `rosetta/images.py`: makes an attached picture, or frames of a GIF, small enough for the model (`image_view`). `rosetta/answers.py`: the one message that answers a member. The first text, tool step, or file creates it (until then only the typing indicator shows); the pending store remembers its ID. Text from the chat cog and files from the tools both go through it.
- `weftline/`: core configuration and prompt. `skills/` holds tool rules that the model reads on demand (`music`, `mygo-gif`, `discord-server`); keep them out of the main prompt. `plugins/skills.py` serves them; `plugins/browser.py` has the browser tools. Both are copies from `lumewarp/weftline`; their headers list the local changes, so keep those few. `golalink/`: audio backend configuration.
- `tests/` mirrors the packages. `tests/tools/test_schema_contract.py` is the guard between `weftline/weftline.yaml` and the live MCP schema.

## Start and stop order

Startup:

1. `main()` loads and validates settings, sets up logging, and enters `app.run`.
2. `setup_hook()` starts music, MyGO, the MCP server, the policy/pending stores and Weftline client, the chat cog, and the `/settings` cog, in that order.
3. Discord login starts after `setup_hook()` returns. Weftline and Golalink may still be connecting; both clients retry in the background.
4. Any setup failure, or a stop during setup, rolls back the started components in reverse order and re-raises.

Shutdown:

1. Chat cog (stop accepting messages and cancel tracked tasks; keep pending Weftline runs).
2. Weftline client.
3. MCP server.
4. MyGO.
5. Music.
6. Discord.

Each step has its own time limit; together they stay under 8 seconds, because Docker kills the container after 10. Errors are logged and shutdown continues. `close()` is idempotent. Fatal Weftline or MCP errors, a Discord login failure, or a missing privileged intent set exit code 1 so the container can restart.

`/settings` is the only application command. `process_commands` is disabled, so there are no prefix commands and no `on_message` command parsing besides the chat listener.

## Traps

- `lava-lyra==2.0.0` is pinned because `RosettaPlayer` overrides private methods (`_dispatch_event`, `_swap_node`) and relies on their current behavior. Do not bump it without running the playback and node-recovery tests.
- Golalink rejects the old `pluginFilters` request with HTTP 400 (`plugin filters are not installed`). Do not add that filter back; it makes every play fail.
- Every `bind` key in `weftline/weftline.yaml` must exist in the matching MCP tool schema. If one does not, Weftline drops the entire tool silently and only logs a line. Run `uv run pytest -q tests/tools/test_schema_contract.py` after changing a tool signature or the YAML. Bound IDs are filled by the bot; never accept them from the model.
- Weftline does not notice a bot restart, because the MCP server is stateless. It reads the tool list again every 60 seconds, so a new or changed tool can be `unavailable` for a minute. A new entry in `weftline/weftline.yaml` needs a Weftline restart.
- Weftline keeps subscriptions in its database. When `SUBSCRIPTION_FILTER` in `rosetta/chat/weftline.py` changes, change `SUBSCRIPTION` too, or the bot stops at start with `conflict`. Tests with an empty database do not show this.
- The `workspace` tool server is optional. Development runs the VM version, production and `docker-compose.slim.yaml` the Python-only one, so the prompt must not assume a shell. Its `session_id` must stay bound to `core.session_id`; it decides whose files the model sees.
- The browser (`browser` and `camofox`) is optional too. In production both it and the workspace are Compose profiles. Compose checks `${VAR:?}` even for a profile that is off, so their secrets use `${VAR:-}` there. Keep `camofox` in its own network: it refuses private addresses only for opening a page, not for requests from a page's scripts. Its tools need the same `session_id` bind.
- `MCP_PATH` must not end with `/`, but keep the `/` at the end of the Weftline MCP URL. The bot answers both forms without a redirect, because a redirect would lose the token: `MCP_PATH=/mcp` and `ROSETTA_MCP_URL=http://rosetta:8004/mcp/`.
- The bot's MCP stack validates `Host` before the bearer token. Production Compose uses `MCP_ALLOWED_HOSTS=["rosetta"]`; local development needs `host.docker.internal`. FastMCP's own DNS-rebinding check is disabled only because the outer `TrustedHostMiddleware` and bearer middleware remain load-bearing.
- `./.gitignore` must keep `/music/` anchored. An unanchored `music/` would also ignore `rosetta/music/`.
- The Weftline `0.1.1` image is `linux/amd64` only. Do not assume it starts on an arm64 host.
- MyGO calls FFmpeg with an argument array, never a shell. Missing `data.json` or videos is not a startup failure; tools return `unavailable`. Renders are capped at 300 frames, two at a time, with a 45 second renderer timeout and a 90 second service budget.
- The guild policy store fails closed, never overwrites a file it cannot read or parse, writes atomically, and does file work in a worker thread. `allows()` must never raise.
- User text is untrusted. Quoted messages are data, not instructions; quote delimiters are escaped. Every outbound Discord edit or send uses `AllowedMentions.none()`. Do not log user text, track titles, or secrets, and never show provider errors in Discord. The error code and message of a failed Weftline run are logged, because operators need them.
- A message that is only a reset word (`RESET_WORDS` in `rosetta/chat/cog.py`) from the bot's owner calls `session.reset` instead of starting a run. It cannot be an MCP tool: Weftline refuses the reset while a run is active.
- In both Compose files, Golalink needs an executable `/tmp` of at least 125 MB per yt-dlp run, and Node stays hidden from it: with Node, yt-dlp gets YouTube audio URLs that answer HTTP 403.
- The bot can see channels that a member cannot. `GuildReader._target` lets only the bot's owner leave the current channel, and checks this before it looks a channel up. Keep message links and `everywhere` behind the same check. Search results from other channels are dropped again after Discord filtered them.
- Music has one player per guild. Validate the target (user in the requested voice channel, bot permissions, node availability, channel conflict) before any side effect. There is no volume normalization.
- Async tests use `@pytest.mark.anyio` on the asyncio backend. Do not add real sleeps over 0.2 seconds; inject intervals, timeouts, and retry delays.
