# Getting Started

This page takes you from a Discord application to a working bot. The bot needs Docker, an LLM endpoint, and a Discord token.

## Prerequisites

- Docker with the Compose plugin, on an `amd64` host. The Weftline image is published for `linux/amd64` only.
- A Discord application.
- An OpenAI-compatible LLM endpoint and its model name.
- Optional: `yt-dlp`, `ffmpeg`, `wget`, and disk space for the MyGO scene library.
- Optional: FFmpeg and ffprobe on the host when developing without Docker.

## Create the Discord application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and create a new application.
2. Open **Bot**, reset the token, and copy it into `BOT_TOKEN`. Treat the token as a secret.
3. Open **Bot > Privileged Gateway Intents** and enable **Message Content**. The bot reads mention and reply text, so Discord requires this privileged intent. Without it the bot logs the missing intent and exits.
4. Invite the bot with the `bot` and `applications.commands` scopes:

   ```text
   https://discord.com/oauth2/authorize?client_id=123456789012345678&scope=bot%20applications.commands&permissions=274881154048
   ```

   Replace `123456789012345678` with your application ID. That permission value grants View Channels, Send Messages, Send Messages in Threads, Read Message History, Attach Files, Connect, and Speak. Read Message History is used for quoted replies; Attach Files is used for MyGO GIFs. The bot does not need Administrator.

`/settings` is a guild command. Install the bot in a server, not as a user app.

## Configure the environment

Copy the example file and replace the placeholders:

```bash
cp .env.example .env
```

The required values are:

| Variable | What to put there |
|---|---|
| `BOT_TOKEN` | The Discord bot token |
| `WEFTLINE_TOKEN` | A shared secret for the bot and Weftline; use `openssl rand -hex 24` |
| `MCP_BEARER_TOKEN` | A shared secret for the bot and Weftline; use `openssl rand -hex 24` |
| `GOLALINK_PASSWORD` | A shared password for the bot and Golalink |
| `LLM_BASE_URL` | The OpenAI-compatible API base URL |
| `LLM_API_KEY` | The API key |
| `LLM_DEFAULT_MODEL` | The model name Weftline should use |

`WEFTLINE_TOKEN` must be at least 16 characters. `MCP_BEARER_TOKEN` must be at least 32 characters. The other variables in the file have working defaults for the Compose setup; see [Configuration](configuration.md) before changing them.

Do not commit `.env`.

## Start the services

```bash
docker compose up -d
docker compose logs -f rosetta
```

Compose starts four services: `rosetta`, `weftline`, `skills`, and `golalink`. [More are optional](../deployment/docker-compose.md#optional-services). No ports are published. The bot retries Weftline and Golalink in the background, so the start order does not matter. Wait for the bot to log that it is ready as the application user.

## Allow a channel

**Nothing answers until a channel is allowed.**

In every server where the bot should work:

1. Run `/settings`. Only the bot's owner can open it, and needs the Administrator permission in the server to see it.
2. Press **Turn on**.
3. Tick the allowed channels in the menu: text, announcement, forum or media channels. Changes are saved at once.
4. Dismiss the ephemeral message when you are done. The view also expires after five minutes.

Messages in other channels are ignored. A thread uses its parent channel's allowlist; allowing the parent is enough. The view is valid for five minutes, and only the person who opened it can use its buttons.

To stop the bot in a server, run `/settings` again and press **Turn off**.

## Try it

In an allowed channel:

- Mention the bot and ask a question: `@Rosetta what can you do?`
- Reply to one of the bot's messages. A reply to the bot does not need an explicit mention.
- Join a voice channel and ask for a song: `@Rosetta play Haruhikage`.
- Ask for a MyGO scene after preparing the videos: `@Rosetta post the scene where they practice`.

Discord shows the bot as typing. The bot then replies and edits that message while the answer streams. Long answers continue in more messages.

## Optional: MyGO videos

MyGO does not prevent startup. Until the scene library exists, MyGO search returns `unavailable`.

```bash
bash scripts/mygo-ave-preprocess.sh
```

The script creates `mygo-ave-video/` with `data.json` and one video per episode. See [MyGO videos](../deployment/mygo-videos.md) for requirements and behavior.

## Next

- [Configuration](configuration.md)
- [Using the bot](using.md)
- [Docker Compose deployment](../deployment/docker-compose.md)
- [Troubleshooting](../troubleshooting.md)
