# Local Development

Run the bot directly on the host and keep Weftline, its skills server, Golalink, the workspace, and the browser in Docker. The development Compose file has no bot service.

## Prerequisites

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker with the Compose plugin
- Git, because `weftline-plugin` is installed from a git tag
- FFmpeg and ffprobe for MyGO GIFs
- KVM (`/dev/kvm`) for the workspace
- Optional for the MyGO download script: `yt-dlp` and `wget`

The Weftline and workspace images are `linux/amd64` only. On another architecture, enable amd64 emulation before starting Compose.

## Start the backing services

Copy `.env.example` to `.env` and fill it in first; Compose stops with an error when a required value is missing. See [Environment](#environment).

```bash
docker compose -f docker-compose.dev.yaml up -d
```

This starts:

| Service | Host address | Purpose |
|---|---|---|
| `golalink` | `127.0.0.1:2333` | Audio node |
| `weftline` | `127.0.0.1:18787` | Agent core and MCP client |
| `skills` | none | Serves `weftline/skills` to the model; see [Skills](docker-compose.md#skills) |
| `workspace` | `127.0.0.1:18001` | Sandbox in which the model runs commands |
| `browser` | none | Browser tools for the model |
| `camofox` | none | The Firefox behind those tools; a 3 GB image |

Ports 18787 and 18001 avoid Weftline's own development ports on 8787 and 8000-8003. All three ports bind to loopback only.

The Weftline container reaches the bot through `host.docker.internal:8004`. The Compose file adds `host.docker.internal:host-gateway` on Linux, and port 8004 must be free on the host.

## Environment

Copy the example file and set the local values:

```bash
cp .env.example .env
```

The example already points `WEFTLINE_URL` at `ws://127.0.0.1:18787/plugin/v1` and lists the Golalink node in `GOLALINK_URLS`. These values need attention:

```bash
MCP_HOST=0.0.0.0
MCP_ALLOWED_HOSTS='["127.0.0.1", "localhost", "host.docker.internal"]'
```

`MCP_HOST=0.0.0.0` makes the bot's MCP server listen on every interface so the Weftline container can reach it. **This exposes port 8004 to every network interface on the machine.** The bearer token and Host allowlist are the only protection. Do this only on a machine you trust, and never expose it to an untrusted network.

The trailing slash in `ROSETTA_MCP_URL` matters. The development Compose file sets:

```text
ROSETTA_MCP_URL=http://host.docker.internal:8004/mcp/
```

Do not change it to `/mcp` without the slash.

Keep `WEFTLINE_TOKEN`, `MCP_BEARER_TOKEN`, and `GOLALINK_PASSWORD` identical between the host `.env` and the Compose services. The Compose file reads the same `.env`.

## Workspace

The model can run shell commands and Python in the `workspace` service through the tool `workspace__run`. Each member has a separate microVM in each channel. It has no network access, and its files stay for 7 days after the last use. Up to 4 VMs run at once, and the container is limited to 5 GB of memory.

Every member who may talk to the assistant can use it. The bot attaches charts and other files from the VM to its answer, up to the server's upload limit; it needs the Attach Files permission. When a member attaches a file, the model can copy it into the VM, up to 25 MB. The model checks its charts with `workspace__view`. The VM has no Chinese, Japanese, or Korean fonts, so charts show such text as boxes.

Set two different tokens and the group that owns `/dev/kvm` in `.env`:

```bash
echo "WORKSPACE_TOKEN=$(openssl rand -hex 24)" >> .env
echo "WORKSPACE_FILES_TOKEN=$(openssl rand -hex 24)" >> .env
echo "KVM_GID=$(stat -c %g /dev/kvm)" >> .env
```

If `docker compose -f docker-compose.dev.yaml logs workspace` shows `workspace startup error`, check that `/dev/kvm` exists and that `KVM_GID` is right. Weftline works without this service; the agent then only lacks the tools.

### workspace-slim

`workspace-slim` is a lighter sandbox: Python only, no shell, and no KVM. Switch to it with a second Compose file:

```bash
docker compose -f docker-compose.dev.yaml -f docker-compose.slim.yaml up -d
```

Go back by leaving the second file out:

```bash
docker compose -f docker-compose.dev.yaml up -d
```

It takes the place of `workspace` under the same name, port, and tokens, so nothing else changes. Files in `/work` stay with the sandbox that made them. Members should start a new conversation after a switch, because the model remembers how it used the other one. `KVM_GID` must still be set in `.env`, but its value is not used.

The production Compose file runs `workspace-slim` as an [optional service](docker-compose.md#optional-services).

## Browser

The model can open and read web pages, click, and type through the `browser__` tools. The service `browser` is a copy of Weftline's own browser plugin; `camofox` runs the actual Firefox. Both share a key from `.env`:

```bash
echo "CAMOFOX_API_KEY=$(openssl rand -hex 24)" >> .env
```

- **Who can use it.** Every member who may talk to the assistant. Page text and screenshots that the model reads are sent to the LLM provider. The prompt forbids logins, purchases, and posts, but nothing enforces that.
- **Separate browsers.** Each member has their own browser in each channel, closed after 3 idle minutes. At most 8 run at once, with about 500 MB each and 6 GB in total. Cookies are deleted about an hour after the last use, or when the container stops.
- **Your network.** The browser does not open private addresses, but scripts on a page can still send requests to them. `camofox` is therefore in a Docker network of its own, away from the other services. It can still reach the host and your local network, including the bot on port 8004, which checks its token. Do not run it on a machine whose network has services without a login that members must not reach.
- **Searching.** Some search engines ask for proof that a visitor is human. The assistant does not solve these checks and uses another site.

Weftline works without these services; the agent then only lacks the tools. In production they are [optional](docker-compose.md#optional-services) too.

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

The development volumes `weftline-dev-data`, `skills-dev-cache`, `browser-dev-cache`, `golalink-dev-tools-1`, and `workspace-dev-data` stay. Add `-v` to remove them and start with an empty Weftline database:

```bash
docker compose -f docker-compose.dev.yaml down -v
```

## Next

- [Docker Compose production](docker-compose.md)
- [Configuration](../guide/configuration.md)
- [Troubleshooting](../troubleshooting.md)
