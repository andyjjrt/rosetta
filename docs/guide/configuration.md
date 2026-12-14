# Configuration

The bot reads all settings in `rosetta/config.py` through `load_settings()`. `rosetta/__main__.py` calls that function once at startup, after which the settings objects are frozen. Importing a module does not read the environment.

Values come from exported environment variables and, when the bot runs from the repository, from `.env` in the current working directory. Exported variables take precedence over `.env`. Compose injects the values listed in `docker-compose.yml` directly, so there is no `.env` inside the container.

Invalid settings stop startup: the bot prints the variable names and a short reason, never the supplied values, and exits with status 2. Secrets use `SecretStr` and are not included in `repr()`.

## Bot variables

| Variable | Default | Rules and meaning |
|---|---|---|
| `BOT_TOKEN` | required | Discord bot token. Must not be empty after trimming. |
| `BOT_DEBUG` | `false` | Set to `true` for debug logging. |
| `WEFTLINE_URL` | `ws://127.0.0.1:8787/plugin/v1` | WebSocket URL for the Weftline plugin endpoint. Scheme must be `ws` or `wss`; a host is required; the port must be valid when present. Production Compose uses `ws://weftline:8787/plugin/v1`. |
| `WEFTLINE_TOKEN` | required | Shared secret for the bot and Weftline. At least 16 characters after trimming. Generate it with `openssl rand -hex 24`. |
| `WEFTLINE_AGENT` | `rosetta-bot` | Agent name sent to Weftline. Must not be empty and must match an `agents` entry in `weftline/weftline.yaml`. |
| `GOLALINK_URLS` | `["http://127.0.0.1:2333"]` | JSON list of audio node URLs. Each entry must use `http` or `https`, include an explicit port from 1 to 65535, and have no path, query, or fragment. Duplicate URLs (including host case variants) are rejected. One entry per node; there is no node discovery. |
| `GOLALINK_PASSWORD` | required | Shared password for the bot and every listed Golalink node. Must not be empty. |
| `MCP_HOST` | `127.0.0.1` | Address for the bot's MCP listener. Must not be empty. Containers and local development set `0.0.0.0` so Weftline can reach it. |
| `MCP_PORT` | `8004` | MCP listener port, 0 to 65535. `0` asks the operating system for a free port and is intended for tests. |
| `MCP_PATH` | `/mcp` | MCP mount path. Must start with exactly one `/`, must not be `/` or end with `/`, and must not contain whitespace. Weftline connects with a trailing slash (`/mcp/`). |
| `MCP_BEARER_TOKEN` | required | Bearer token for every MCP request. At least 32 characters after trimming. Use the same value in Weftline. Generate it with `openssl rand -hex 24`. |
| `MCP_ALLOWED_HOSTS` | `["127.0.0.1", "localhost"]` | JSON list of accepted HTTP `Host` headers. Must not be empty and must not contain blank entries. Production Compose uses `["rosetta"]`; local development also needs `host.docker.internal`. |
| `MUSIC_VOLUME` | `20` | Player volume from 0 to 1000. There is no normalization; 20 is the previous default. |
| `MYGO_DIR` | `mygo-ave-video` | Directory containing `data.json` and `{season}-{episode}.mp4` files. Production Compose uses `/app/mygo-ave-video`. |
| `WORKSPACE_URL` | `http://127.0.0.1:18001` | Base URL from which the bot downloads files that the model exported. Production Compose uses `http://workspace:8001`. |
| `WORKSPACE_FILES_TOKEN` | empty; required when the workspace runs | Bearer token for those downloads, shared with the workspace server. Must differ from `WORKSPACE_TOKEN`. Without it the bot cannot post workspace files. |
| `DATA_DIR` | `.data/rosetta` | Directory for `guild-policies.json` and `pending-runs.json`. Production Compose uses `/app/.data/rosetta`. |

MCP is always enabled. There is no enable flag.

## Weftline variables

