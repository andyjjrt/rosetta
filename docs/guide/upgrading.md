# Upgrading from the Previous Bot

The new bot is not a drop-in replacement for the old one. The chat agent moved to Weftline, music moved from Lavalink node discovery to Golalink, and the command surface is now a single `/settings` command. Plan a short maintenance window and keep a backup of the old data until the new setup works.

## What changed

- Chat is mention and reply based. `/llm` and image generation are gone.
- Conversation history lives in Weftline. Old Nanobot conversations and workspaces are not read.
- Music and MyGO are requested in plain language. All old slash commands, player buttons, and prefix commands are gone.
- `/settings` is the only slash command. It works in servers only, and only for the bot's owner.
- Kubernetes node discovery is removed. List every audio node in `GOLALINK_URLS`.
- Volume normalization is removed. `MUSIC_VOLUME` sets the player volume, default 20.
- MCP is always enabled. The bot serves seventeen tools to Weftline.
- Discord application emojis are no longer used.
- The production Compose file has four services, `rosetta`, `weftline`, `skills`, and `golalink`, and optional ones for running code and browsing. It publishes no ports.

## Environment variables

The table maps the old names from the previous `.env.example` and `rosetta/utils/config.py`. Remove rows marked "Removed" from your `.env`.

| Old variable | New variable | Notes |
|---|---|---|
| `BOT_TOKEN` | `BOT_TOKEN` | Same name; still required. |
| `BOT_DEBUG` | `BOT_DEBUG` | Same name. |
| `BOT_CLIENT_ID` | Removed | The bot syncs commands without a configured client ID. |
| `LLM_BASE_URL` | `LLM_BASE_URL` | Now read by Weftline, not the bot. |
| `LLM_API_KEY` | `LLM_API_KEY` | Now read by Weftline, not the bot. |
| `LLM_DEFAULT_MODEL` | `LLM_DEFAULT_MODEL` | Now read by Weftline, not the bot. |
| `LLM_IMAGE_API_KEY` | Removed | Image generation is gone. |
| `LLM_IMAGE_MODEL` | Removed | Image generation is gone. |
| `LANGFUSE_PUBLIC_KEY` | Removed | Langfuse tracing is gone. |
| `LANGFUSE_SECRET_KEY` | Removed | Langfuse tracing is gone. |
| `LANGFUSE_HOST` | Removed | Langfuse tracing is gone. |
| `MCP_ENABLED` | Removed | MCP is always enabled. |
| `MCP_HOST` | `MCP_HOST` | Same name; Compose uses `0.0.0.0` inside the container. |
| `MCP_PORT` | `MCP_PORT` | Default changed from 8000 to 8004. |
| `MCP_PATH` | `MCP_PATH` | Same path rules. Weftline appends a trailing slash. |
| `MCP_BEARER_TOKEN` | `MCP_BEARER_TOKEN` | Now always required; at least 32 characters. |
| `MCP_ALLOWED_HOSTS` | `MCP_ALLOWED_HOSTS` | Production must include `rosetta`; local development needs `host.docker.internal`. |
| `COG_BASICS_DISABLE` | Removed | There are no optional cogs. |
| `COG_MUSIC_DISABLE` | Removed | There are no optional cogs. |
| `COG_MYGO_DISABLE` | Removed | There are no optional cogs. |
| `COG_LLM_DISABLE` | Removed | There are no optional cogs. |
| `COG_NANOBOT_DISABLE` | Removed | Nanobot is gone. |
| `NANOBOT_CONFIG_PATH` | Removed | Nanobot is gone. |
| `NANOBOT_POLICY_PATH` | `DATA_DIR` | The new path is `DATA_DIR/guild-policies.json`; the old file is not read. |
| `NANOBOT_MAX_CONCURRENT_RUNS` | `limits.llm.concurrency` in `weftline/weftline.yaml` | Not an environment variable; the committed default is 3. |
| `NANOBOT_WORKSPACE` | Removed | Nanobot workspaces are not read. |
| `NANOBOT_ROSETTA_MCP_URL` | `ROSETTA_MCP_URL` | Weftline setting; production defaults to `http://rosetta:8004/mcp/`. |
| `LAVALINK_DISCOVERY_MODE` | Removed | There is no discovery mode. |
| `LAVALINK_HOST` | `GOLALINK_URLS` | Include the full URL, for example `["http://golalink:2333"]`. |
| `LAVALINK_PORT` | `GOLALINK_URLS` | The port is part of each URL. |
| `LAVALINK_PASSWORD` | `GOLALINK_PASSWORD` | Renamed; also set the same value in Golalink's environment. |
| `LAVALINK_LOCAL_NODE_COUNT` | `GOLALINK_URLS` | List each node URL explicitly. |
| `LAVALINK_K8S_NAMESPACE` | Removed | Kubernetes discovery is gone. |
| `LAVALINK_K8S_SERVICE_NAME` | Removed | Kubernetes discovery is gone. |
| `LAVALINK_K8S_SERVICE_PORT` | Removed | Kubernetes discovery is gone. |
| `SHARD_ID` | Removed | The old example mentioned it; the new bot does not read it. |
| `TOTAL_SHARDS` | Removed | The old example mentioned it; the new bot does not read it. |
| - | `WEFTLINE_URL` | New; the bot's plugin WebSocket URL. |
| - | `WEFTLINE_TOKEN` | New; shared with Weftline, at least 16 characters. |
| - | `WEFTLINE_AGENT` | New; must match the agent name in `weftline/weftline.yaml`. |
| - | `GOLALINK_URLS` | New; JSON list of audio node URLs. |
| - | `GOLALINK_PASSWORD` | New name for the old node password. |
| - | `MUSIC_VOLUME` | New; 0 to 1000, default 20. |
| - | `MYGO_DIR` | New; defaults to `video`. Before 0.13.0-beta3 it was `mygo-ave-video`: rename the folder, or set `HOST_MYGO_DIR` (production) or `MYGO_DIR`. |
| - | `DATA_DIR` | New; defaults to `.data/rosetta`. |

