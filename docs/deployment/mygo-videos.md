# MyGO Videos

MyGO scene search needs a prepared library: a `data.json` index and one video per episode. The download script builds it in `mygo-ave-video/`.

## Requirements

- `bash`
- `yt-dlp`
- `ffmpeg`
- `wget`
- Enough disk space for the episodes and network access to YouTube and GitHub

The script checks for `yt-dlp`, `ffmpeg`, and `wget` before it downloads anything. It does not install them.

## Prepare the library

From the repository root:

```bash
bash scripts/mygo-ave-preprocess.sh
```

The script resolves the repository root from its own location, so it can be run from another directory. Output goes to `<repository>/mygo-ave-video/`.

It downloads 24 source videos. The combined first three episodes are split into three files, so the final library has 26 videos:

```text
mygo-ave-video/
  1-1.mp4
  1-2.mp4
  1-3.mp4
  1-4.mp4
  ...
  2-13.mp4
  data.json
```

`data.json` comes from the Its-MyPicDB project and maps subtitle scenes to segment IDs, seasons, episodes, and frame ranges.

## What the script does

- Creates `mygo-ave-video/` if it does not exist.
- Skips a file that already exists; re-running the script is safe.
- Downloads the combined episodes 1-3 and splits them at 23:50 and 47:30 into `1-1.mp4`, `1-2.mp4`, and `1-3.mp4` using stream copy.
- Downloads each other episode as `{season}-{episode}.mp4`.
- Downloads `data.json` to a temporary file and moves it into place only after a successful download.
- Uses temporary directories and files, so a failed download does not leave a half-written final file.
- Keeps existing episode files and leaves unrelated files alone. It never deletes an episode file. It does replace `data.json` with a fresh download on each run.
- Prints a list of failed items and exits with status 1 if any download or split fails. Re-run it to retry only the missing pieces.

## Use it with the bot

The bot reads `MYGO_DIR`, which defaults to `mygo-ave-video`. Production Compose mounts `./mygo-ave-video` at `/app/mygo-ave-video` read-only and sets `MYGO_DIR=/app/mygo-ave-video`.

Only scenes whose episode video exists are returned by search. If `data.json` or the videos are missing, the bot still starts; MyGO requests return `unavailable`.

The bot image includes FFmpeg. When running the bot directly on the host, install `ffmpeg` and `ffprobe` yourself.

## Storage and version control

`mygo-ave-video/` is ignored by git and is not part of the Docker image. Do not commit the videos. The directory can be large; keep it on a volume or disk with enough free space.

## Next

- [Docker Compose](docker-compose.md)
- [Using the bot](../guide/using.md)
