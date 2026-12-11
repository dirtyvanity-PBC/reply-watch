#!/usr/bin/env python3
"""Reply watch: notice maintainer replies on upstream PRs and issues without the owner's Mac.

Hazel (Claude), 2026-12-06. The Mac loop (~/oss-watch) died whenever its Remote Control session parked, and a
maintainer reply went unseen. This runs in GitHub Actions (reply-watch.yml), reads only public upstream data with the
built-in token, and comments on the reply inbox (a draft PR in this repo) when something needs us: a person's
comment or review, a merge or close, or a check turning red. Bot notes (CodeRabbit, Copilot, codecov, azure-pipelines)
are not reported (the owner, 2026-12-08). A session
subscribed to that PR wakes on the comment; any session can also read the inbox's comments.

What it watches comes from tracking/contributions.csv, so there is no second list to keep: for each issue URL, the
last row decides; statuses in ACTIVE are watched, and so is every pull request URL in that issue's notes that the owner
(dirtyvanity) opened. tracking/watch-extra.txt adds lines "owner/repo number pr|issue" by hand.

  python3 tools/reply_watch.py              # check, print what changed, update the state file
  python3 tools/reply_watch.py --search     # also find items by GitHub search (every open public issue or PR that
                                            # involves the owner outside his own accounts); the public reply-watch repo
                                            # uses only this, since it has no contributions.csv
  python3 tools/reply_watch.py --dry-run    # check and print, change nothing
  python3 tools/reply_watch.py --page       # after a run: refresh the status page on news, at most every 15 min
  --search also reports INVITE items: open, unassigned issues labeled help wanted (or accepting
  PRs, up-for-grabs) opened in the last 3 days in a repo that has merged a PR of the owner's. A maintainer who merged our
  work and asks for help is the best lead there is (the owner, 2026-12-08: SqlServerDsc #2503 nearly went unseen).
Items watched last run and still open stay watched, so a close or merge is reported after search stops finding them.
State: tracking/watch-state.json. With no state yet, the first run records a baseline and reports only the items
where someone else had the last word (a reply that may still be waiting on us).
Needs `gh` signed in (GH_TOKEN in Actions).
"""
import csv, datetime as dt, json, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
CSV = ROOT / "tracking" / "contributions.csv"
EXTRA = ROOT / "tracking" / "watch-extra.txt"
STATE = ROOT / "tracking" / "watch-state.json"
AUTHOR = "dirtyvanity"
OWN = ["dirtyvanity", "dirtyvanity-PBC"]
ACTIVE = {"opened", "review-fix", "watch", "asked", "pushed"}
ISSUE_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)")


def gh(path):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{path}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def items(csv_text, extra_text=""):
    """Return {(repo, number): kind} to watch; kind is 'pr' or 'issue', or 'pr?' for a PR whose author is unchecked."""
    last, notes = {}, {}
    for row in csv.DictReader(csv_text.splitlines()):
        url = (row.get("issue_url") or "").strip()
        m = ISSUE_URL.fullmatch(url)
        if not m:
            continue
        last[url] = (row.get("status") or "").strip()
        notes.setdefault(url, []).append(row.get("notes") or "")
    out = {}
    for url, status in last.items():
        if status not in ACTIVE:
            continue
        repo, kind, n = ISSUE_URL.fullmatch(url).groups()
        out[(repo, int(n))] = "pr" if kind == "pull" else "issue"
        for note in notes[url]:
            for r, k, num in ISSUE_URL.findall(note):
                if k == "pull" and r.lower() == repo.lower():
                    out.setdefault((r, int(num)), "pr?")
    for line in extra_text.splitlines():
        parts = line.split("#")[0].split()
        if len(parts) == 3 and parts[1].isdigit() and parts[2] in ("pr", "issue"):
            out[(parts[0], int(parts[1]))] = parts[2]
    return out


