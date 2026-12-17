![Redline](docs/header.png)

Redline is a WebUI for shrinking your movie library without losing visual or audible quality. It scans your video files with ffprobe, suggests what to do with each one based on what your own Media Centre can play, and shows the space you would save. Sort and filter the list, then add a file or a whole disc to the queue.

For each job you choose a copy as is or a re-encode to HEVC on your Intel or AMD GPU, plus the bitrate and the audio and subtitle tracks to keep. You can rename tracks, add a dialogue-leveled audio track, and find subtitles online and fix their timing by ear. It also turns DVD and Blu-ray discs into MKV files.

Every result is verified against its source, and a before and after Compare view lets you check the difference yourself before you remove the original. The queue has quiet hours, notifications and a REST endpoint.

## Features

### Library
The Library lists every video in one folder tree, with a verdict for each file.

**Scanning**
- Set the **Library folder** in Settings. Blank means the whole media root. The file browser opens there too.
- Redline reads each video with ffprobe and also finds DVD and Blu-ray disc images and folders.
- Results are saved, so later scans only read files that changed.
- **Folders to skip** leaves folders out. Enter a full path to skip one folder, or a plain name to skip every folder with that name.

**Verdicts**
- Each file is marked Re-encode or Leave it, with the space it would free.
- The verdict comes from your "My TV and amp" settings and the bitrate thresholds, which you can change.
- Wrong size and bitrate tags in the file are ignored, so a small file is not mistaken for a remux.

**Filters**
- **Duplicates** groups files with the same title and year (or season and episode) and about the same length. The length tolerance is a setting. Extras, featurettes and parts of one movie (pt1, pt2) are left out.
- **Discs** shows every DVD and Blu-ray found, with its size and the video files that likely came from it. Open a row to see the match score, compare the video with what Redline would make, or delete it to make a better rip.

**Compare and editions**
- **Compare** shows a duplicate group side by side, with a slider, flip and a Play view.
- **Organize** walks you through a group: same file or different, which to keep, the name and where each file goes. Names follow a template in Settings. Files can move to another folder or disk, and Undo puts them back.
- Give each file a Plex-readable edition tag so Plex lists them separately.
- Or delete one copy, if **Allow deleting** is on.

![Library](docs/library.png)

### My TV and amp
- Tick the formats your equipment can play: Dolby Vision, Dolby Digital, Dolby Digital Plus, TrueHD, Atmos, DTS, DTS-HD High Resolution, DTS-HD MA and DTS:X. Suggestions keep only what is best for your setup.

### Add job
- Copy as is or re-encode to HEVC, with a bitrate slider and the projected size.
- Tracks come pre-selected with a recommendation based on "My TV and amp". You can change any of them, see each audio track's bitrate, and preview a subtitle track before keeping it.
- Ticking a commentary audio track also ticks the matching commentary subtitle in the same language, and unticking it clears the subtitle again. If a commentary track in your chosen languages is left unticked, Add asks you to confirm.
- Rename tracks by hand or with Suggest names. A setting decides whether names start as the file's own or as suggested names, like "English SDH". Commentary tracks keep their detail, like "Commentary by director Jane Smith".
- Add a job by browsing your folders or from the Library. Queued jobs can be edited before they run.

![Add job](docs/add-job.png)

### Hardware encoding
- HEVC through VAAPI on an Intel or AMD GPU, 10-bit for HDR, with HDR10 information carried over.

### Checks and Compare
- Every job is checked automatically: duration, track counts and the HDR flag must match the source. The original is only offered for deletion after the check passes.
- Compare shows the original and new frames with a slider or flip, zoom and a closeness score. In the Finished list, open any job to see both files side by side, with dropped and added tracks marked.

![Compare](docs/compare.png)

![Finished list](docs/finished.png)

### Dialogue Leveler
- Adds an extra audio track that lifts voices and evens out loud and quiet parts. Choose the source track, channels, strength, loudness, bitrate and name, and listen to a preview first.

![Dialogue Leveler](docs/dialogue-leveler.png)

### Subtitles
- Search OpenSubtitles, with results ranked logically.
- Auto-timing against the film's audio, with a progress bar. Choose the adjusted or the original timing and check it with spot previews that show the subtitles in real time.
- Fine tune by ear with a shift slider and a speed (frame rate) correction counted from the first line. Short subtitles, such as forced ones, get their first, middle and last line as spots.
- Add the subtitle to the file as a track, or save it next to the film as an .srt file.

![Subtitles](docs/subtitles.png)

