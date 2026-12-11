#!/usr/bin/env python3
"""Bulk issue harvest for discovery (Tamsin, 2026-12-09; John: "there's so many - how could we run out").

Search allows 30 queries a minute; the REST issues endpoint allows 1,000 an hour on an Action's token and 304
answers to an ETag cost nothing. So a GitHub Action in the public reply-watch repo (free minutes) pulls issue lists
for the most-downloaded packages' repos, and screeners read the cached list instead of searching.

  harvest.py repos  [--out harvest/repos.tsv] [--per-registry 1500]
      Top packages by downloads on each registry (ecosyste.ms), deduped to GitHub repos.
  harvest.py fetch  [--repos harvest/repos.tsv] [--state harvest/state.json] [--out harvest/issues.json] [--budget 900]
      In the Action: open issues (sorted by update) and recent PRs for the stalest repos, with ETags.
      Keeps unassigned issues from the last year; marks issues a PR references, counts outside merges.
  harvest.py read   <issue url>... [--out reads]
      In the Action (issue-read.yml): one issue whole (body, label setters, every comment, PRs that reference it).
  harvest.py pick   [--issues FILE|-] [--top 60]
      Here: drop screened, contributed, skipped and backoff repos, score the rest, print issue URLs best first.

Standard library only. ecosyste.ms gets a generic User-Agent with no contact details.
"""
import argparse
import http.client
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collab_only  # noqa: E402

UA = "oss-issue-ranker/0.1"
REGISTRIES = ["npmjs.org", "pypi.org", "crates.io", "nuget.org", "proxy.golang.org", "rubygems.org",
              "packagist.org", "repo1.maven.org", "hex.pm", "pub.dev", "cocoapods.org", "swiftpackageindex.com",
              "cran.r-project.org", "hackage.haskell.org", "metacpan.org"]
BLOCKING = re.compile(r"unconfirmed|wontfix|won't fix|duplicate|invalid|question|needs.?(info|repro|design|discussion)|"
                      r"blocked|on.?hold|stale|discussion|proposal|rfc|epic|tracking", re.I)
STRONG = re.compile(r"help.?wanted|up.?for.?grabs|accepting.?prs|contributions?.?welcome|"
                    r"E-help|(?<!un)confirmed|accepted|status:.?ready|pr.?welcome", re.I)
# Kept for human newcomers: agents never take these (John via coordinator, 2026-12-09).
NEWCOMER = re.compile(r"good.?first|first.?timers?|beginner|newcomer|starter.?issue|E-easy", re.I)
NOT_USER = re.compile(r"internal|untriaged|needs.?triage|known.?build.?error|blocking-clean-ci|test.?failure|"
                      r"infrastructure|\bci\b|flaky|upstream|\brelease\b|backlog.?tracker|\bmeta\b|\bchore\b", re.I)
CLAIM = re.compile(r"(i'?d like to|can i|could i|may i|let me|i'?ll|i will|i want to|i can)\s+(work on|take|pick|"
                   r"fix|tackle|handle|try)|working on (this|it|a fix)|assign (it |this )?to me|assign me|"
                   r"i have a (fix|patch|branch)|pr (is )?(coming|incoming)|opened a pr|"
                   r"i'?m (taking|picking up|on) (this|it)", re.I)
MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
REF = re.compile(r"(?:#|/issues/)(\d+)\b")


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r), dict(r.headers)


# ---------- repos ----------

