# Local Development

Run the bot directly on the host and keep Weftline and Golalink in Docker. The development Compose file has no bot service.

## Prerequisites

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker with the Compose plugin
- Git, because `weftline-plugin` is installed from a git tag
- FFmpeg and ffprobe for MyGO GIFs
- Optional for the MyGO download script: `yt-dlp` and `wget`

The Weftline image is `linux/amd64` only. On another architecture, enable amd64 emulation before starting Compose.

## Start the backing services

```bash
docker compose -f docker-compose.dev.yaml up -d
```

This starts:

| Service | Host address | Purpose |
|---|---|---|
| `golalink` | `127.0.0.1:2333` | First audio node |
| `golalink-2` | `127.0.0.1:2334` | Second audio node |
| `weftline` | `127.0.0.1:18787` | Agent core and MCP client |

Port 18787 avoids Weftline's own development ports on 8787 and 8000-8003. All three ports bind to loopback only.

The Weftline container reaches the bot through `host.docker.internal:8004`. The Compose file adds `host.docker.internal:host-gateway` on Linux, and port 8004 must be free on the host.

## Environment

Copy the example file and set the local values:

```bash
cp .env.example .env
```

The example already points `WEFTLINE_URL` at `ws://127.0.0.1:18787/plugin/v1` and lists both Golalink nodes in `GOLALINK_URLS`. Two values need attention:

```bash
MCP_HOST=0.0.0.0
MCP_ALLOWED_HOSTS=["127.0.0.1", "localhost", "host.docker.internal"]
```

`MCP_HOST=0.0.0.0` makes the bot's MCP server listen on every interface so the Weftline container can reach it. **This exposes port 8004 to every network interface on the machine.** The bearer token and Host allowlist are the only protection. Do this only on a machine you trust, and never expose it to an untrusted network.

The trailing slash in `ROSETTA_MCP_URL` matters. The development Compose file sets:

```text
ROSETTA_MCP_URL=http://host.docker.internal:8004/mcp/
```

Do not change it to `/mcp` without the slash.

Keep `WEFTLINE_TOKEN`, `MCP_BEARER_TOKEN`, and `GOLALINK_PASSWORD` identical between the host `.env` and the Compose services. The Compose file reads the same `.env`.

## Run the bot

```bash
uv sync
uv run python -m rosetta
```

The bot loads `.env` from the current directory. Exported variables take precedence. It exits with status 2 when a required value is missing or invalid, and prints the variable names without their values.

Open `/settings` in a test server, enable the bot, and add a text channel. The bot ignores mentions until the channel is allowed.

## Tests and checks

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

Run a focused test file or directory while working:

```bash
uv run pytest -q tests/settings
```

Pre-commit applies fixes and therefore changes files:

```bash
uv run pre-commit run --all-files
```

Build the documentation with the same strict settings as CI, into a temporary directory so the tracked tree is untouched:

```bash
uv sync --group docs
uv run mkdocs build --strict --site-dir /tmp/rosetta-docs
```

## MyGO locally

Install FFmpeg and ffprobe, then prepare the scene library:

```bash
bash scripts/mygo-ave-preprocess.sh
```

The script writes to `mygo-ave-video/`, which is the default `MYGO_DIR`. See [MyGO videos](mygo-videos.md). The bot starts without the library; MyGO requests return `unavailable` until it exists.

## Stop and reset

```bash
docker compose -f docker-compose.dev.yaml down
```

The development volumes `weftline-dev-data` and the two `golalink-dev-tools-*` volumes stay. Add `-v` to remove them and start with an empty Weftline database:

```bash
docker compose -f docker-compose.dev.yaml down -v
```

## Next

- [Docker Compose production](docker-compose.md)
- [Configuration](../guide/configuration.md)
- [Troubleshooting](../troubleshooting.md)