### Discs
- DVD titles and Blu-ray playlists, with size, tracks, preview frames and short preview clips.
- Copy to MKV or re-encode to HEVC, with deinterlacing for DVD video. LPCM audio is saved as FLAC.
- Measured bitrates per stream and a projected size that follows the tracks you keep.
- Track naming, subtitle preview, the Dialogue Leveler and subtitle search work as for any other job.
- A multi-disc set (for example DVD 1, DVD 2, DVD 3) can be queued as one set of parts.
- Choose the output folder, or put the file in a new folder named like the movie. Redline suggests an optional path and title to keep your files organized.
- Optional Target bitrate SD in Settings.
- Optionally overwrite an existing file, only after the new file passes the check.

### Queue
- Quiet hours, so encoding only runs when you want it to.
- Waits and retries when network drives drop, and notices a stalled encode.
- Running totals for space freed, films done and encode time, live CPU and GPU meters and a processing log.

### Notifications and REST endpoint
- Notifications through [Apprise](https://github.com/caronc/apprise) (to a very large number of services, including Telegram, Discord, Slack, Pushover, ntfy, Gotify, Home Assistant and email) when a job starts, finishes or fails, and when the queue finishes.
- A small REST endpoint (`/rest`) that returns JSON, for a Home Assistant sensor or any other tool.
- A webhook (Settings, Notifications) that posts each event as JSON to any http or https address, for example a Home Assistant webhook trigger. Events: started, done, failed, queue stopped and queue finished.

## Requirements

- A Linux host with an Intel or AMD GPU that works with VAAPI (`/dev/dri/renderD128`). 10-bit HEVC needs Intel Kaby Lake or newer, or an equivalent AMD GPU.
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

5. Open `http://<host>:8080`, then open **Settings** to set the media root and Library folder, target bitrates, notifications and your TV and amp.

To check that the GPU is visible inside the container:

```
docker exec redline vainfo
```

## Settings and environment variables

Almost everything is changed in the **Settings** panel and saved in `/config/settings.json`. The environment variables are for things that must be known before the page loads.

A **History and saved jobs** section in Settings shows how much space the finished list and saved job files use, lets you view the newest 200 entries, and clears either one.

| Variable | Default | Meaning |
| --- | --- | --- |
| `REDLINE_HOME` | `/config` | Folder for settings, queue, logs and state |
| `REDLINE_PORT` | `8080` | Port the page listens on |
| `REDLINE_LISTEN` | `0.0.0.0` | Address the page listens on |
| `REDLINE_ALLOWED_CLIENTS` | blank (everyone) | Comma separated networks and addresses allowed to open the page, for example `192.168.0.0/24`. Overrides the setting in the panel, which helps if you lock yourself out |
| `REDLINE_MEDIA_ROOT` | `/media` | Media folder written into `settings.json` on the first start only |
| `REDLINE_SUBS_API` | OpenSubtitles | Different subtitle API address, for testing |

Redline has no login of its own. Keep it on your internal network or behind a reverse proxy that signs people in. It shows the signed-in name when the proxy sends a `Remote-User` or similar header, and a logout URL is configurable.

## Things to know

- **Restarting the container stops a running encode, and it starts again from 0 percent.** The queue itself is kept in `/config` and survives restarts.
- Files are written next to the original as `<name>.mkv.redline-partial` and renamed when the check passes. Redline never overwrites an existing file. **Allow deleting** is off by default, and every delete asks twice.
- Subtitle search needs a free OpenSubtitles API key (Settings > Subtitles). ffsubsync is included in the image. To leave it out and make the image smaller, build with `--build-arg INSTALL_FFSUBSYNC=0`.
- The container runs as root so it can use the GPU device and write beside your files. If you run it as another user, that user needs access to `/dev/dri`, `/config` and the media folder.
- A GPU busy with other work (Plex or Jellyfin transcoding) slows encodes down. Without the GPU device (already in `docker-compose.yml`; with `docker run`, add `--device /dev/dri`), copy jobs still work but re-encode jobs cannot run.
- The first Library scan reads every file with ffprobe, so the time depends on your library size and drive speed (mine was 8 TB in about 3 minutes). Later scans reuse the saved results and are almost instant.

## Building the image yourself

```
docker build -t redline .
```

The GitHub Action in `.github/workflows/docker.yml` builds the image and publishes it to GitHub Container Registry on every push to `main` and on version tags such as `v1.0.0`.

## License

GPL-3.0, see `LICENSE`. The Barlow fonts embedded in the page are under the SIL Open Font License 1.1, see `fonts-licenses/Barlow-OFL.txt`.
