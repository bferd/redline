# Contributing to Redline

Thanks for wanting to help. Bug reports, ideas and pull requests are all welcome.

## Reporting a bug or asking for a feature

Open an issue and pick the matching form. For a bug, the more of these you can include, the faster it gets fixed:

- What you did, what you expected, and what happened instead.
- The Redline version (the image tag or the commit) and how you run it (Docker, Compose, bare).
- Your GPU and the driver shown by `vainfo` inside the container.
- The job log, from the **Log** link on the job in the page.

Please remove personal information (names, addresses, URLs, keys) from anything you paste. Never paste the contents of `settings.json`, because it can hold notification URLs and API keys.

For a security problem, do not open a public issue. See [SECURITY.md](SECURITY.md).

## Before you start on a pull request

For anything bigger than a small fix, open an issue first so we can agree on the idea before you spend time on it.

Redline is deliberately small: a Python server (`server.py`), a queue runner (`runner.py`), shared code (`common.py`) and one web page (`index.html`). Please keep it that way:

- No new runtime dependencies unless there is a strong reason.
- No hard coded paths, host names, addresses, or anything specific to one person's setup. Put such things in a setting.
- Keep the page working on a phone screen.
- Use plain language in the page and in messages.

## Making a change

1. Fork the repository and make your change on a branch.
2. Run it and try the change by hand, and describe in the pull request what you tried.
3. Run the smoke tests from the repository root: `python3 -m unittest discover -s tests -v`. They start the real server on a free port with a temporary config folder, use only the Python standard library, and take a few seconds. If you add a feature or setting, add a test for it in `tests/test_smoke.py`.
4. Open a pull request against the `development` branch (not `main`, and a check fails any pull request that targets `main`). Fill in every section of the template, including AI use. A draft pull request is fine while you are still working.

Work is collected on `development`. When it has been tried and is ready, it is merged into `main`, and that builds the published image.

Keep each pull request to one change, and keep commit messages short and plain.

## Using AI tools

AI tools are fine to use. In the pull request, say which tool you used and what it did. You are responsible for the change, so read all of it and try it yourself before you open the pull request. Pull requests that are unread or untried AI output will be closed. If you use an AI coding tool, it should follow [AGENTS.md](AGENTS.md).

## Automatic checks

Every pull request runs three checks: the smoke tests, a check that the target branch is `development`, and a check that the sections "What this changes", "How you tried it" and "AI use" of the template are filled in. Fix any that fail before asking for a review.

## Testing safely

Use a throwaway media folder with short test clips, never your real library. Point `REDLINE_HOME` at an empty folder so your own settings and queue are not touched.

## License

Redline is released under the GPL-3.0 license (see [LICENSE](LICENSE)). By contributing you agree that your contribution is licensed the same way.
