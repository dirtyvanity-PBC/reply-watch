# reply-watch

Watches public upstream issues and pull requests that involve [dirtyvanity](https://github.com/dirtyvanity) for
comments and reviews from people, merges, closes and checks turning red (bot notes such as CodeRabbit, Copilot,
codecov and azure-pipelines are ignored, the owner 2026-12-08). Every 15 minutes, a GitHub Actions run searches
GitHub for open public issues and PRs that involve him outside his own accounts, compares them with the last run
(`tracking/watch-state.json`), and comments on the reply inbox (the open draft PR from branch `reply-inbox`) when
something changed. Our own comments are not reported.

It reads only public data, with the built-in Actions token. Nothing here is secret. The repo is public so the runs
cost no Actions minutes (the owner's call, 2026-12-06).

The source of truth is dirtyvanity-PBC/oss-contributions (private): `tools/reply_watch.py`, its tests and this
folder (`reply-watch/`) live there, and `tools/publish-reply-watch.sh` copies them here automatically when they
change there. Change them there, not here.

It also runs the issue harvest every 3 hours (`tools/harvest.py`, `.github/workflows/harvest.yml`), which feeds discovery:
it lives here for the free public Actions minutes.
