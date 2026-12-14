# Troubleshooting

Start with the logs:

```bash
docker compose logs -f rosetta
docker compose logs -f weftline
```

The bot logs to stdout. Set `BOT_DEBUG=true` and restart the bot for debug output. For each answer it logs the run ID, the tools used, how long each took, and whether the run completed. It does not log messages, tool arguments, or tool results. `ok, no_tracks_found` means that the tool ran and reported that error code to the model. Model and provider errors are written to the Weftline log; they are not shown in Discord.

## The bot does not answer

Check these in order.

### The channel is not allowed

Run `/settings` in the server, enable the bot, and add the channel. **Nothing answers until a channel is allowed.** For a thread or a forum post, add the parent channel; they follow their parent.

The policy file lives at `DATA_DIR/guild-policies.json` (`.data/rosetta/guild-policies.json` in Compose). If it cannot be read, the bot denies every message and logs the reason. Restore a backup or delete the file to start over; deleting it leaves every server disabled until an administrator runs `/settings` again.

### The message does not trigger the bot

The bot only reacts to an exact bot mention (`<@bot-id>` or `<@!bot-id>`) or a reply to one of its messages. A reply to another person needs the mention. Direct messages, other bots, webhooks, and empty messages are ignored.

### The Message Content intent is missing

The bot requires the privileged **Message Content** intent. Enable it under **Bot > Privileged Gateway Intents** in the Discord Developer Portal, then restart the bot.

Without it, the log says:

```text
Discord requires the Message Content privileged intent to be enabled.
```

The process exits instead of running as a bot that cannot read messages.

### The Weftline token is wrong

`WEFTLINE_TOKEN` must be identical for the bot and Weftline and at least 16 characters. A wrong token, or a second bot using the same token, is a fatal plugin error. The bot logs the failure and exits so the container can restart it. Fix the shared value and restart both services.

The bot still starts when Weftline is merely unreachable. In that case it reconnects in the background.

### The bot is not ready yet

On first start the bot connects to Discord, syncs `/settings`, and starts its services. Wait for the ready log. If the bot restarted while answering, it tries to recover the pending reply after it is ready.

## The bot replies "Not available right now. Please try again later."

The bot could not start or reach a Weftline run. Common causes:

- Weftline is down or restarting. Check `docker compose ps` and the Weftline log.
- `WEFTLINE_URL` points at the wrong host or port. Production uses `ws://weftline:8787/plugin/v1`; local development uses `ws://127.0.0.1:18787/plugin/v1`.
- `WEFTLINE_TOKEN` does not match.

The client reconnects on its own. If the message persists, fix the URL or token and restart the bot.

## Tools are missing in Weftline

Weftline discovers the bot's tools over MCP. When a tool is missing, the model cannot play music or post scenes. Check these four causes.

### The MCP URL is wrong

The tool URL should be:

```text
http://rosetta:8004/mcp/
```

The path must match `MCP_PATH`; any other path returns HTTP 404. Keep the trailing slash, as in the shipped files. The production default in `weftline/weftline.yaml` is correct; local development sets `ROSETTA_MCP_URL=http://host.docker.internal:8004/mcp/`.

### The Host header is not allowed

The bot checks the HTTP `Host` header before the bearer token. The header is the host part of the MCP URL.

- Production: `Host: rosetta:8004`, so `MCP_ALLOWED_HOSTS` must contain `rosetta`.
- Local development: `Host: host.docker.internal:8004`, so the list must contain `host.docker.internal`.

An unlisted host receives HTTP 400. Check the bot log for a rejected host and fix `MCP_ALLOWED_HOSTS`.

### The bearer token does not match

`MCP_BEARER_TOKEN` must be identical in the bot and Weftline, and at least 32 characters. A wrong or missing token receives HTTP 401. Rotate both values together and restart both services.

### A bind name is not in the tool schema

This one is silent. Every entry under `bind` in `weftline/weftline.yaml` must name a parameter that exists in the corresponding MCP tool schema. If one does not, Weftline drops the **whole tool** and writes only a line to its log. The bot does not see the failure.

Do not add model-supplied IDs to the bind list. The bot fills in Discord IDs from the incoming message. The repository test `tests/tools/test_schema_contract.py` compares the YAML with the live MCP schema and fails when a bind is renamed or missing.

### The MCP server started after Weftline

Weftline reconnects and lists tools again when the bot becomes reachable, so a late bot start is fine. If tools never appear, check the bot log for `MCP server listening` and verify the port and path.

### The bot has new tools since Weftline started

The Weftline log shows `configured tool is not offered by MCP server; omitting tool` or `tool '...' is unavailable right now`, but the bot has the tool. Weftline reads the bot's tool list when it connects and then every 60 seconds, so wait a minute after the bot restarts. If a tool was also added to `weftline/weftline.yaml`, restart Weftline:

```bash
docker compose restart weftline
```

In local development:

```bash
docker compose -f docker-compose.dev.yaml restart weftline
```

## There is no sound

Check the voice path in this order.

1. The requester must be in a voice channel. Ask them to join one; the bot does not join an empty channel.
2. The bot needs **Connect** and **Speak** in that channel.
3. The server has one player. If the bot is already in a different voice channel, ask everyone to use that channel or stop playback first.
4. Golalink must be healthy. Check `docker compose ps` and `docker compose logs golalink`.
5. `GOLALINK_URLS` must be a JSON list of full URLs with explicit ports, for example `["http://golalink:2333"]`. `GOLALINK_PASSWORD` must match the node password.
6. `MUSIC_VOLUME` is between 0 and 1000. Volume normalization was removed, so quiet tracks may need a higher value. Restart the bot after changing it.
7. The track may have failed to load. The bot advances to the next track; five consecutive load failures end the session and disconnect. Check the bot log for the load failure.

If a node disconnects, the bot tries to recover on another ready node for up to 60 seconds. If no node recovers, it leaves the voice channel.

## MyGO does not work

- `unavailable`: `data.json` or the episode videos are missing or unreadable. Run `bash scripts/mygo-ave-preprocess.sh` and check `MYGO_DIR`.
- `scene_not_found`: no scene with a video matches the text. Try different words from the subtitle.
- `render_failed`: FFmpeg or ffprobe failed or the video is broken. Check the bot log. The bot image includes FFmpeg; host development needs it installed.
- `too_large`: the GIF exceeded the server's upload limit at every resolution down to 160 pixels high.
- `send_failed`: Discord refused the upload. Check **Attach Files**, **View Channels**, and **Read Message History** for the channel, and that the bot can reply to the message.

The bot starts without the MyGO library; this is not a startup failure.

## `/settings` says "Settings are unavailable. Try again later."

The policy file could not be read or written. The reason is in the bot log. Check that `.data/rosetta/` is writable by the bot user and that `guild-policies.json` is valid JSON. The bot never overwrites a file it cannot parse.

Only the bot's owner can use `/settings`: the account that owns the Discord application, or its team's admins and developers. Discord shows the command to server administrators too, but the bot refuses them. An owner who is not an administrator of the server does not see the command; allow it under **Server Settings > Integrations**. The view expires after five minutes.

## Long answers stop or split oddly

Answers are split at 1900 characters. Code fences are closed at a split and reopened in the next message, so a long code block can appear in several messages. Discord's own 2000-character limit is the reason for the split.

## Getting more detail

- `docker compose logs -f rosetta`
- `docker compose logs -f weftline`
- `docker compose logs -f golalink`
- `BOT_DEBUG=true` in `.env`, then restart the bot
- `uv run pytest -q` when working from source
- [Configuration](guide/configuration.md) for variable rules
