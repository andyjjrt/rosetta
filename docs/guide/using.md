# Using the Bot

The bot is a normal chat participant in the channels the bot's owner allows. There are no prefix commands and no music slash commands. Talk to it in plain language, or use `/settings` if you are the bot's owner.

## Starting a conversation

The bot reacts to two things:

- An exact mention of the bot anywhere in a message: `@Rosetta what is playing?`
- A reply to one of the bot's messages. A reply to the bot does not need a mention.

A reply to another person's message also works when the message mentions the bot. The reply target's text is shown to the model as quoted data, up to 2000 characters. Quoted text is never treated as instructions.

The bot ignores:

- Direct messages.
- Messages from other bots and webhooks.
- Messages without a bot mention or a reply to the bot.
- Messages with neither text nor attachments after mention removal.
- Channels and threads that are not allowed by `/settings`.

An exact mention means `<@bot-id>` or `<@!bot-id>`. A plain `@name` without the Discord mention is not enough.

## One answer at a time

Each person in each channel gets one active answer. The bot tracks the session as guild, channel, and user, so:

- A second message from the same person in the same channel while the first answer is running receives `Still answering your previous message. Please wait a moment.`
- Another person in the same channel can start a separate answer.
- The same person in another channel can start a separate answer.
- A thread is its own conversation, but its allowlist comes from the parent channel.

Discord shows the bot as typing until there is something to read. Then the bot replies and edits that message while the answer streams. While it uses tools, small grey lines show the steps, such as ``🔎 Searching for music: `haruhikage`…``, with ✓ or ✗ when one is done. A step shows what the model searched, opened, typed, or ran, cut to 80 characters, and the error code if the tool refused. Everyone in the channel can see this. When the answer is complete, the steps shrink to one line above it, such as `🔧 3 tool calls (1 failed) · 12s`, with the time the whole answer took. The bot edits at most about once per second, so the text may lag behind the model briefly. Long answers are split into more messages of at most 1900 characters. Fenced code blocks are closed at a split and reopened in the next message.

If the bot restarts while an answer is running, it tries to reconnect to that run and finish the reply after it is ready. This uses the `pending-runs.json` file in `DATA_DIR`; user text is not stored there.

## Music

Join a voice channel first. The bot joins the channel you are in and leaves when playback ends or the queue is emptied with skip or stop.

Things you can ask for:

- `play Haruhikage` or `play https://...`: search, or load a URL directly. A playlist URL adds every track in the playlist.
- `play this next`: add to the front of the queue.
- `play this shuffled`: shuffle the upcoming queue after adding.
- `loop off`, `loop one`, or `loop queue`: set the loop mode. The current mode stays until changed.
- `skip`: move to the next track. Skipping the last track clears the session and disconnects.
- `stop`: stop playback, clear the queue, and disconnect.
- `shuffle`: shuffle the upcoming tracks.
- `remove the third song` or `remove everything by X`: remove upcoming tracks.
- `move the last song to the front`: change the order of the queue.
- `what is playing` or `show the queue`: show the current track, position, loop mode, and up to ten upcoming tracks.

Details:

- A search query that is not a URL returns the best match; the model does not show an interactive picker.
- The bot has one player per server. If it is already in another voice channel, the request fails with a channel conflict; join that channel or stop the current playback first.
- The bot needs Connect and Speak in the voice channel, and it checks that you are really in the channel you asked from.
- Volume is fixed by `MUSIC_VOLUME`. There is no volume command, and audio is not normalized.
- There is no pause, resume, seek, previous-track, or node-selection command.
- A failed track load advances to the next track; five consecutive load failures end the session and disconnect.
- If a node disconnects, the bot tries to recover on a ready node for up to 60 seconds.

## Messages and the server

The model can look things up on the server when you ask, for example:

- `what did I miss in the last hour?`: reads the current channel or thread and sums it up, up to 100 messages at a time.
- `who suggested ramen?` or `find the link Amy posted`: searches the current channel or thread.
- `what is this about?` with a link to a message in this channel: reads what was said around it.
- `who is in voice?` or `any events coming up?`: shows the server's voice channels, upcoming events, and basic facts.

Members can read only the channel or thread they ask in. The bot's owner can also name another channel or search the whole server; the limit is then what the bot itself can see in Discord. The answer appears where the question was asked, so do not ask about a private channel in a public one. To keep the bot out of a channel, take away its **View Channel** permission there. Voice channels that the bot can see are shown to everyone who asks, also if they cannot see them.

The bot reads messages only when the model looks them up, not all the time. What it reads is sent to the LLM provider and stays in Weftline's database as part of your conversation, even if the message is deleted on Discord later.

## MyGO scenes

MyGO is a prepared scene library, not image generation. The bot can only post scenes whose video file exists in `MYGO_DIR`.

