# Redline

Redline is a web page with a queue for shrinking a movie library. It re-encodes big remuxes to HEVC on your Intel or AMD GPU, or copies the video as is, and it can turn DVD and Blu-ray discs (ISO, VIDEO_TS, BDMV) into MKV files. Every result is checked before the original is offered for deletion.

It runs two small Python programs with no extra Python packages: a web server and a queue runner. The work is done by ffmpeg.

## What it does

- **Library scan** with a suggestion for each file (re-encode, leave it, how much space it would free), sortable and filterable.
- **Add job** for a single file or disc: pick the video mode, bitrate, audio tracks and subtitle tracks, rename tracks, see the projected size.
- **Hardware encoding** to HEVC (10-bit for HDR) through VAAPI, with HDR10 information carried over.
- **Checks after every job**: duration, track counts, HDR flag. A before and after **Compare** view with a closeness score.
- **Dialogue Leveler**: adds an extra audio track that lifts voices and evens out loud and quiet parts.
- **Subtitles**: search OpenSubtitles, check the timing with ffsubsync, save next to the film or add to the MKV.
- **Discs**: DVD titles and Blu-ray playlists with preview frames and clips, copy or re-encode, LPCM saved as FLAC.
- **My TV and amp** settings so the suggestions only keep the audio and video your equipment can play.
- Queue controls (start, stop after current, pause, reorder, edit), quiet hours, notifications through [Apprise](https://github.com/caronc/apprise), running totals, and a small JSON endpoint (`/ha`) for a Home Assistant sensor.

## Requirements

- A Linux host with an Intel or AMD GPU that works with VAAPI (`/dev/dri/renderD128`). 10-bit HEVC encoding needs Intel Kaby Lake or newer, or an equivalent AMD GPU.
- Docker with Compose, on x86-64.
- NVIDIA GPUs are not supported.
- Encrypted DVDs (CSS) and Blu-rays with AACS cannot be read. Make a decrypted copy first.

## Quick start

1. Make a folder for Redline and save `docker-compose.yml` from this repository in it.
2. Edit the two volume lines: `./config` holds Redline's settings, queue and logs; the second path is the folder with your movies.
3. Find the group id of `render` on the host and put it in `RENDER_GID` (or edit the number in the file):

   ```
   getent group render | cut -d: -f3
   ```

4. Start it:

   ```
   docker compose up -d
   ```

5. Open `http://<host>:8080`, then open **Settings** to set the media folder, target bitrates, notifications and your TV and amp.

To check that the GPU is visible inside the container:

```
docker exec redline vainfo
```

## Settings and environment variables

Almost everything is changed in the **Settings** panel and saved in `/config/settings.json`. The environment variables are for things that must be known before the page loads.

| Variable | Default | Meaning |
| --- | --- | --- |
| `REDLINE_HOME` | `/config` | Folder for settings, queue, logs and state |
| `REDLINE_PORT` | `8080` | Port the page listens on |
| `REDLINE_LISTEN` | `0.0.0.0` | Address the page listens on |
| `REDLINE_ALLOWED_CLIENTS` | blank (everyone) | Comma separated networks and addresses allowed to open the page, for example `192.168.0.0/24`. Overrides the setting in the panel, which helps if you lock yourself out |
| `REDLINE_MEDIA_ROOT` | `/media` | Media folder written into `settings.json` on the first start only |
| `REDLINE_SUBS_API` | OpenSubtitles | Different subtitle API address, for testing |

Redline has no login of its own. Keep it on your own network or put it behind a reverse proxy that signs people in. It shows the signed-in name when the proxy sends a `Remote-User` or similar header.

## Things to know

- **Restarting the container stops a running encode, and it starts again from 0 percent.** The queue itself is kept in `/config` and survives restarts.
- Files are written next to the original as `<name>.mkv.redline-partial` and renamed when the check passes. Redline never overwrites an existing file.
- **Delete original** is off by default and always asks twice.
- Subtitle search needs a free OpenSubtitles API key (Settings > Subtitles). ffsubsync is included in the image. To leave it out and make the image smaller, build with `--build-arg INSTALL_FFSUBSYNC=0`.
- The container runs as root so it can use the GPU device and write beside your files. If you run it as another user, that user needs access to `/dev/dri`, `/config` and the media folder.
- A GPU that is busy with other work (Plex or Jellyfin transcoding) will slow encodes down.

## Building the image yourself

```
docker build -t redline .
```

The GitHub Action in `.github/workflows/docker.yml` builds the image and publishes it to GitHub Container Registry on every push to `main` and on version tags such as `v1.0.0`.

## Running without Docker

You need Python 3, ffmpeg with VAAPI, ffprobe, mediainfo, mkvtoolnix, Apprise and the VAAPI driver for your GPU. Then:

```
REDLINE_HOME=/path/to/data python3 runner.py &
REDLINE_HOME=/path/to/data python3 server.py
```

Copy `index.html` into the data folder first; the web server reads it from there. On a server you would run the two programs as systemd services; restarting the runner stops a running encode, restarting the web server does not.

## License

GPL-3.0, see `LICENSE`. The Barlow fonts embedded in the page are under the SIL Open Font License 1.1, see `fonts-licenses/Barlow-OFL.txt`.