Weftline reads these from its own environment. The bot never reads `LLM_*`.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_BASE_URL` | required by Compose | OpenAI-compatible API base URL. |
| `LLM_API_KEY` | required by Compose | API key for the model provider. |
| `LLM_DEFAULT_MODEL` | required by Compose | Model name used by the `rosetta-bot` agent. |
| `ROSETTA_MCP_URL` | `http://rosetta:8004/mcp/` in `weftline/weftline.yaml` | URL of the bot's MCP endpoint. The trailing slash is required. Local development sets `http://host.docker.internal:8004/mcp/`. |
| `SKILLS_MCP_URL` | `http://skills:8002/mcp` in `weftline/weftline.yaml` | URL of the skills server. |
| `BROWSER_MCP_URL` | `http://browser:8005/mcp` in `weftline/weftline.yaml` | URL of the optional browser tools. |
| `CAMOFOX_API_KEY` | none; required when the browser runs | Key shared by the browser tools and the `camofox` service. |
| `WORKSPACE_MCP_URL` | `http://workspace:8001/mcp` in `weftline/weftline.yaml` | URL of the optional workspace server. |
| `WORKSPACE_TOKEN` | empty; required when the workspace runs | Bearer token shared by Weftline and the workspace server. |

## Compose variables

Only Compose reads these.

| Variable | Default | Meaning |
|---|---|---|
| `COMPOSE_PROFILES` | empty | Optional services of the production file: `workspace`, `browser`, or `workspace,browser`. |
| `LLM_NETWORK` | `proxy` | Existing Docker network that `docker-compose.proxy.yaml` connects Weftline to. |
| `HOST_DATA_DIR` | `./.data` | Directory on the host for the bot's data in production. |
| `HOST_MYGO_DIR` | `./mygo-ave-video` | Directory on the host with the MyGO videos in production. |
| `KVM_GID` | required by the development Compose file | Numeric group that owns `/dev/kvm`; the output of `stat -c %g /dev/kvm`. |

## Golalink variables

| Variable | Default | Meaning |
|---|---|---|
| `GOLALINK_PASSWORD` | required by Compose | Same value as the bot's `GOLALINK_PASSWORD`. The bot rejects an empty password. |
| `GOLALINK_LOG_DIRECTORY` | empty in Compose | Golalink log directory. The Compose files set it to an empty string so logs go to stdout. |

## Shared secrets

Two secrets must match across services:

- `WEFTLINE_TOKEN`: the bot's plugin connection and the `discord` plugin in `weftline/weftline.yaml`.
- `MCP_BEARER_TOKEN`: the bot's MCP server and the `rosetta` tool server in `weftline/weftline.yaml`.

`GOLALINK_PASSWORD` must match in the bot and all listed nodes. Changing any of these requires restarting the affected services together.

## Host headers

The bot validates the HTTP `Host` header before it checks the bearer token. The value Weftline sends is the host part of `ROSETTA_MCP_URL`:

- Production: `http://rosetta:8004/mcp/` sends `Host: rosetta:8004`, so `MCP_ALLOWED_HOSTS` contains `rosetta`.
- Local development: `http://host.docker.internal:8004/mcp/` sends `Host: host.docker.internal:8004`, so the list also contains `host.docker.internal`.

An unlisted host receives HTTP 400 even with a valid token. A wrong or missing token receives HTTP 401.

## Minimal `.env`

For production Compose, this is enough after replacing the placeholders:

```bash
BOT_TOKEN=your-bot-token
WEFTLINE_TOKEN=your-48-hex-characters
MCP_BEARER_TOKEN=your-48-hex-characters
GOLALINK_PASSWORD=your-strong-password
LLM_BASE_URL=https://api.example.com/v1
LLM_API_KEY=your-llm-api-key
LLM_DEFAULT_MODEL=your-model-name
```

The committed `.env.example` also contains the local-development values and comments.

## Files on disk

`DATA_DIR` holds two runtime files:

- `guild-policies.json`: the per-guild allowlist. The store writes it atomically, keeps at most one writer at a time in the process, and refuses to overwrite a file it cannot read or parse. A missing file means "disabled".
- `pending-runs.json`: answers that were not finished when the bot stopped. It stores message and channel IDs, not user text.

Back up `DATA_DIR` and the `weftline-data` volume; see [Docker Compose](../deployment/docker-compose.md#backup).