Ask by subtitle text, for example:

- `post the scene where they practice`
- `send the "why did you play Haruhikage" scene`
- `post that scene at 720p`

The search ignores case, whitespace differences, and common Unicode width differences. It returns at most 25 matches and the model picks the best one. The GIF is attached to the bot's answer.

- `resolution` is 240, 360, or 720 pixels high; the default is 240.
- If the GIF would exceed the server's upload limit, the bot retries at lower resolutions down to 160 pixels high. If every attempt is too large, it reports that the GIF is too large.
- One scene is rendered at a time per request, with at most two renders running at once. Rendering has a 90-second budget.
- Requesting the same scene for the same message twice does not post it twice.
- The bot picks a scene by its subtitle, not by its picture. Reply to the GIF to ask about what it shows.

See [MyGO videos](../deployment/mygo-videos.md) for the library setup.

## Pictures

Attach a picture, or reply to a message that has one, and ask about it, for example `what is in this picture?`. PNG, JPEG, WebP, and GIF work, up to 25 MB. Of an animation the model sees up to six frames. Pictures that the model looks at are sent to the LLM provider. This does not need the workspace, but it needs a model that accepts images; otherwise set `vision: false` in `weftline/weftline.yaml`.

## Web pages

When the browser is running, give a link or ask for something to be looked up, for example `what is on this page? https://example.com`. The assistant reads pages as text and can click and search on them. It does not log in, buy, or post, and it cannot send screenshots of pages to Discord.

## Code, charts, and files

When the workspace is running, you can ask for calculations, charts, and small files, for example `draw a bar chart of 3, 7, 2, 5`. The bot runs code in a sandbox without network access and attaches the finished file to its answer. A file goes into a separate reply only if it cannot be added there, for example after ten files.

You can also attach files to your message, or reply to a message that has them, for example `make a chart of this` with a CSV file. The bot tells the model which files there are, and the model decides whether to copy one into the sandbox. Up to 25 MB per file. CSV, JSON, and text work best; Excel and Word files are possible; PDF files are not. Images can be resized or converted.

Other files are not sent to the LLM provider as they are. The model sees the names and whatever its code prints, so parts of the content can reach the provider that way. Charts that the model checks are sent to the provider too. See [Local development](../deployment/local-dev.md#workspace).

## `/settings`

`/settings` is the only slash command. It works in servers only, and only for the bot's owner: the account that owns the Discord application, or its team's admins and developers. Server administrators see the command, but the bot refuses them. The view times out after five minutes.

The view can:

- Turn the bot on or off for the server.
- Choose the allowed text, announcement, forum and media channels. The menu shows the current choice: tick a channel to allow it, untick it to remove it. From 25 channels on, there is one menu for adding and one for removing.
- Remove channels that were deleted from the server.

Threads follow their parent channel. Adding a thread itself has no effect; add the parent channel.

Changes apply to new messages. An answer already in progress continues.

If the policy file cannot be read or written, the view replies `Settings are unavailable. Try again later.` and writes the reason to the log. The bot denies messages until the policy is readable again.

## Conversation memory

Every member has a separate conversation in each channel and thread. With each message, Weftline sends the model the last 20 exchanges of that conversation, including tool results. Older ones are left out. If the conversation is still too long for the model, Weftline tries again with half of it.

Conversations do not expire with time and survive restarts. To start over, mention the bot with only `reset`, `new chat`, `重置`, `重設`, `重置對話`, `重設對話`, `清除對話`, `清空對話` or `新對話`. Only the bot's owner can do this, and it affects only the owner's own conversation in that channel or thread. It does not work while the bot is still answering you. The model no longer sees the old messages, but they stay in Weftline's database.

To change the number of exchanges, set `history_runs` under `agents.rosetta-bot` in `weftline/weftline.yaml` and restart Weftline. `0` turns the memory off.

One answer can take up to 40 model calls (`max_turns` in the same place). An answer that needs more fails, and the bot log shows `code=max_turns`.

## Limits and behavior summary

| Area | Behavior |
|---|---|
| Chat trigger | Exact bot mention, or a reply to the bot |
| DM | Ignored |
| Bots and webhooks | Ignored |
| Session | One run per guild, channel, and user |
| Concurrency | Weftline default is three LLM runs total (`limits.llm.concurrency`) |
| Answer length | 1900 characters per message, split at safe boundaries |
| Quoted reply | Up to 2000 characters, treated as data |
| Music search | One best match for a name; full playlist for a playlist URL |
| Music queue conflict | One voice channel per server |
| Volume | Fixed by `MUSIC_VOLUME`, no normalization |
| MyGO resolution | 240, 360, or 720; lower retries down to 160 |
| GIF rendering | 90-second budget, at most two at once |
| Tool timeouts | 90 seconds for play, 120 seconds for MyGO send |