The full list with defaults and validation rules is in [Configuration](configuration.md).

## Upgrade steps

1. Stop the old deployment. Keep a copy of `.data/` if you want the old files for reference.
2. Replace the old Compose files with the current `docker-compose.yml`. The old `docker-compose.nanobot.yaml`, `application.yml`, and `nanobot.config.example.json` are not used.
3. Copy `.env.example` to `.env` and fill the values using the table above.
4. Start the new stack:

   ```bash
   docker compose up -d
   docker compose logs -f rosetta
   ```

5. In the Discord Developer Portal, keep **Message Content** enabled for the bot. Re-check that the bot was invited with the `applications.commands` scope and the permissions listed in [Getting Started](getting-started.md).
6. In **every server**, run `/settings`, enable the bot, and add the channels where it may answer. **The bot answers nothing until this is done.**
7. Prepare the MyGO library if you want scene GIFs, then test chat, music, and a scene.

## What does not move

- **Server settings.** The old policy file is not read. The new policy lives at `DATA_DIR/guild-policies.json`, and each server starts disabled.
- **Conversations.** Old Nanobot history, workspaces, and provider traces are not imported. Weftline starts with its own `weftline-data` volume.
- **Old `.data/nanobot/`.** Nothing reads it. You can delete it once you no longer need it.
- **Old MyGO file names.** The previous script produced some files under names the bot did not use. The new script writes `{season}-{episode}.mp4`. It keeps existing files and does not delete the old ones, so re-run it and leave the wrong-named files alone.

## MyGO videos after the upgrade

Run the current script from the repository:

```bash
bash scripts/mygo-ave-preprocess.sh
```

It downloads missing episodes, splits the combined first three episodes into `1-1.mp4`, `1-2.mp4`, and `1-3.mp4`, and fetches `data.json`. Existing files are kept. See [MyGO videos](../deployment/mygo-videos.md).

## Rollback

The old and new bots use different policy paths, secrets, and Compose services. To roll back, stop the new stack, restore the old Compose files and `.env`, and start the old deployment. Do not run both bots against the same Discord token.
