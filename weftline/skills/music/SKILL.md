---
name: music
description: Play music in a Discord voice channel and control the shared queue (play, skip, stop, shuffle, loop, remove or move tracks, what is playing). Read before using any rosetta__music_* tool.
---

# Music

One queue is shared by the whole server. Use these tools:

- `rosetta__music_search(keyword, limit)`: search for tracks.
- `rosetta__music_play(url, loop, shuffle, top)`: play a track or add it to the queue.
- `rosetta__music_skip()`: skip the current track.
- `rosetta__music_stop()`: stop playback, clear the queue, and leave the voice channel.
- `rosetta__music_shuffle()`: shuffle the upcoming tracks.
- `rosetta__music_set_loop(loop)`: set the loop mode to `off`, `one`, or `queue`.
- `rosetta__music_remove(positions)`: remove upcoming tracks.
- `rosetta__music_move(position, to)`: move an upcoming track; `to` 1 plays it next.
- `rosetta__music_queue(limit)`: show what is playing and what comes next, with positions.

## Rules

- If the user gives a URL, pass it straight to `rosetta__music_play`.
- Before you remove or move a track, get the current positions from `rosetta__music_queue`, with a higher `limit` if the track is not among the first ones. Remove several tracks in one call, because positions change afterwards. The track that is playing is not in the queue; skip it instead.
- If the user gives only a song name or artist, call `rosetta__music_search` first, then play the best match. If nothing matches, say that you found nothing; do not invent a result.
- `loop`, `shuffle`, and `top` of `rosetta__music_play` are optional. Use `top` when the user wants the track to jump the queue.
- An error containing `missing required context key: discord.voice_channel_id` means the user is not in a voice channel. Ask them to join one and try again.
- To check playback or whether a request landed, call `rosetta__music_queue`.
- You cannot change the volume, pause, resume, or seek. Say so plainly instead of implying the bot can.

## Error codes

- `backend_unavailable`: the music service is not reachable; try again later.
- `channel_not_found`: that voice channel no longer exists.
- `not_voice_channel`: the target is not a voice channel.
- `user_not_in_channel`: the user is not in that voice channel; ask them to join it.
- `bot_permission_denied`: the bot lacks permission to join or speak there; an administrator must grant it.
- `player_channel_conflict`: the bot is already playing in another voice channel in this server; join that channel or stop the current playback first.
- `not_playing`: nothing is playing right now.
- `no_tracks_found`: no track matched the search or URL.
- `position_not_found`: the queue has no track at that position; nothing was changed. Look at the queue again.
