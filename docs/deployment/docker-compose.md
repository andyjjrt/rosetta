# Docker Compose

The production Compose file runs the bot, the agent core, and the audio backend as three services on a private network. Nothing is published to the host.

## Services

| Service | Image | Role |
|---|---|---|
| `rosetta` | `ghcr.io/andyjjrt/rosetta:latest` | Discord bot, MCP server, music session, and MyGO GIF service |
| `weftline` | `ghcr.io/lumewarp/weftline:0.1.0` | Agent core, model calls, conversation database, and MCP client |
| `golalink` | `ghcr.io/golalink-devs/golalink:1.1.2` | Audio backend |

Golalink speaks the Lavalink v4 protocol that `lava-lyra` uses. The bot connects to it with `GOLALINK_URLS`; there is no separate audio configuration file in the bot.

Weftline reads `weftline/weftline.yaml` and `weftline/prompts/discord-bot.md`. Golalink reads `golalink/config.yaml`. Both directories are mounted read-only.

## Ports

The production file has no `ports:` entries. The services use these addresses only inside the Compose network:

| Address | Used by |
|---|---|
| `rosetta:8004/mcp/` | Weftline's MCP client |
| `weftline:8787` | The bot's WebSocket plugin connection |
| `golalink:2333` | The bot's audio nodes |

Do not publish these ports unless you have a specific reason and understand the security model. The MCP listener is protected by a bearer token and a Host allowlist, not by network isolation alone.

## Volumes

| Mount | Contents | Backup |
|---|---|---|
| `./.data:/app/.data` | Guild policy and pending reply placeholders in `.data/rosetta/` | Yes |
| `./mygo-ave-video:/app/mygo-ave-video:ro` | MyGO videos and `data.json` | Optional; can be downloaded again |
| `./weftline:/etc/weftline:ro` | Weftline configuration and prompt | Keep in version control |
| `weftline-data:/data` | Weftline SQLite database | Yes |
| `./golalink:/etc/golalink:ro` | Golalink configuration | Keep in version control |
| `golalink-tools:/app/.tools` | Downloaded media helpers such as `yt-dlp` | No; recreated automatically |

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

Wait for the bot to log that it is ready. Then, in each server, run `/settings`, enable the bot, and add at least one text channel. **The bot answers nothing until a channel is allowed.**

Weftline and Golalink may take longer to start than the bot. The bot retries both in the background, so a later start is fine.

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
docker compose pull
docker compose up -d
```

The bot image is rebuilt only when a release is published. Weftline and Golalink are pinned to specific versions in the Compose file. Data stays in `./.data` and the named volumes across updates.

The shipped Compose file uses `:latest` for the bot. To pin a release, replace that tag with a published version and run `docker compose up -d`.

If you edit `weftline/weftline.yaml` or the prompt, restart Weftline so it reloads the file:

```bash
docker compose restart weftline
```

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

`mygo-ave-video` can be recreated with the download script and does not need a backup. `golalink-tools` only holds downloaded helper binaries and is recreated automatically.

## Architecture note

The Weftline `0.1.0` image is published for `linux/amd64` only. Run the stack on an amd64 host, or configure `platform: linux/amd64` with working emulation on another architecture.

## Next

- [Local development](local-dev.md)
- [Configuration](../guide/configuration.md)
- [Troubleshooting](../troubleshooting.md)
