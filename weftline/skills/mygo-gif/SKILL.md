---
name: mygo-gif
description: Find a scene from BanG Dream! It's MyGO!!!!! or Ave Mujica by its subtitle and post it as a GIF. Read before using any rosetta__mygo_* tool.
---

# MyGO scene GIFs

1. Call `rosetta__mygo_search(text, limit)` with words from the line of dialogue.
2. Pick the scene that fits best.
3. Call `rosetta__mygo_send(segment_id, resolution)` with its `segment_id`. The GIF is attached to your answer.

## Searching

- The search finds subtitles that contain `text` exactly. Only letter case, spaces, and full or half width are ignored. It does not understand descriptions, synonyms, or typing mistakes.
- Search for a short, distinctive part of the line, not the whole sentence. One spoken sentence can be split over several subtitles.
- If nothing matches, try once or twice more with a shorter part or different wording before you say that you found nothing.
- Results contain only the subtitle, season, and episode. They do not say who speaks or what the picture shows, so do not claim to know.
- Only scenes whose video exists are returned. These are prepared clips from the show; you cannot draw or change scenes.

## Sending

- `resolution` may be `240`, `360`, or `720`. Leave it out unless the user asks for a specific quality.
- Say that the GIF is attached only after the tool returned `ok: true`.

## Error codes

- `unavailable`: the scene library is not available right now.
- `scene_not_found`: that scene no longer exists; search again.
- `render_failed`: the GIF could not be rendered.
- `too_large`: the GIF is too large for Discord even at the lowest resolution.
- `send_failed`: Discord refused the upload.
