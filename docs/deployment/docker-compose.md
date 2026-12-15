# Docker Compose

The production Compose file runs the bot, the agent core, its skills server, and the audio backend as four services on a private network. Three more services for running code and browsing the web are optional. Nothing is published to the host.

## Services

| Service | Image | Role |
|---|---|---|
| `rosetta` | `ghcr.io/andyjjrt/rosetta:0.13.0-beta3` | Discord bot, MCP server, music session, and MyGO GIF service |
| `weftline` | `ghcr.io/lumewarp/weftline:0.1.1` | Agent core, model calls, conversation database, and MCP client |
| `skills` | `ghcr.io/astral-sh/uv:0.9.18-python3.12-bookworm-slim` | Serves the instructions in `weftline/skills` to the model |
| `golalink` | `ghcr.io/golalink-devs/golalink:1.1.2` | Audio backend |

### Optional services

| Profile | Services | What members get | Memory limit | Secrets |
|---|---|---|---|---|
| `workspace` | `workspace` | Calculations, charts, and files, with Python in a sandbox without network | 5 GB | `WORKSPACE_TOKEN`, `WORKSPACE_FILES_TOKEN` |
| `browser` | `browser`, `camofox` | Reading web pages; the image is about 3 GB | 6 GB | `CAMOFOX_API_KEY` |

Turn them on in `.env`:

```bash
COMPOSE_PROFILES=workspace,browser
```

Set the secrets of a profile before you turn it on; Compose does not check them. Use a different value for each. Without `WORKSPACE_FILES_TOKEN`, the bot cannot post charts.

