# AGENTS.md

Redline is a small web queue app for re-encoding movie files. Read [CONTRIBUTING.md](CONTRIBUTING.md) first.

## Layout

- `server.py`: the web server and its API
- `runner.py`: the queue runner
- `common.py`: shared code and settings
- `index.html`: the whole web page
- `tests/test_smoke.py`: the smoke tests

## Rules

- No new runtime dependencies unless there is a strong reason.
- Nothing specific to one person's setup in the code: no paths, host names, addresses or keys. Use a setting instead.
- Never read, print or commit a real `settings.json`.
- Keep the page working on a phone screen, and use plain language in the page and in messages.
- Run `python3 -m unittest discover -s tests -v` before you finish. Add a test for a new feature or setting.
- One change per pull request. Pull requests go against `development`, never `main`.
- Say in the pull request that AI was used and what it did.
- Test with short throwaway clips and a `REDLINE_HOME` that points at an empty folder, never a real library.