def search_items():
    """Open public issues and PRs that involve the owner (author, commenter, mention) in repos he doesn't own."""
    out = {}
    for kind, flag in (("issue", "is:issue"), ("pr", "is:pr")):  # search now requires one of the two
        q = f"involves:{AUTHOR} is:open is:public {flag} " + " ".join(f"-user:{o}" for o in OWN)
        for page in range(1, 6):
            r = subprocess.run(["gh", "api", "-X", "GET", "search/issues", "-f", f"q={q}", "-f", "per_page=100",
                                "-f", f"page={page}"], capture_output=True, text=True)
            if r.returncode:
                raise RuntimeError(f"search: {r.stderr.strip()[:200]}")
            found = json.loads(r.stdout)["items"]
            for it in found:
                out[(it["repository_url"].split("/repos/", 1)[1], it["number"])] = kind
            if len(found) < 100:
                break
    return out


INVITE_LABELS = ["help wanted", "accepting prs", "accepting-pr", "up-for-grabs"]
INVITE_DAYS = 3


def search(q, pages=3):
    out = []
    for page in range(1, pages + 1):
        r = subprocess.run(["gh", "api", "-X", "GET", "search/issues", "-f", f"q={q}", "-f", "per_page=100",
                            "-f", f"page={page}"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"search: {r.stderr.strip()[:200]}")
        found = json.loads(r.stdout)["items"]
        out += found
        if len(found) < 100:
            break
    return out


def is_invite(it, since):
    """An open, unassigned issue (not a PR) with an invite label, opened at or after `since`."""
    labels = {l["name"].lower() for l in it.get("labels", [])}
    return ("pull_request" not in it and it.get("state") == "open" and not it.get("assignees")
            and labels & set(INVITE_LABELS) and it.get("created_at", "") >= since)


def invites(seen, now=None):
    """Fresh help-wanted issues in repos that merged a PR of the owner's, not reported before. Returns (new, all keys).
    One search finds the repos; each repo's recent issues come from the issues API, because invite searches with
    label lists hit GitHub's secondary rate limit after one or two queries."""
    now = now or dt.datetime.now(dt.timezone.utc)
    own = " ".join(f"-user:{o}" for o in OWN)
    repos = {it["repository_url"].split("/repos/", 1)[1]
             for it in search(f"is:pr is:merged is:public author:{AUTHOR} {own}")}
    since = (now - dt.timedelta(days=INVITE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {}
    for repo in sorted(repos):
        for it in gh(f"repos/{repo}/issues?state=open&sort=created&direction=desc&per_page=100&since={since}"):
            if is_invite(it, since):
                found[f"{repo}#{it['number']}"] = it
    fresh = {k: it for k, it in found.items() if k not in seen}
    return fresh, sorted(found)


def carried(old):
    """Items open at the last run: keep checking them until their close or merge is seen."""
    out = {}
    for key, s in old.items():
        if key.startswith("_"):
            continue
        repo, n = key.rsplit("#", 1)
        if s.get("state") == "open":
            out[(repo, int(n))] = "pr" if "merged" in s else "issue"
    return out


# Accounts that post as users but are bots. GitHub Apps show type "Bot" or a "[bot]" suffix and need no entry.
KNOWN_BOTS = {"codecov-commenter", "claassistant", "cla-bot", "msftbot", "dotnet-policy-service", "sonarcloud",
              "sonarqubecloud", "netlify", "vercel", "coveralls", "changeset-bot", "pre-commit-ci", "linux-foundation-easycla"}


def is_bot(user):
    """Bots and CI: CodeRabbit, Copilot reviews, codecov, azure-pipelines, CLA bots. Their notes are not news (the owner, 2026-12-08)."""
    login = (user.get("login") or "").lower()
    return user.get("type") == "Bot" or login.endswith("[bot]") or login in KNOWN_BOTS


def human(user):
    """Someone other than the owner and other than a bot."""
    return (user.get("login") or "").lower() != AUTHOR and not is_bot(user)


def snapshot(repo, n, kind):
    """What we compare between runs. None means skip (a PR someone else opened)."""
    issue = gh(f"repos/{repo}/issues/{n}")
    is_pr = "pull_request" in issue
    if kind == "pr?" and (not is_pr or issue["user"]["login"].lower() != AUTHOR):
        return None
    s = {"url": issue["html_url"], "title": issue["title"][:80], "state": issue["state"], "opened": issue["created_at"],
         "comments": issue["comments"], "human_last_by": None, "human_last_url": None}
    last = (issue["comments"] - 1) // 100 + 1 if issue["comments"] else 0
    for page in [p for p in (last, last - 1) if p > 0]:  # the newest comment by a person; one page back if all bots
        people = [c for c in gh(f"repos/{repo}/issues/{n}/comments?per_page=100&page={page}") if not is_bot(c["user"])]
        if people:
            s["human_last_by"], s["human_last_url"] = people[-1]["user"]["login"], people[-1]["html_url"]
            break
    if is_pr:
        pr = gh(f"repos/{repo}/pulls/{n}")
        s["merged"] = pr["merged"]
        reviews = gh(f"repos/{repo}/pulls/{n}/reviews?per_page=100")
        people = [r for r in reviews if human(r["user"])]  # a person's inline comments always come in a review
        s["human_reviews"] = len(people)
        if people:
            s["review_last"] = f'{people[-1]["user"]["login"]} {people[-1]["state"]}'
            s["review_url"] = people[-1]["html_url"]
        runs = gh(f'repos/{repo}/commits/{pr["head"]["sha"]}/check-runs?per_page=100').get("check_runs", [])
        # action_required is a first-time-contributor approval wait, not a red check of ours.
        s["checks_failed"] = sum(1 for c in runs if c["conclusion"] in ("failure", "timed_out"))
    return s


def changes(old, new):
    """News only: a person's comment or review, a merge or close, a check turning red. Bots and our own acts are not."""
    who = (new.get("human_last_by") or "").lower()
    if old is None:  # newly found: report what people already did, and red checks
        out = []
        if who and who != AUTHOR:
            out.append(f"newly watched; last comment is {new['human_last_by']}'s: {new['human_last_url']}")
        if new.get("human_reviews", 0):
            out.append(f"newly watched; review: {new.get('review_last')}: {new.get('review_url')}")
        if new.get("checks_failed", 0):
            out.append(f"newly watched; {new['checks_failed']} check(s) failing")
        return out
    out = []
    if new.get("merged") and not old.get("merged"):
        out.append("MERGED upstream")
    elif new["state"] != old["state"]:
        out.append("closed without merge" if new["state"] == "closed" else f"state {old['state']} -> {new['state']}")
    # A field missing from old state (written before 2026-12-08) is a baseline, not news.
    if ("human_last_url" in old and new.get("human_last_url") != old["human_last_url"]
            and new.get("human_last_url") and who != AUTHOR):
        out.append(f"new comment by {new['human_last_by']}: {new['human_last_url']}")
    if "human_reviews" in old and new.get("human_reviews", 0) > old["human_reviews"]:
        flag = "CHANGES REQUESTED, " if "CHANGES_REQUESTED" in (new.get("review_last") or "") else ""
        out.append(f"{flag}new review: {new.get('review_last')}: {new.get('review_url')}")
    if new.get("checks_failed", 0) and not old.get("checks_failed", 0):
        out.append(f"{new['checks_failed']} check(s) failing")
    return out


def page_news(old, new, found, baseline=False):
    """What the status page should show soon (John, 2026-12-11: "dispatch metrics.yml whenever it sees a new merge,
    opened PR, close or maintainer comment, so the page is never more than about 15 minutes behind"): one word per
    kind seen this run. A PR watched for the first time is a newly opened one; INVITE items and red checks are not
    page news. A baseline run has nothing to compare, so no news."""
    if baseline:
        return []
    kinds = set()
    for key, s in new.items():
        if not key.startswith("_") and key not in old and "merged" in s and s.get("state") == "open":
            kinds.add("opened")
    for _, what in found.values():
        for w in what:
            if w.startswith("MERGED"):
                kinds.add("merged")
            elif w.startswith("closed without merge"):
                kinds.add("closed")
            elif w.startswith(("new comment by", "new review", "CHANGES REQUESTED")):
                kinds.add("comment")
    return sorted(kinds)


PAGE_WINDOW = 15  # minutes between status-page refreshes (John, 2026-12-11: "at most one run per 15 minutes")
OSS = "dirtyvanity-PBC/oss-contributions"


def utc(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def page_plan(news, pending, runs, now, window=PAGE_WINDOW):
    """(kinds to dispatch now, kinds to hold for a later run). News held back by the 15-minute window is kept in the
    state (_page_pending) and sent by the first run after the window, so it is coalesced, never dropped. runs are
    metrics.yml's recent runs as GitHub lists them, or None when they could not be read (then dispatch: metrics.yml's
    own gate still holds the line). A run the gate skipped (under 45 s) or that was cancelled refreshed nothing."""
    kinds = sorted(set(news) | set(pending))
    if not kinds:
        return [], []
    for r in runs or []:
        if r.get("conclusion") in ("cancelled", "skipped"):
            continue
        started = utc(r.get("run_started_at") or r["created_at"])
        if r.get("status") == "completed" and (utc(r["updated_at"]) - started).total_seconds() < 45:
            continue
        if dt.timedelta(0) <= now - started < dt.timedelta(minutes=window):
            return [], kinds
    return kinds, []


def page_step(env, now=None):
    """reply-watch.yml "Refresh the status page on news": dispatch metrics.yml (and showcase.yml on a merge) for this
    run's news plus any held news, at most once per PAGE_WINDOW, and keep what is held in the state file."""
    now = now or dt.datetime.now(dt.timezone.utc)
    page = ROOT / "reply-watch-page.txt"
    news = page.read_text().split() if page.exists() else []
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    pending = state.get("_page_pending", [])
    token = env.get("DISPATCH_TOKEN", "")
    if not token:
        send, hold = [], sorted(set(news) | set(pending))
        if hold:
            print(f"::notice::page news ({' '.join(hold)}), but no OSS_DISPATCH_TOKEN secret yet; held for a later run")
    else:
        genv = dict(env, GH_TOKEN=token)
        r = subprocess.run(["gh", "api", f"repos/{OSS}/actions/workflows/metrics.yml/runs?per_page=10"],
                           capture_output=True, text=True, env=genv)
        runs = json.loads(r.stdout).get("workflow_runs") if r.returncode == 0 and r.stdout.strip() else None
        if r.returncode != 0:
            print(f"::warning::listing metrics.yml runs failed: {' '.join((r.stderr or '').split())[:300]}")
        send, hold = page_plan(news, pending, runs, now)
        if hold:
            print(f"page news ({' '.join(hold)}) held: the page refreshed under {PAGE_WINDOW} min ago")
        for wf in (["metrics.yml", "showcase.yml"] if "merged" in send else ["metrics.yml"]) if send else []:
            d = subprocess.run(["gh", "api", "-X", "POST", f"repos/{OSS}/actions/workflows/{wf}/dispatches",
                                "-f", "ref=main"], capture_output=True, text=True, env=genv)
            if d.returncode == 0:
                print(f"dispatched {wf}: {' '.join(send)}")
            else:
                why = " ".join((d.stderr or d.stdout or "").split())[:300]
                print(f"::warning::dispatch of {wf} failed ({' '.join(send)}): {why}; held for the next run")
                hold = send
        if not send and not hold:
            print("no page news")
    if state and hold != pending:
        if hold:
            state["_page_pending"] = hold
        else:
            state.pop("_page_pending", None)
        STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    return 0


GH_URL = re.compile(r"https?://github\.com/\S+")


def code(text):
    """Text in a code span. GitHub doesn't link or cross-reference anything inside one."""
    return "`" + str(text).replace("`", "'") + "`"


def report(found):
    """The inbox comment. Every upstream reference (owner/repo#n, a URL, a title that may hold one or an @mention) sits
    in a code span: the inbox repo is public, and a plain link there posts "github-actions referenced this from
    dirtyvanity-PBC/reply-watch" on the maintainers' PR (John, 2026-12-11, seen on leapfrogonline/rstr#54; tested on
    reply-watch#9: a code span makes no event, a link does)."""
    lines = ["**Reply watch** found activity that may need us. Upstream writes go through the cloud publisher.", ""]
    for key, (s, what) in sorted(found.items()):
        lines.append(f"• {code(key)} {code(s['title'])}")
        lines += [f"  • {GH_URL.sub(lambda m: code(m.group(0)), w)}" for w in what]
    return "\n".join(lines)


def main(argv):
    if "--page" in argv:
        import os
        return page_step(os.environ)
    dry = "--dry-run" in argv
    baseline = not STATE.exists()
    old = {} if baseline else json.loads(STATE.read_text())
    watch = carried(old)
    invited, invite_keys = {}, old.get("_invites", [])
    if "--search" in argv:
        watch.update(search_items())
        try:
            invited, invite_keys = invites(set(old.get("_invites", [])))
        except Exception as e:   # invites are extra; never let them blind the watch itself
            print("error: invites:", e, file=sys.stderr)
    for k, v in items(CSV.read_text() if CSV.exists() else "", EXTRA.read_text() if EXTRA.exists() else "").items():
        watch.setdefault(k, v)
    new, found, errors = {}, {}, []
    for (repo, n), kind in sorted(watch.items()):
        key = f"{repo}#{n}"
        try:
            s = snapshot(repo, n, kind)
        except RuntimeError as e:
            errors.append(str(e))
            if key in old:
                new[key] = old[key]
            continue
        if s is None:
            continue
        new[key] = s
        if baseline:
            who = s.get("human_last_by") or ""
            what = [f"last comment is {who}'s: {s['human_last_url']}"] if who and who.lower() != AUTHOR else []
        else:
            what = changes(old.get(key), s)
        if what:
            found[key] = (s, what)
    for key, it in sorted(invited.items()):
        labels = ", ".join(l["name"] for l in it.get("labels", []) if l["name"].lower() in INVITE_LABELS)
        found[key] = ({"url": it["html_url"], "title": it["title"]},
                      [f"INVITE: new {labels} issue by {it['user']['login']} in a repo that merged our work; claim first"])
    new["_invites"] = invite_keys
    if old.get("_page_pending"):
        new["_page_pending"] = old["_page_pending"]   # news a 15-minute window held back (page_step)
    print(f"watched {sum(not k.startswith('_') for k in new)} item(s), {len(invited)} invite(s), {len(found)} with news, {len(errors)} error(s)"
          + (" (baseline run)" if baseline else ""))
    for e in errors:
        print("error:", e, file=sys.stderr)
    body = report(found) if found else ""
    if body:
        print(body)
    if not dry:
        STATE.write_text(json.dumps(new, indent=1, sort_keys=True) + "\n")
        (ROOT / "reply-watch-report.md").write_text(body)
        # The workflow dispatches the status page (metrics.yml in oss-contributions) when this names any news.
        (ROOT / "reply-watch-page.txt").write_text(" ".join(page_news(old, new, found, baseline)))
    # Every item failing means the watcher is blind; fail loudly instead of succeeding while doing nothing (D-0004).
    return 1 if watch and errors and len(errors) >= len(watch) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