`workspace` is [workspace-slim](local-dev.md#workspace-slim), which needs no KVM. Read [Browser](local-dev.md#browser) before you turn on the browser: scripts on web pages can reach the host and its local network.

Golalink speaks the Lavalink v4 protocol that `lava-lyra` uses. The bot connects to it with `GOLALINK_URLS`; there is no separate audio configuration file in the bot.

Weftline reads `weftline/weftline.yaml` and `weftline/prompts/discord-bot.md`. Golalink reads `golalink/config.yaml`. Both directories are mounted read-only.

## Ports

The production file has no `ports:` entries. The services use these addresses only inside the Compose network:

| Address | Used by |
|---|---|
| `rosetta:8004/mcp/` | Weftline's MCP client |
| `weftline:8787` | The bot's WebSocket plugin connection |
| `skills:8002/mcp` | Weftline's MCP client |
| `golalink:2333` | The bot's audio nodes |

Do not publish these ports unless you have a specific reason and understand the security model. The MCP listener is protected by a bearer token and a Host allowlist, not by network isolation alone.

## Volumes

| Mount | Contents | Backup |
|---|---|---|
| `./.data:/app/.data` (or `HOST_DATA_DIR`) | Guild policy and unfinished answers in `.data/rosetta/` | Yes |
| `./video:/app/video:ro` (or `HOST_MYGO_DIR`) | MyGO videos and `data.json` | Optional; can be downloaded again |
| `./weftline:/etc/weftline:ro` | Weftline configuration, prompt, skills, and the skills server | Keep in version control |
| `weftline-data:/data` | Weftline SQLite database | Yes |
| `skills-cache:/cache` | Python packages of the skills server | No; recreated automatically |
| `./golalink:/etc/golalink:ro` | Golalink configuration | Keep in version control |
| `golalink-tools:/app/.tools` | Downloaded media helpers such as `yt-dlp` | No; recreated automatically |
| `workspace-data:/data` | Members' files in the sandbox, kept for 7 days after the last use | Optional |
| `browser-cache:/cache` | Python packages of the browser tools | No; recreated automatically |

The bot mounts MyGO videos read-only because it only reads them and builds GIFs in memory.

## Secrets

The Compose file requires these values and stops with an error if one is missing:

- `BOT_TOKEN` from the Discord Developer Portal.
- `WEFTLINE_TOKEN`, shared by the bot and Weftline. At least 16 characters.
- `MCP_BEARER_TOKEN`, shared by the bot and Weftline. At least 32 characters.
- `GOLALINK_PASSWORD`, shared by the bot and Golalink.
- `LLM_BASE_URL`, `LLM_API_KEY`, and `LLM_DEFAULT_MODEL` for Weftline.

Generate the shared secrets with:

```bash
openssl rand -hex 24
```

Each command prints 48 hexadecimal characters, enough for every shared secret. Put the values in `.env` next to the Compose file. Exported shell variables take precedence over `.env`.

## First start

```bash
cp .env.example .env
# Edit .env and replace every placeholder.
docker compose up -d
docker compose logs -f rosetta
```

Wait for the bot to log that it is ready. Then, in each server, run `/settings`, enable the bot, and add at least one channel. **The bot answers nothing until a channel is allowed.**

Weftline and Golalink may take longer to start than the bot. The bot retries both in the background, so a later start is fine.

## Komodo

Create one Stack for everything:

1. Choose **Git Repo** as the source, not a pasted Compose file, because the services mount `weftline/` and `golalink/` from the repository. Set the branch field to a release tag such as `v0.13.0-beta3`, and the file path to `docker-compose.yml`.
2. Put the variables from [Secrets](#secrets) into **Environment**, and those of the [optional services](#optional-services) that you want. Use Komodo's secret variables for tokens.
3. Keep data outside the checkout, so that a new clone cannot remove it:

   ```bash
   HOST_DATA_DIR=/srv/rosetta/data
   HOST_MYGO_DIR=/srv/rosetta/video
   ```

   Copy the MyGO videos there yourself; they are not in the repository.
4. Deploy. No port has to be opened.

The host must be amd64 and must reach `LLM_BASE_URL`. Never run two bots with the same `BOT_TOKEN`; both would answer.

To update, set the new tag and deploy. Compose does not restart a service when only a mounted file changed, such as the prompt, so set this as the post-deploy command (leave out `rosetta-browser-1` without the browser):

```bash
docker restart rosetta-weftline-1 rosetta-skills-1 rosetta-browser-1
```

## LLM gateway in another network

If your LLM gateway, such as LiteLLM, runs in another stack on the same host, add `docker-compose.proxy.yaml`. It connects Weftline, and only Weftline, to that stack's network:

```bash
docker compose -f docker-compose.yml -f docker-compose.proxy.yaml up -d
```

In Komodo, list both files under the file paths, in this order. Set these variables:

```bash
LLM_NETWORK=proxy
LLM_BASE_URL=http://litellm:4000/v1
```

Use the gateway's container name and the port inside its container, not a published port. Other containers in that network can then reach Weftline on port 8787, which checks its token.

## Logs

```bash
# All services
docker compose logs -f

# One service
docker compose logs -f rosetta
docker compose logs -f weftline
docker compose logs -f golalink
```

The bot logs to stdout. Set `BOT_DEBUG=true` in `.env` for debug logging, then restart the bot.

## Updating

```bash
git fetch --tags
git checkout v0.13.0-beta3   # the new release
docker compose pull
docker compose up -d
docker compose restart weftline
```

Every image is pinned in the Compose file, and each release pins its own bot image. Weftline needs the restart to read a changed prompt or configuration. Data stays in `./.data` and the named volumes across updates.

If you edit `weftline/weftline.yaml` or the prompt, restart Weftline so it reloads the file:

```bash
docker compose restart weftline
```

## Skills

The main prompt stays short. Rules for a group of tools are in skills, which the model reads with the tool `skills__view` when it needs them:

| Skill | Contents |
|---|---|
| `weftline/skills/music/SKILL.md` | How to search, play, and control the queue, and the music error codes |
| `weftline/skills/mygo-gif/SKILL.md` | How to find and send a scene, and the MyGO error codes |
| `weftline/skills/discord-server/SKILL.md` | How to read and search messages, and the error codes |

The `skills` service is a copy of Weftline's own skills plugin. It notices changed files by itself within a few seconds; no restart is needed. To add a skill, create `weftline/skills/<name>/SKILL.md` with the same header: `name` must equal the folder name, and `description` tells the model when to read it. The model follows skills as instructions, so add only text that you trust.

The first start downloads a few Python packages, so it needs internet access. Without this service the bot still works, but the model sees only the short tool descriptions.

## Backup

Stop the stack for a consistent copy:

```bash
docker compose stop
```

Back up the bot data:

```bash
tar czf "rosetta-data-$(date +%F).tgz" .data/rosetta
```

Back up the Weftline database volume. Compose prefixes the volume with the project name, which defaults to the directory name:

```bash
docker volume ls | grep weftline-data

docker run --rm \
  -v "$(basename "$PWD")_weftline-data:/data:ro" \
  -v "$PWD:/backup" \
  alpine tar czf "/backup/weftline-data-$(date +%F).tgz" -C /data .
```

If you started Compose with `-p` or from a different directory, use the exact volume name from `docker volume ls`.

Restart the stack:

```bash
docker compose start
```

`video` can be recreated with the download script and does not need a backup. `golalink-tools` only holds downloaded helper binaries and is recreated automatically.

## Architecture note

The Weftline, workspace, and camofox images are published for `linux/amd64` only. Run the stack on an amd64 host, or configure `platform: linux/amd64` with working emulation on another architecture.

## Next

- [Local development](local-dev.md)
- [Configuration](../guide/configuration.md)
- [Troubleshooting](../troubleshooting.md)
