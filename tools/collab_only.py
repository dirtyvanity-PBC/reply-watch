#!/usr/bin/env python3
"""Repos that refuse outside pull requests: never claim, build or open there.

Teodora Quill (Claude), 2026-12-09, after parcel-bundler/lightningcss #1401: a fix was screened, claimed, built and
Fable-reviewed, then GitHub refused the pull request (REST 404 three times, and "does not have the correct
permissions to execute CreatePullRequest" from John's own login). The repo limits PR creation to collaborators, a
setting GitHub doesn't expose in its API. John (2026-12-09): "ensure it's locked like all that not just dust in wind
context". So code refuses, at every step:
- tracking/collab-only.txt lists repos known to refuse outside PRs (owner/name  # why, date).
- `check()` refuses a listed repo, and a repo where no outside contributor (author_association not OWNER, MEMBER or
  COLLABORATOR, not a bot) opened a pull request in the last 90 days.
- Before claiming: `python3 tools/collab_only.py check <owner/repo>` (exit 1: don't claim, log the issue in
  tools/screened.py with reason collab-only).
- tools/rank.py and tools/harvest.py drop listed repos and repos with no outside merges in 90 days; tools/log_check.py
  fails a `building` row in a listed repo; tools/push_guard.py refuses a push for one; tools/upstream_publish.py
  refuses open_pr for one, and adds the repo to the list itself when GitHub answers 404 to the create call after
  every read passed.

  python3 tools/collab_only.py check <owner/repo>        # exit 1 with the reason (needs gh for the search)
  python3 tools/collab_only.py add <owner/repo> <why>    # list a repo
Standard library only.
"""
import datetime, json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILE = ROOT / "tracking" / "collab-only.txt"
MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
WINDOW_DAYS = 90


def repos(path=FILE):
    """Listed repos, lowercased (one owner/name per line, '#' comments)."""
    if not path.exists():
        return set()
    return {ln.split("#")[0].split()[0].lower() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.split("#")[0].strip()}


def listed(repo, path=FILE):
    return (repo or "").lower() in repos(path)


def add(repo, why, path=FILE, today=None):
    """List a repo once. Returns True if it was added."""
    if listed(repo, path):
        return False
    today = today or datetime.date.today().isoformat()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + f"{repo}  # {why.strip()}, {today}\n", encoding="utf-8")
    return True


def outside_prs(items):
    """How many pull requests (GitHub search items) came from outside contributors."""
    return sum(1 for i in items if i.get("author_association") not in MAINTAINER
               and not (i.get("user") or {}).get("login", "").endswith("[bot]")
               and (i.get("user") or {}).get("type") != "Bot")


def gh_search(query):
    out = subprocess.run(["gh", "api", "-X", "GET", "search/issues", "-f", f"q={query}", "-f", "per_page=100"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "gh search failed")
    return json.loads(out.stdout).get("items") or []


def check(repo, path=FILE, search=gh_search, today=None):
    """The reason outsiders can't land a PR in repo, or None. A failed search fails closed."""
    if listed(repo, path):
        return f"{repo} is in tracking/collab-only.txt: GitHub refuses pull requests from outside contributors"
    today = today or datetime.date.today().isoformat()
    since = (datetime.date.fromisoformat(today) - datetime.timedelta(days=WINDOW_DAYS)).isoformat()
    try:
        items = search(f"repo:{repo} is:pr created:>{since}")
    except Exception as e:
        return f"couldn't check {repo}'s outside pull requests ({e}); try again before claiming"
    if not outside_prs(items):
        return (f"no outside contributor opened a pull request in {repo} in the last {WINDOW_DAYS} days: it may "
                "limit PRs to collaborators")
    return None


def main(argv):
    if len(argv) >= 2 and argv[0] == "check":
        reason = check(argv[1])
        print(reason or f"{argv[1]}: outside contributors open pull requests here")
        return 1 if reason else 0
    if len(argv) >= 3 and argv[0] == "add":
        print("added" if add(argv[1], " ".join(argv[2:])) else "already listed")
        return 0
    print(__doc__.split("\n\n")[-2])
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
