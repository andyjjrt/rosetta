# Rosetta

Rosetta is a Discord assistant. Mention it or reply to it in an allowed channel and it chats, plays music from a shared queue, and posts prepared MyGO scene GIFs. The AI agent runs in Weftline; the bot exposes music and scene actions to it as MCP tools. Golalink handles audio.

```text
Discord user
    |  mention or reply
    v
Rosetta bot  --WebSocket-->  Weftline core  -->  LLM
    ^                            |
    +---- HTTP MCP tools <-------+
    |
    +--> lava-lyra --> Golalink
    |
    +--> ffmpeg --> MyGO scene GIFs
```

## What it does

- Chats when someone mentions the bot or replies to it. Answers stream into one message and long answers continue in more messages.
- Plays music on request: search or URL, playlists, queue, skip, stop, shuffle, and loop modes. The bot joins the voice channel the requester is in.
- Searches prepared MyGO!!!!! scenes by subtitle and posts the scene as a GIF at 240, 360, or 720 pixels high.
- Keeps one answer at a time per person and channel. Threads use their parent channel's allowlist.
- Has exactly one slash command, `/settings`, for server administrators. **Nothing answers until an administrator enables the bot and allows at least one text channel.**

## Quick start

You need Docker with Compose, a Discord application, and an OpenAI-compatible LLM endpoint. The Weftline image is `linux/amd64` only. MyGO is optional.

1. Create a Discord bot, enable the **Message Content** intent, and copy its token.
2. Create the environment file and fill in the required values:

   ```bash
   cp .env.example .env
   # Edit BOT_TOKEN, WEFTLINE_TOKEN, MCP_BEARER_TOKEN, GOLALINK_PASSWORD,
   # LLM_BASE_URL, LLM_API_KEY, and LLM_DEFAULT_MODEL.
   ```

3. Start the three services:

   ```bash
   docker compose up -d
   docker compose logs -f rosetta
   ```

4. Invite the bot with the `bot` and `applications.commands` scopes and the permissions listed in the getting started guide.
5. In each server, run `/settings`, enable the bot, and add the text channels where it may answer.
6. Mention the bot, or reply to one of its messages.

No ports are published by the production Compose file. Weftline, the bot's MCP server, and Golalink talk only on the Compose network.

## Documentation

- [Getting started](docs/guide/getting-started.md): Discord application, intent, permissions, first start, `/settings`.
- [Configuration](docs/guide/configuration.md): every environment variable, default, and limit.
- [Using the bot](docs/guide/using.md): chat, music, MyGO, threads, quoted replies, and limits.
- [Docker Compose](docs/deployment/docker-compose.md): services, volumes, secrets, updates, logs, backups.
- [Local development](docs/deployment/local-dev.md): run the bot on the host with the backing services in Docker.
- [MyGO videos](docs/deployment/mygo-videos.md): prepare the scene library.
- [Upgrading](docs/guide/upgrading.md): old environment variables, removed features, and what does not move.
- [Troubleshooting](docs/troubleshooting.md): no answers, unavailable services, missing tools, no sound.

## Stack

- Python 3.12, [discord.py](https://github.com/Rapptz/discord.py), and [uv](https://docs.astral.sh/uv/)
- [lava-lyra](https://github.com/ParrotXray/lava-lyra) with Golalink as the audio backend
- [Weftline](https://github.com/lumewarp/weftline) for the agent and model connection
- MCP over HTTP for tools
- FFmpeg and ffprobe for MyGO GIFs
- An Alpine-based bot image built by the release workflow
