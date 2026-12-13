# Rosetta

Rosetta is a Discord assistant. People mention it or reply to it in an allowed channel; it chats, plays music from a shared queue, and posts prepared MyGO scene GIFs.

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

Weftline runs the agent and talks to the model. The bot exposes music and MyGO actions to Weftline as MCP tools, and uses Golalink for audio. The bot has exactly one slash command: `/settings`, for server administrators.

!!! warning "Allow a channel first"
    The bot ignores every message until an administrator runs `/settings`, enables it, and adds at least one text channel. Threads follow their parent channel.

## Start here

- [Getting started](guide/getting-started.md): create the Discord application, enable the intent, set permissions, start Compose, and allow a channel.
- [Configuration](guide/configuration.md): every environment variable, its default, and its validation rules.
- [Using the bot](guide/using.md): what to say for chat, music, and MyGO, plus the current limits.
- [Docker Compose](deployment/docker-compose.md): services, volumes, secrets, updates, logs, and backups.
- [Local development](deployment/local-dev.md): run the bot on the host with Weftline and Golalink in Docker.
- [MyGO videos](deployment/mygo-videos.md): prepare the scene library.
- [Upgrading](guide/upgrading.md): changes from the previous bot and the old-to-new environment variables.
- [Troubleshooting](troubleshooting.md): no answers, unavailable services, missing tools, and no sound.