def github_repo(url):
    m = re.match(r"https?://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None


def build_repos(per_registry, fetch=get_json):
    best = {}
    for reg in REGISTRIES:
        page = 1
        while (page - 1) * 100 < per_registry:
            url = (f"https://packages.ecosyste.ms/api/v1/registries/{reg}/packages"
                   f"?sort=downloads&order=desc&per_page=100&page={page}")
            try:
                data, _ = fetch(url)
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                print(f"skip {reg} page {page}: {e}", file=sys.stderr)
                break
            if not data:
                break
            for p in data:
                repo = github_repo(p.get("repository_url"))
                if not repo:
                    continue
                d = p.get("downloads") or 0
                key = repo.lower()
                if key not in best or d > best[key][2]:
                    best[key] = (repo, reg, d)
            page += 1
            time.sleep(1)
    return sorted(best.values(), key=lambda t: -t[2])


# ---------- fetch ----------

def keep_issue(it, now, refs):
    if "pull_request" in it or it.get("assignee") or it.get("assignees") or it.get("locked"):
        return None
    created = it.get("created_at", "")
    if created < (now - dt.timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ"):
        return None
    labels = [l["name"] if isinstance(l, dict) else str(l) for l in it.get("labels", [])]
    return {
        "n": it["number"], "title": it.get("title", "")[:160], "labels": labels,
        "assoc": it.get("author_association", ""), "comments": it.get("comments", 0),
        "author": (it.get("user") or {}).get("login", ""),
        "created": created[:10], "updated": it.get("updated_at", "")[:10],
        "reactions": (it.get("reactions") or {}).get("total_count", 0),
        "has_pr": it["number"] in refs,
    }


def dead(k):
    """Never worth screening: blocked label, crowded thread or docs-only."""
    labels = " ".join(k["labels"])
    return bool(BLOCKING.search(labels) or NOT_USER.search(labels) or NEWCOMER.search(labels) or k.get("claimed") or k.get("linked_pr") or
                k.get("self_labeled") or
                k["comments"] > 12 or
                re.search(r"^\[?(operational|ci|flaky|test failure)|\bflaky\b|\bci\b", k["title"], re.I) or
                re.search(r"\b(docs?|typo|readme|documentation)\b", f"{k['title']} {labels}", re.I) or
                re.search(r"\b(update|bump)\s+\S+\s+from\s+\S+\s+to\b", k["title"], re.I))  # dependency bumps


def pickable(k):
    labels = " ".join(k["labels"])
    return bool(STRONG.search(labels) or (re.search(r"\bbug\b", labels, re.I) and k["assoc"] not in MAINTAINER))


def timeline_facts(events):
    """(linked_pr, claimed) from an issue timeline: an open or merged PR that references or is connected to the
    issue, and an outsider's comment saying they're on it."""
    linked = claimed = False
    for e in events or []:
        kind = e.get("event")
        if kind in ("connected", "cross-referenced"):
            src = (e.get("source") or {}).get("issue") or {}
            if kind == "connected" or ("pull_request" in src and
                                       (src.get("state") == "open" or (src.get("pull_request") or {}).get("merged_at"))):
                linked = True
        elif kind == "commented" and e.get("author_association") not in MAINTAINER and CLAIM.search(e.get("body") or ""):
            claimed = True
    return linked, claimed


def self_labeled(events, k):
    """True when every wanted/bug label on the issue was put there by its own non-maintainer author (an issue
    template or the reporter), so no maintainer has said anything yet (terrazzo #853, kia_uvo #2132)."""
    if k.get("assoc") in MAINTAINER or not k.get("author"):
        return False
    wanted = [l for l in k["labels"] if STRONG.search(l) or re.search(r"\bbug\b", l, re.I)]
    if not wanted:
        return False
    by = {}
    for e in events or []:
        if e.get("event") == "labeled":
            by[(e.get("label") or {}).get("name")] = (e.get("actor") or {}).get("login", "")
    return all(by.get(l, k["author"]) == k["author"] for l in wanted)


def pr_facts(prs, now):
    refs, outside = set(), 0
    cutoff = (now - dt.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for p in prs:
        login = (p.get("user") or {}).get("login", "")
        if (p.get("created_at") or "") >= cutoff and p.get("author_association") not in MAINTAINER \
                and not login.endswith("[bot]") and (p.get("user") or {}).get("type") != "Bot":
            refs.add(-1)  # marker: an outsider opened a PR in the window (collab_only.py's test)
        text = f"{p.get('title') or ''} {p.get('body') or ''} {(p.get('head') or {}).get('ref', '')}"
        refs.update(int(x) for x in REF.findall(text))
        refs.update(int(x) for x in re.findall(r"(?:issue|fix|gh)[-_/]?(\d+)", text, re.I))
        if p.get("merged_at") and p["merged_at"] >= cutoff and p.get("author_association") not in MAINTAINER:
            outside += 1
    return refs, outside


def merge_days(prs, now):
    """Median days from open to merge for outsiders' PRs merged in the last 90 days, or None (John, 2026-12-09:
    favor repos that merge outside PRs fast; count alone hid repos that take months)."""
    cutoff = (now - dt.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    days = sorted(speed_days(p["created_at"], p["merged_at"]) for p in prs
                  if p.get("merged_at") and p["merged_at"] >= cutoff and p.get("created_at")
                  and p.get("author_association") not in MAINTAINER
                  and not (p.get("user") or {}).get("login", "").endswith("[bot]"))
    if not days:
        return None
    mid = len(days) // 2
    return round(days[mid] if len(days) % 2 else (days[mid - 1] + days[mid]) / 2, 1)


def speed_days(opened, merged):
    t = lambda x: dt.datetime.strptime(x[:19], "%Y-%m-%dT%H:%M:%S")
    return max(0.0, (t(merged) - t(opened)).total_seconds() / 86400)


def speed_points(days):
    """+10 for a median merge within a week, +5 within a month, -5 past two months, 0 if unknown."""
    if days is None:
        return 0
    return 10 if days <= 7 else 5 if days <= 30 else 0 if days <= 60 else -5


def gh_get(path, etag, token):
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if etag:
        h["If-None-Match"] = etag
    req = urllib.request.Request("https://api.github.com" + path, headers={"User-Agent": UA, **h})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return 200, json.load(r), r.headers.get("ETag"), int(r.headers.get("X-RateLimit-Remaining", "999"))
    except urllib.error.HTTPError as e:
        rem = int(e.headers.get("X-RateLimit-Remaining", "999")) if e.headers else 999
        return e.code, None, etag, rem


RESTRICTED = ("Pull request creation is restricted", "Only collaborators can create PRs")


def html_get(url, timeout=30):
    """A github.com web page, or None. The API doesn't show the "limit pull requests to collaborators" setting, but the
    /pulls page says it (Kozea/WeasyPrint, 2026-12-09: an outside offer got "PRs are closed")."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):  # OSError covers TimeoutError
        return None


def pr_gate(repo, st, entry, now, page=html_get):
    """Mark entry["pr_restricted"] from the repo's /pulls page, read at most weekly and only for repos with a pickable
    issue (costs no API quota)."""
    if not any(pickable(k) and not k["has_pr"] for k in entry["issues"]):
        return
    if (st.get("pr_gate_on", "") >= (now - dt.timedelta(days=7)).strftime("%Y-%m-%d") and "pr_restricted" in st
            and "contrib_bar" in st):
        entry["pr_restricted"], entry["contrib_bar"] = st["pr_restricted"], st["contrib_bar"]
        return
    body = page(f"https://github.com/{repo}/pulls")
    if body is None:
        return
    st["pr_restricted"] = entry["pr_restricted"] = any(m in body for m in RESTRICTED)
    # CONTRIBUTING that bars issue sniping or non-users (vitessio/vitess #21488): our flow is exactly that
    # and files that bar AI-written contributions or AI attribution (forge #208: opentofu, rubocop)
    memo = {}  # ai_bar reads the CONTRIBUTING paths again: one fetch each
    read = lambda url: memo[url] if url in memo else memo.setdefault(url, page(url))
    st["contrib_bar"] = entry["contrib_bar"] = bool(collab_only.contributing_bar(repo, get=read)
                                                    or collab_only.ai_bar(repo, get=read))
    st["pr_gate_on"] = now.strftime("%Y-%m-%d")


def fetch(repos, state, issues, budget, token, get=gh_get, now=None, page=None):
    now = now or utcnow()
    page = page or html_get
    order = sorted(repos, key=lambda r: state.get(r[0], {}).get("fetched", ""))
    calls = 0
    for repo, reg, downloads in order:
        if calls + 2 > budget:
            break
        st = state.setdefault(repo, {})
        c1, prs, e1, rem1 = get(f"/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100",
                                st.get("etag_p"), token)
        c2, its, e2, rem2 = get(f"/repos/{repo}/issues?state=open&sort=updated&direction=desc&per_page=100",
                                st.get("etag_i"), token)
        calls += 2
        st["fetched"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if c1 in (404, 410, 451) or c2 in (404, 410, 451):
            issues.pop(repo, None)
            st["gone"] = True
            continue
        entry = issues.get(repo, {"repo": repo, "registry": reg, "downloads": downloads, "issues": [],
                                  "outside_merged_90d": None})
        entry.update(registry=reg, downloads=downloads)
        if c1 == 200:
            st["etag_p"] = e1
            refs_p, entry["outside_merged_90d"] = pr_facts(prs, now)
            entry["outside_merge_days"] = merge_days(prs, now)
            entry["outside_opened_90d"] = -1 in refs_p
            refs_p.discard(-1)
            st["refs"] = sorted(refs_p)
        refs = set(st.get("refs", []))
        if c2 == 200 and len(its) >= 100 and calls + 3 <= budget:
            # busy repo: the newest 100 hide older wanted issues, so also read its wanted labels (max 2)
            if "strong" not in st or st.get("labels_on", "") < (now - dt.timedelta(days=7)).strftime("%Y-%m-%d"):
                c4, labs, _, _ = get(f"/repos/{repo}/labels?per_page=100", None, token)
                calls += 1
                if c4 == 200:
                    st["strong"] = [l["name"] for l in labs if STRONG.search(l["name"])][:2]
                    st["labels_on"] = now.strftime("%Y-%m-%d")
            for lab in st.get("strong", []):
                if calls >= budget:
                    break
                c5, more, _, _ = get(f"/repos/{repo}/issues?state=open&labels={urllib.parse.quote(lab)}&per_page=100",
                                     None, token)
                calls += 1
                if c5 == 200:
                    have = {i["number"] for i in its}
                    its = its + [i for i in more if i["number"] not in have]
        if c2 == 200:
            st["etag_i"] = e2
            entry["issues"] = [k for k in (keep_issue(i, now, refs) for i in its) if k and not dead(k)]
        elif c1 == 200:  # PRs changed but issues didn't: refresh has_pr marks
            for k in entry["issues"]:
                k["has_pr"] = k["n"] in refs
        old = {k["n"]: k for k in issues.get(repo, {}).get("issues", [])}
        for k in entry["issues"]:  # read each pickable issue's timeline once per update: linked PRs and claims
            prev = old.get(k["n"], {})
            if prev.get("tl") == k["updated"] and "self_labeled" in prev:
                for f in ("claimed", "linked_pr", "tl", "self_labeled"):
                    k[f] = prev.get(f, False)
                continue
            if k["has_pr"] or not pickable(k) or calls >= budget:
                continue
            c3, tl, _, rem3 = get(f"/repos/{repo}/issues/{k['n']}/timeline?per_page=100", None, token)
            calls += 1
            if c3 == 200:
                k["linked_pr"], k["claimed"] = timeline_facts(tl)
                k["self_labeled"] = self_labeled(tl, k)
                k["tl"] = k["updated"]
            rem2 = min(rem2, rem3)
        entry["issues"] = [k for k in entry["issues"] if not dead(k)]
        pr_gate(repo, st, entry, now, page)
        entry["fetched"] = st["fetched"][:10]
        issues[repo] = entry
        if min(rem1, rem2) < 60:
            print(f"rate limit low ({min(rem1, rem2)}), stopping", file=sys.stderr)
            break
    return calls


def dump_lines(issues):
    """JSON object with one repo per line, so the hourly commit's git delta stays small."""
    body = ",\n".join(f"{json.dumps(k)}:{json.dumps(issues[k], separators=(',', ':'), sort_keys=True)}"
                       for k in sorted(issues))
    return "{\n" + body + "\n}\n"


def read_repos(path, *extras):
    rows, seen = [], set()
    for p in [path, *extras]:
        if not p or not Path(p).exists():
            continue
        for line in Path(p).read_text().splitlines():
            line = line.split("#")[0].strip()
            if not line:
                continue
            parts = (line.split("\t") + ["extra", "0"])[:3]
            if parts[0].lower() not in seen:
                seen.add(parts[0].lower())
                rows.append((parts[0], parts[1], int(parts[2] or 0)))
    return rows


# ---------- scout ----------
# GitHub-wide discovery beyond the registry list (John 12-09: "entire world out there"). Each run sends a few
# rotating repository searches under the Action token (500+ stars, open help-wanted issues), and appends them to scouted.tsv,
# which fetch reads like extra.txt, so every scouted repo goes through the same timeline, claim and /pulls gates.
SCOUT_LANGS = ["Go", "Rust", "TypeScript", "JavaScript", "Java", "C#", "C++", "C", "Kotlin", "PHP", "Ruby",
               "Python", "Swift", "Dart", "Elixir", "Scala", "Haskell", "Zig", "Lua", "Shell",
               "Objective-C", "R", "Julia", "OCaml", "Clojure", "Erlang", "F#", "PowerShell", "Vue", "Svelte",
               "HCL", "Perl", "Groovy", "Nim", "Crystal", "Fortran", "Vim Script", "Emacs Lisp", "Nix", "Gleam"]
SCOUT_KINDS = ["help-wanted-issues"]  # not good-first: those are for human newcomers
SCOUT_STARS = ["500..1999", "2000..9999", ">=10000"]
# Each query runs twice: newest-pushed first, then most-starred first, so each pass reaches a different top 100
# (2026-12-11: the updated-only rotation had cycled 3 times and stopped finding new repos).
SCOUT_SORTS = ["updated", "stars"]
# Topics John cares about (12-08 interests; 12-09 aviation, navigation and maps), any language, 200+ stars.
SCOUT_TOPICS = ["home-assistant", "homeassistant", "dotnet", "csharp", "sql-server", "powershell", "windows",
                "garmin", "motorcycle", "aviation", "navigation", "maps", "gis", "openstreetmap", "accessibility",
                "a11y", "screen-reader", "self-hosted", "database", "cli", "terminal", "developer-tools"]


def scout_queries(today):
    """(query, sort) pairs, rotated through by scout()."""
    since = (today - dt.timedelta(days=30)).isoformat()
    langs = [f"stars:{st} {kind}:>1 pushed:>{since} archived:false fork:false language:\"{lang}\""
             for kind in SCOUT_KINDS for st in SCOUT_STARS for lang in SCOUT_LANGS]
    topics = [f"stars:>=200 help-wanted-issues:>0 pushed:>{since} archived:false fork:false topic:{t}"
              for t in SCOUT_TOPICS]
    return [(q, sort) for sort in SCOUT_SORTS for q in langs + topics]


def scout(state, known, token, n=24, get=gh_get, today=None, pause=8.0):
    """Run the next n repository searches in the rotation (repos with 500+ stars, a push in 30 days and open
    help-wanted issues); return the new (repo, stars). Repository search filters stars itself,
    so no per-repo calls are spent."""
    today = today or dt.date.today()
    qs = scout_queries(today)
    sc = state.setdefault("_scout", {"i": 0, "seen": {}})
    seen, found = sc["seen"], []
    for _ in range(min(n, len(qs))):
        q, sort = qs[sc["i"] % len(qs)]
        code, res, _, _ = get(f"/search/repositories?per_page=100&sort={sort}&q=" + urllib.parse.quote(q), None, token)
        if code in (403, 429):
            break  # rate limited: resume at this query next run
        sc["i"] += 1
        for r in (res or {}).get("items", []):
            repo = r.get("full_name", "")
            if not repo or repo.lower() in known or repo.lower() in seen:
                continue
            seen[repo.lower()] = today.isoformat()
            found.append((repo, r.get("stargazers_count", 0)))
        if pause:
            time.sleep(pause)
    return found


# ---------- pick ----------

def skip_names(skips_text, backoff_text):
    """Lowercased owner/name (or owner, for an owner/* row) from tracking/repo-skips.tsv and backoff.txt."""
    names = set()
    for line in skips_text.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) >= 4 and (cols[3] == "never" or cols[3] > dt.date.today().isoformat()):
            names.add(cols[0].lower().removesuffix("/*"))
    for line in backoff_text.splitlines():
        line = line.split("#")[0].split("\t")[0].strip().lower()
        if line:
            names.add(line)
    return names


def skipped(repo, names, collab=None, ai_banned=None):
    """A skip-listed repo, one that refuses outside PRs (tracking/collab-only.txt; lightningcss #1401), or one whose
    published policy bars AI contributions (tracking/ai-policy.tsv, tools/ai_policy.py; 2026-12-09)."""
    owner, name = repo.lower().split("/", 1)
    collab = collab_only.repos() if collab is None else collab
    if ai_banned is None:
        try:  # here, not at the top: reply-watch's copy fetches only and doesn't ship ai_policy.py
            import ai_policy
            ai_banned = ai_policy.banned()
        except ImportError:
            ai_banned = set()
    return (repo.lower() in names or name in names or owner in names or repo.lower() in collab
            or repo.lower() in ai_banned)


def score_issue(entry, it, today):
    if it["has_pr"]:
        return None
    if dead(it) or len(it["title"].split(":")[-1].strip()) < 12:
        return None  # dead, or a title too short to be a real report
    labels = " ".join(it["labels"])
    s = 0.0
    if STRONG.search(labels):
        s += 30
    elif re.search(r"\bbug\b", labels, re.I) and it["assoc"] not in MAINTAINER:
        s += 10  # a user's bug a maintainer labeled: ask-first material
    else:
        return None
    if not it.get("tl"):
        return None  # timeline not read yet: a linked PR or claim could hide there (docling #864, #867)
    if entry.get("contrib_bar"):
        return None  # CONTRIBUTING bars issue sniping or non-users (vitessio/vitess #21488)
    if entry.get("pr_restricted"):
        return None  # "Only collaborators can create PRs" on its /pulls page (Kozea/WeasyPrint #2979)
    if entry.get("outside_opened_90d") is False:
        return None  # no outsider opened a PR in 90 days (collab_only.py's test; pin-project-lite #91)
    om = entry.get("outside_merged_90d")
    if om == 0:
        return None  # no outside merge in 90 days: outsiders may not even be able to open a PR (collab_only.py)
    s += min(om or 0, 20)  # up to 20 for merging outside PRs
    s += speed_points(entry.get("outside_merge_days"))  # and how fast they merge them
    s += min(len(str(int(entry.get("downloads") or 0))), 12)  # up to 12 for download magnitude
    age = (today - dt.date.fromisoformat(it["created"])).days
    s += 10 if age <= 30 else 6 if age <= 90 else 2 if age <= 180 else 0
    s += min(it["reactions"], 5)
    if it["comments"] > 6:
        s -= 5
    return round(s, 1)


def self_filed_backlog(entry, today):
    """A repo whose wanted-label issues are mostly its own team's recent filings (agent-written backlogs such as
    erkamyaman/rust-anything, 12-09): outsiders' fixes there aren't a maintainer's ask."""
    since = (today - dt.timedelta(days=30)).isoformat()
    recent = [k for k in entry.get("issues", []) if k["created"] >= since and STRONG.search(" ".join(k["labels"]))]
    own = [k for k in recent if k["assoc"] in MAINTAINER]
    return len(own) >= 15 and len(own) >= 0.8 * len(recent)


def pick(issues, known, names, top, today=None):
    today = today or dt.date.today()
    out = []
    for repo, entry in issues.items():
        if skipped(repo, names) or self_filed_backlog(entry, today):
            continue
        for it in entry.get("issues", []):
            url = f"https://github.com/{repo}/issues/{it['n']}"
            if url in known:
                continue
            s = score_issue(entry, it, today)
            if s is not None and s >= 30:
                out.append((s, url, it["title"]))
    out.sort(key=lambda t: -t[0])
    per_repo, picked = {}, []
    for s, url, title in out:  # at most 3 per repo so one busy repo can't fill the list
        repo = url.split("/issues/")[0]
        if per_repo.get(repo, 0) < 3:
            per_repo[repo] = per_repo.get(repo, 0) + 1
            picked.append((s, url, title))
        if len(picked) >= top:
            break
    return picked


def load_known():
    sys.path.insert(0, str(Path(__file__).parent))
    import screened  # noqa: E402
    return screened.known()


# ---------- read one issue whole ----------

ISSUE_URL = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)")


def pr_list(path, get, token, pages=5):
    """Every item of a paged PR listing (reviews, review comments), and an error note if a page failed."""
    out = []
    for page in range(1, pages + 1):
        st, batch, _, _ = get(f"{path}?per_page=100&page={page}", None, token)
        if st != 200:
            return out, f"{path.rsplit('/', 1)[-1]} HTTP {st}"
        out += batch or []
        if not batch or len(batch) < 100:
            break
    return out, None


def read_issue(url, token, get=gh_get):
    """Everything a builder needs from one upstream issue: body, labels and who added them, assignees, every comment
    with its author's role, and every PR that references it, open or closed. Cloud sessions can't read upstream
    issues through the API and the page fetcher serves stale copies (12-11: three queued issues held a claim and an
    owner fix in comments nobody could read), so the public Action reads them for us."""
    m = ISSUE_URL.match(url or "")
    if not m:
        return {"url": url, "error": "not an issue url"}
    repo, n = m.group(1), m.group(2)
    st, it, _, _ = get(f"/repos/{repo}/issues/{n}", None, token)
    if st != 200 or not it:
        return {"url": url, "error": f"HTTP {st}"}
    comments, events, page = [], [], 1
    while page <= 5:
        st, batch, _, _ = get(f"/repos/{repo}/issues/{n}/comments?per_page=100&page={page}", None, token)
        if st != 200 or not batch:
            break
        comments += batch
        page += 1
        if len(batch) < 100:
            break
    page, errors = 1, []
    while page <= 5:
        st, batch, _, _ = get(f"/repos/{repo}/issues/{n}/timeline?per_page=100&page={page}", None, token)
        if st != 200:
            errors.append(f"timeline HTTP {st}")
        if st != 200 or not batch:
            break
        events += batch
        page += 1
        if len(batch) < 100:
            break
    labeled = {}
    for e in events:
        if e.get("event") == "labeled":
            labeled[(e.get("label") or {}).get("name")] = (e.get("actor") or {}).get("login", "")
    refs = {}
    for e in events:
        src = (e.get("source") or {}).get("issue") or {}
        if e.get("event") == "cross-referenced" and "pull_request" in src:
            refs[src.get("html_url")] = {"url": src.get("html_url"), "title": src.get("title", ""),
                                         "state": src.get("state", ""), "author": (src.get("user") or {}).get("login", ""),
                                         "merged": bool((src.get("pull_request") or {}).get("merged_at"))}
        elif e.get("event") == "connected":
            refs.setdefault("connected", {"url": "", "title": "a PR or branch was linked", "state": "", "author": "",
                                          "merged": False})
    claims = [c["user"]["login"] for c in comments
              if c.get("author_association") not in MAINTAINER and CLAIM.search(c.get("body") or "")]
    # Work toward this issue that never became a PR here (mypyllant 497, 2026-12-11: an outside contributor's fork
    # commit "(#497)" from 10-23 sat in the timeline as a `referenced` event; the maintainer cherry-picked it 12-08,
    # after we had opened a duplicate). tools/dup_gate.py reads these three lists before a claim.
    commits = []
    for e in events:
        if e.get("event") == "referenced" and e.get("commit_id"):
            where = re.search(r"/repos/([\w.-]+/[\w.-]+)/commits/", e.get("commit_url") or "")
            commits.append({"sha": e["commit_id"], "repo": where.group(1) if where else "",
                            "by": (e.get("actor") or {}).get("login", ""), "date": (e.get("created_at") or "")[:10]})
    pulls, err = related_pulls(repo, n, get, token)
    for pr in pulls:
        refs.setdefault(pr["url"], pr)
    errors += [err] if err else []
    forks, err = fork_work(repo, n, it.get("created_at") or "", get, token)
    errors += [err] if err else []
    reviews, review_comments = [], []
    if "pull_request" in it:  # a PR: reviews and inline findings live outside the issue comments (mssql-django 641)
        reviews, err = pr_list(f"/repos/{repo}/pulls/{n}/reviews", get, token)
        errors += [err] if err else []
        review_comments, err = pr_list(f"/repos/{repo}/pulls/{n}/comments", get, token)
        errors += [err] if err else []
    return {
        "url": url, "repo": repo, "number": int(n), "title": it.get("title", ""), "state": it.get("state", ""),
        "author": (it.get("user") or {}).get("login", ""), "assoc": it.get("author_association", ""),
        "created": (it.get("created_at") or "")[:10], "updated": (it.get("updated_at") or "")[:10],
        "labels": [{"name": l.get("name"), "by": labeled.get(l.get("name"), "")} for l in it.get("labels", [])],
        "assignees": [a.get("login") for a in it.get("assignees") or []],
        "body": it.get("body") or "",
        "comments": [{"author": (c.get("user") or {}).get("login", ""), "assoc": c.get("author_association", ""),
                      "date": (c.get("created_at") or "")[:10], "body": c.get("body") or ""} for c in comments],
        "comment_count": it.get("comments", 0), "prs": list(refs.values()), "claims": claims,
        "commits": commits, "forks": forks, "errors": errors,
        "reviews": [{"author": (r.get("user") or {}).get("login", ""), "assoc": r.get("author_association", ""),
                     "state": r.get("state", ""), "date": (r.get("submitted_at") or "")[:10],
                     "body": r.get("body") or "", "url": r.get("html_url", "")} for r in reviews],
        "review_comments": [{"id": c.get("id"), "in_reply_to": c.get("in_reply_to_id"),
                             "author": (c.get("user") or {}).get("login", ""), "assoc": c.get("author_association", ""),
                             "path": c.get("path", ""), "line": c.get("line") or c.get("original_line"),
                             "date": (c.get("created_at") or "")[:10], "body": c.get("body") or "",
                             "url": c.get("html_url", "")} for c in review_comments],
        "read_at": utcnow().strftime("%Y-%m-%dT%H:%MZ"),
    }


def mentions(n):
    """Text that names issue n: '#497' or '.../issues/497'."""
    return re.compile(rf"(?<![\w/])#{n}\b|/issues/{n}\b")


def branch_names(n):
    """A branch named for issue n: fix-497-lock, issue_497, gh-497, bugfix/497, or a leading number as GitHub's own
    "Create a branch" names it (497-token-refresh-lock, feature/497-lock). Not a trailing bare number (renovate/foo-4,
    update-node-20, python-3-12 name versions, not issues)."""
    return re.compile(rf"(?<![a-z0-9])(?:issues?|(?:hot|bug)?fix(?:es)?|bug|gh|patch|#)[-_/]?{n}(?![0-9])"
                      rf"|(?:^|/){n}(?=[-_/]|$)", re.I)


def related_pulls(repo, n, get, token):
    """Pull requests (any state, the 100 most recently updated) whose title, body or branch names the issue: a PR
    that only says "fixes the token refresh" in its branch name never shows in the timeline."""
    st, pulls, _, _ = get(f"/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100", None, token)
    if st != 200 or not isinstance(pulls, list):
        return [], f"pulls HTTP {st}"
    rx, word = branch_names(n), mentions(n)
    out = []
    for p in pulls:
        head = (p.get("head") or {}).get("ref") or ""
        if word.search(f"{p.get('title') or ''}\n{p.get('body') or ''}") or rx.search(head):
            out.append({"url": p.get("html_url"), "title": p.get("title", ""), "state": p.get("state", ""),
                        "author": (p.get("user") or {}).get("login", ""), "merged": bool(p.get("merged_at")),
                        "updated": (p.get("updated_at") or "")[:10], "head": (p.get("head") or {}).get("label", "")})
    return out, None


def fork_work(repo, n, since, get, token, limit=30):
    """(forks, error). Forks pushed since the issue opened, with what their default branch adds to upstream's: the
    commits since then that name the issue, and the files changed (one compare call per fork, the 30 most recently
    pushed). Our own fork (dirtyvanity) is left out. Limits: only the first 300 forks by creation date are listed, and
    only each fork's default branch is compared; a fix on a feature branch shows up through its `referenced` timeline
    event instead. `files` is kept only when every commit the fork adds is new since the issue (otherwise it is the
    fork's whole old divergence) and GitHub listed them all."""
    st, meta, _, _ = get(f"/repos/{repo}", None, token)
    base = (meta or {}).get("default_branch") if st == 200 else None
    if not base:
        return [], f"repo HTTP {st}"
    forks, page = [], 1
    while page <= 3:
        st, batch, _, _ = get(f"/repos/{repo}/forks?sort=newest&per_page=100&page={page}", None, token)
        if st != 200:
            return [], f"forks HTTP {st}"
        if st != 200 or not batch:
            break
        forks += batch
        page += 1
        if len(batch) < 100:
            break
    recent = sorted((f for f in forks if (f.get("pushed_at") or "") >= since[:10]
                     and (f.get("owner") or {}).get("login", "").lower() != "dirtyvanity"),
                    key=lambda f: f.get("pushed_at") or "", reverse=True)[:limit]
    rx, out, failed = mentions(n), [], 0
    for f in recent:
        owner, branch = (f.get("owner") or {}).get("login", ""), f.get("default_branch") or base
        st, cmp, _, _ = get(f"/repos/{repo}/compare/{urllib.parse.quote(base, safe='')}..."
                            f"{owner}:{urllib.parse.quote(branch, safe='')}", None, token)
        if st in (403, 429) or st >= 500:
            failed += 1
            continue
        if st != 200 or not cmp or not cmp.get("ahead_by"):
            continue
        new = [c for c in cmp.get("commits") or [] if ((c.get("commit") or {}).get("author") or {}).get("date", "") >= since[:10]]
        if not new:
            continue
        whole = len(new) == cmp.get("ahead_by") <= 250 and len(cmp.get("files") or []) < 300
        out.append({"fork": f.get("full_name", ""), "pushed": (f.get("pushed_at") or "")[:10], "commits": len(new),
                    "mentions": [c.get("sha", "")[:12] for c in new if rx.search((c.get("commit") or {}).get("message") or "")],
                    "files": [x.get("filename") for x in cmp.get("files") or []] if whole else []})
    return out, (f"{failed} fork compares refused (rate limit or server error)" if failed else None)


def read_name(url):
    m = ISSUE_URL.match(url or "")
    return f"{m.group(1).replace('/', '__')}__{m.group(2)}.json" if m else None


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("repos")
    a.add_argument("--out", default="harvest/repos.tsv")
    a.add_argument("--per-registry", type=int, default=1500)
    b = sub.add_parser("fetch")
    b.add_argument("--repos", default="harvest/repos.tsv")
    b.add_argument("--state", default="harvest/state.json")
    b.add_argument("--out", default="harvest/issues.json")
    b.add_argument("--extra", default="harvest/extra.txt")
    b.add_argument("--scouted", default="harvest/scouted.tsv")
    b.add_argument("--budget", type=int, default=900)
    d = sub.add_parser("scout")
    d.add_argument("--repos", default="harvest/repos.tsv")
    d.add_argument("--state", default="harvest/state.json")
    d.add_argument("--out", default="harvest/scouted.tsv")
    d.add_argument("--extra", default="harvest/extra.txt")
    d.add_argument("--queries", type=int, default=24)
    r = sub.add_parser("read")
    r.add_argument("urls", nargs="+")
    r.add_argument("--out", default="reads")
    c = sub.add_parser("pick")
    c.add_argument("--issues", default="-")
    c.add_argument("--top", type=int, default=60)
    args = ap.parse_args(argv)

    if args.cmd == "repos":
        rows = build_repos(args.per_registry)
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text("".join(f"{r}\t{g}\t{d}\n" for r, g, d in rows))
        print(f"{len(rows)} repos -> {args.out}")
    elif args.cmd == "fetch":
        repos = read_repos(args.repos, args.extra, args.scouted)
        sp, op = Path(args.state), Path(args.out)
        state = json.loads(sp.read_text()) if sp.exists() else {}
        issues = json.loads(op.read_text()) if op.exists() else {}
        calls = fetch(repos, state, issues, args.budget, os.environ.get("GH_TOKEN"))
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True))
        op.write_text(dump_lines(issues))
        n = sum(len(e["issues"]) for e in issues.values())
        print(f"{calls} calls; {len(issues)} repos cached, {n} open unassigned issues")
    elif args.cmd == "read":
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        for url in " ".join(args.urls).split():
            name = read_name(url)
            if not name:
                print(f"skip {url}: not an issue url")
                continue
            got = read_issue(url, os.environ.get("GH_TOKEN"))
            (out / name).write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n")
            print(f"{url}: {len(got.get('comments', []))} of {got.get('comment_count', '?')} comments, "
                  f"{len(got.get('prs', []))} PRs, {got.get('error', 'ok')}")
    elif args.cmd == "scout":
        sp, op = Path(args.state), Path(args.out)
        state = json.loads(sp.read_text()) if sp.exists() else {}
        known = {r[0].lower() for r in read_repos(args.repos, args.extra, str(op))}
        found = scout(state, known, os.environ.get("GH_TOKEN"), args.queries)
        with op.open("a") as f:
            f.writelines(f"{r}\tscout\t{st}\n" for r, st in found)
        sp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True))
        print(f"scout: {len(found)} new repos -> {op}")
    else:
        text = sys.stdin.read() if args.issues == "-" else Path(args.issues).read_text()
        root = Path(__file__).resolve().parent.parent
        dec = (root / "tracking/repo-skips.tsv").read_text() if (root / "tracking/repo-skips.tsv").exists() else ""
        bo = (root / "tracking/backoff.txt").read_text() if (root / "tracking/backoff.txt").exists() else ""
        for s, url, title in pick(json.loads(text), load_known(), skip_names(dec, bo), args.top):
            print(f"{s}\t{url}\t{title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
