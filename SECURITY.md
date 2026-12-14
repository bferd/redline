# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem.

Use GitHub's private reporting instead: open the **Security** tab of this repository and choose **Report a vulnerability**. Include what you found, how to reproduce it, and which version you tested.

This is a hobby project, so there is no fixed response time, but reports are taken seriously and I will reply as soon as I can.

## Things to know

- Redline has no login of its own. It is meant to run on an internal network or behind a reverse proxy that signs people in. Do not expose it directly to the internet.
- Settings can hold notification URLs and an OpenSubtitles key, saved in `settings.json` in the config folder. Keep that folder private and out of backups you share.
- The Allowed clients setting limits which networks may open the page.

## Supported versions

Only the latest release (the `latest` image) gets fixes.
