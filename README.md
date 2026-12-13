# Redline

Redline is a WUI for shrinking your movie library without sacrificing visual or audible quality. It scans your video files with ffprobe. Each file gets a suggestion based on what your own Media Centre can play, and shows the potential space savings. Sort and filter the list to find the files worth doing first, then add a file or a whole disc to the queue.

For each job you choose the video mode, either a copy as is or a re-encode to HEVC on your Intel or AMD GPU, along with the bitrate, the audio tracks and the subtitle tracks to keep. You can rename tracks, level out the dialogue in an extra audio track, and find subtitles online and fix their timing by ear. It also turns DVD and Blu-ray discs into MKV files.

Every result is automatically verified against its source and a before and after Compare view with the original and new frames and zoom in full resolution lets you see the difference for yourself before you remove the original. The queue comes with quiet hours, notifications and a REST endpoint.

## Features

### Library
- Scans a folder and reads every video file with ffprobe. Each file gets a suggestion (Re-encode or Leave it) and the space it would free.
- The target bitrates and thresholds behind each verdict are settings you can change.
- Results are saved, so later scans only read files that changed.
- A Duplicates filter groups files with the same title and year (or season and episode) and about the same length. Different editions, extras and featurettes are left out, and the length tolerance is a setting.
- Compare shows a duplicate group side by side. You can keep the files, set an edition so Plex lists them separately (the file and its subtitles are renamed to `Name (Year) {edition-X}.ext`), or delete one copy if **Allow deleting** is on.
- A checkbox hides files already done in Redline. It switches off when you change the filter.
- Stale size and bitrate tags that some releases carry are ignored, so a small file is not mistaken for a remux.
- Recommendations come from what you set in "My TV and amp". You tell Redline what your TV and amp can play, and every verdict and track suggestion is decided from that.

### Add job
- Select Copy as is or Re-encode to HEVC, with a bitrate slider and the projected size.
- Audio and subtitle tracks come pre-selected with a recommendation for each, based on the settings you choose for your media centre's capabilities. You can change any of them.
- Rename tracks by hand or with Suggest names, and see the bitrate of each audio track.
- Settings decide whether audio and subtitle names start as the file's own names or as suggested names, like "English SDH". You can edit each name before adding the job.
- Preview a subtitle track before keeping it.
- Add a job by browsing your folders, or straight from the Library by opening a file.
- Edit a queued job before it runs.

### Hardware encoding
- HEVC through VAAPI on an Intel or AMD GPU, 10-bit for HDR, with HDR10 information carried over.

### Checks and Compare
- Every job is checked automatically: duration, track counts and the HDR flag must match the source.
- A before and after Compare view with a slider or a flip, zoom, and a closeness score.
- The original is only offered for deletion after the check passes.
- In the Finished list, open any job to see the original and the new file side by side, with dropped and added tracks marked.

### Dialogue Leveler
- Choose to add an extra audio track that lifts voices and evens out loud and quiet parts.
- Select the source track, channels, strength, loudness, bitrate and track name, and listen to a preview first.

### Subtitles
- Search OpenSubtitles. Results are ranked logically.
- Auto-timing against the film's audio, with a progress bar.
- Select the adjusted or the original timing, and preview spot checks with the subtitles shown in real time.
- Fine tune by ear: a shift slider and a speed (frame rate) correction counted from the first line. Short subtitles, such as forced ones, get their first, middle and last line as spots.
- Add it to the file as a track, or optionally save it next to the film as an .srt file.

### Discs
- DVD titles and Blu-ray playlists, with size, tracks, preview frames and short preview clips.
- Copy to MKV or re-encode to HEVC, with deinterlacing for DVD video. LPCM audio is saved as FLAC.
- Measured bitrates per stream and a projected size that follows the tracks you keep.
- Name tracks, preview subtitles, and use the Dialogue Leveler and subtitle search.

### My TV and amp
- Select which formats your equipment can play: Dolby Vision, Dolby Digital, Dolby Digital Plus, TrueHD, Atmos, DTS, DTS-HD High Resolution, DTS-HD MA and DTS:X.
- Suggestions then keep only what is best for your setup.

### Queue
- Quiet hours, so encoding only runs when you want it to.
- Waits and retries when network drives drop (if you are using them), and notices a stalled encode.
- Running totals for space freed, films done and encode time, plus live CPU and GPU meters and a processing log.
- A "History and saved jobs" section in Settings shows how much space the finished list and saved job files use, lets you view the newest 200 entries, and clears either one.

### Notifications and REST endpoint
- Notifications through [Apprise](https://github.com/caronc/apprise) (to a very large number of services, including Telegram, Discord, Slack, Pushover, ntfy, Gotify, Home Assistant and email) when a job starts, finishes or fails, and when the queue finishes.
- A small REST endpoint (`/rest`) that returns JSON, for a Home Assistant sensor or any other tool.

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

Redline has no login of its own. Keep it contained to your own internal network or put it behind a reverse proxy that signs people in. It shows the signed-in name when the proxy sends a `Remote-User` or similar header, and a logout URL is configurable.

## Things to know

- **Restarting the container stops a running encode, and it starts again from 0 percent.** The queue itself is kept in `/config` and survives restarts.
- Files are written next to the original as `<name>.mkv.redline-partial` and renamed when the check passes. Redline never overwrites an existing file.
- **Allow deleting** is off by default, and every delete asks twice.
- Subtitle search needs a free OpenSubtitles API key (Settings > Subtitles). ffsubsync is included in the image. To leave it out and make the image smaller, build with `--build-arg INSTALL_FFSUBSYNC=0`.
- The container runs as root so it can use the GPU device and write beside your files. If you run it as another user, that user needs access to `/dev/dri`, `/config` and the media folder.
- A GPU that is busy with other work (Plex or Jellyfin transcoding) will slow encodes down.
- The container needs the GPU device passed in. `docker-compose.yml` already does this (`/dev/dri`); with `docker run`, add `--device /dev/dri`. Without it, copy jobs still work but re-encode jobs cannot run.
- The first Library scan reads every file with ffprobe, so the time depends on the size of your library and how fast your drives are. Mine was 8 TB in about 3 minutes. Later scans reuse the saved results for files that have not changed and are almost instant.

## Building the image yourself

```
docker build -t redline .
```

The GitHub Action in `.github/workflows/docker.yml` builds the image and publishes it to GitHub Container Registry on every push to `main` and on version tags such as `v1.0.0`.

## License

GPL-3.0, see `LICENSE`. The Barlow fonts embedded in the page are under the SIL Open Font License 1.1, see `fonts-licenses/Barlow-OFL.txt`.
