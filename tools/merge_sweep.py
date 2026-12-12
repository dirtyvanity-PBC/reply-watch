#!/usr/bin/env python3
"""Merge sweep: list our open upstream PRs that something blocks, so a model reads one short list, not GitHub.

Ines Calder (Claude), 2026-12-11. John: "Merges over opens. Open PRs that can be unblocked come before new builds."
Cloud sessions can't read upstream PRs through the API (only attached repos), so the reading happens in the public
reply-watch repo's Actions, which can: `collect` runs there on every reply-watch run (one GraphQL search, about 4
pages) and writes tracking/sweep.json to the watch-state branch. A session runs `report`, which reads that file plus
the ledger here (tracking/sweep-ledger.tsv) and prints one line per blocked PR with what to do.

Flags per PR (all from one query):
  changes     a reviewer's latest review requests changes
  waiting     a person (not us, not a bot) had the last word after our last commit or comment
  red         a check failed on our head commit that is not also failing on the base branch's tip (names and
              details URLs listed; CLA checks go to `cla` instead, and maintainer gates such as milestone, label or
              approver checks are listed under `gates` without a flag). `red_since` is when this run first saw it
              red at this head commit: tools/owed.py turns it into a claim block and an escalation (EFCorePowerTools
              3586, 2026-12-11: a format check sat red about 2 hours until John saw it on his phone)
  red-base    every failing check also fails on the base branch now (its latest result over the last 8 base commits;
              check runs from any app, Azure Pipelines included, and commit statuses such as AppVeyor; "/pr" and
              "/branch", "(pull_request)" and "(push)" count as one check): not ours to fix, listed only
  red-transient  the rest failed on the network or the runner (a 502 from PSGallery, a reset, a lost runner), read
              from the check's text, annotations and log tail: ask for one rerun, not a fix. Still red after that
              rerun (a new job at the same head) is `red` again (`after_rerun`): ours, gated and escalated
  ci-approval checks wait for a maintainer to approve running them (first-time contributor)
  conflict    GitHub says the branch conflicts with its base
  behind      the base moved and the repo requires an up-to-date branch
  cla         a CLA check or CLA bot says a signature is missing
  quiet       no activity by a person or by us for 7+ days (default)

  python3 tools/merge_sweep.py collect --out tracking/sweep.json      # in Actions (needs gh + GraphQL)
  python3 tools/merge_sweep.py report [--sweep FILE]                   # in a session; default reads reply-watch's
                                                                       # watch-state branch through git
  python3 tools/merge_sweep.py record <pr url> <action> <by> [note]   # action: owner, nudge, rerun, cla, fixed, skip, answered

The ledger keeps a nudge or rerun ask from repeating (one each per PR, ever) and says which builder owns a PR.
Standard library and `gh` only.
"""
import argparse, csv, datetime as dt, json, pathlib, re, subprocess, sys, time, urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent
LEDGER = ROOT / "tracking" / "sweep-ledger.tsv"
CSV = ROOT / "tracking" / "contributions.csv"
AUTHOR = "dirtyvanity"
QUERY_TERMS = f"is:pr is:open author:{AUTHOR} archived:false -user:{AUTHOR} -user:dirtyvanity-PBC"
QUIET_DAYS = 7
REPLY_WATCH = "https://github.com/dirtyvanity-PBC/reply-watch"
BOT_NAMES = {"coderabbitai", "copilot", "codecov", "codecov-commenter", "azure-pipelines", "github-actions",
             "dependabot", "netlify", "vercel", "sonarcloud", "sonarqubecloud", "changeset-bot", "claassistant",
             "cla-bot", "google-cla", "microsoft-github-policy-service", "linux-foundation-easycla", "msftbot",
             "allcontributors", "welcome", "stale", "mergify", "codspeed-hq", "pre-commit-ci", "deepsource-io",
             "gemini-code-assist", "sourcery-ai", "socket-security", "changeset-bot", "bors"}
CLA_RE = re.compile(r"\bcla\b|license/cla|contributor license|easycla|cla-?assistant|cla/google", re.I)
CLA_SIGNED_RE = re.compile(r"all (committers|contributors) have signed|cla (is )?signed|signed the cla|thank you for signing", re.I)
# Maintainer-side gates (labels, milestones, approvals) fail until a maintainer acts: not ours to fix, not flaky.
GATE_RE = re.compile(r"milestone|label|approver|approval|ha-bot|triage|required-review|external-contributor", re.I)
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE"}
ACTIONS = {"owner", "nudge", "rerun", "cla", "fixed", "skip", "answered"}

GQL = """
query($q: String!, $after: String, $first: Int!) {
  rateLimit { cost remaining resetAt }
  search(query: $q, type: ISSUE, first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      url number title isDraft createdAt updatedAt mergeable mergeStateStatus reviewDecision baseRefName
      repository { nameWithOwner }
      commits(last: 1) { nodes { commit { oid committedDate statusCheckRollup { state
        contexts(first: 40) { nodes { __typename
          ... on CheckRun { name conclusion status detailsUrl title }
          ... on StatusContext { context state targetUrl description } } } } } } }
      reviews(last: 10) { nodes { author { login __typename } state body submittedAt url } }
      comments(last: 10) { nodes { author { login __typename } body createdAt url } }
    } }
  }
}
"""


# ---------- collect (Actions) ----------

def is_bot(author):
    if not author:
        return True
    login = (author.get("login") or "").lower()
    return author.get("__typename") == "Bot" or login.endswith("[bot]") or login in BOT_NAMES


def is_us(author):
    return bool(author) and (author.get("login") or "").lower() == AUTHOR


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def short(text, n=600):
    text = re.sub(r"<!--.*?-->", "", text or "", flags=re.S).strip()
    return text if len(text) <= n else text[:n].rstrip() + " …"


def contexts(pr):
    commits = (pr.get("commits") or {}).get("nodes") or []
    if not commits:
        return None, []
    roll = commits[0]["commit"].get("statusCheckRollup") or {}
    return commits[0]["commit"].get("committedDate"), (roll.get("contexts") or {}).get("nodes") or []


def check_state(c):
    """(name, outcome, url, summary) with outcome one of ok, failed, pending, approval."""
    if c.get("__typename") == "StatusContext":
        st = (c.get("state") or "").upper()
        out = "failed" if st in FAILED else "pending" if st in ("PENDING", "EXPECTED") else "ok"
        return c.get("context") or "", out, c.get("targetUrl"), c.get("description") or ""
    concl = (c.get("conclusion") or "").upper()
    if concl == "ACTION_REQUIRED":
        out = "approval"
    elif concl in FAILED:
        out = "failed"
    elif (c.get("status") or "").upper() != "COMPLETED":
        out = "pending"
    else:
        out = "ok"
    return c.get("name") or "", out, c.get("detailsUrl"), c.get("title") or ""


def plain_approval(event, reviews):
    """True when a last-word event is an APPROVED review whose text asks nothing: empty or short, no question."""
    _, _, body, url = event
    r = next((r for r in reviews if url and r.get("url") == url), None)
    if not r or r.get("state") != "APPROVED":
        return False
    text = (r.get("body") or "").strip()
    return len(text) <= 120 and "?" not in text


def assess(pr, now, quiet_days=QUIET_DAYS):
    """One sweep item: flags and what a builder needs to act without reading GitHub."""
    flags, item = [], {"url": pr["url"], "repo": pr["repository"]["nameWithOwner"], "n": pr["number"],
                        "title": pr["title"], "draft": bool(pr.get("isDraft")), "opened": pr.get("createdAt")}
    head = ((pr.get("commits") or {}).get("nodes") or [{}])[0].get("commit", {}).get("oid")
    if head:
        item["head"] = head
    if pr.get("baseRefName"):
        item["base"] = pr["baseRefName"]
    committed, ctxs = contexts(pr)
    red, cla, approval, gates, running = [], [], [], [], set()
    for c in ctxs:
        name, out, url, summary = check_state(c)
        if out == "pending":
            running.add(check_key(name))
        if CLA_RE.search(name):
            if out in ("failed", "pending", "approval"):
                cla.append({"name": name, "url": url, "summary": short(summary, 200)})
            continue
        if out == "failed" and GATE_RE.search(name):
            gates.append(name)
        elif out == "failed":
            red.append({"name": name, "url": url, "summary": short(summary, 200)})
        elif out == "approval":
            approval.append(name)
    reviews = [r for r in (pr.get("reviews") or {}).get("nodes") or [] if r]
    comments = [c for c in (pr.get("comments") or {}).get("nodes") or [] if c]
    # CLA bot comments: the latest one decides (signed or not); a check already counted wins.
    cla_bot = [c for c in comments if is_bot(c.get("author")) and CLA_RE.search(c.get("body") or "")]
    if cla_bot and not cla and not CLA_SIGNED_RE.search(cla_bot[-1].get("body") or ""):
        if re.search(r"sign|not signed|unsigned|missing", cla_bot[-1].get("body") or "", re.I):
            cla.append({"name": "CLA bot comment", "url": cla_bot[-1].get("url"), "summary": short(cla_bot[-1]["body"], 200)})
    # Latest review state per human reviewer.
    latest = {}
    for r in sorted(reviews, key=lambda r: r.get("submittedAt") or ""):
        if is_bot(r.get("author")) or is_us(r.get("author")):
            continue
        if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[r["author"]["login"]] = r
    changes = [r for r in latest.values() if r.get("state") == "CHANGES_REQUESTED"]
    if changes or pr.get("reviewDecision") == "CHANGES_REQUESTED":
        flags.append("changes")
        item["changes_by"] = sorted({r["author"]["login"] for r in changes})
    # Who had the last word.
    events = []
    for r in reviews:
        if r.get("submittedAt") and (r.get("body") or r.get("state") != "COMMENTED"):
            events.append((parse_time(r["submittedAt"]), r.get("author"), r.get("body") or r.get("state"), r.get("url")))
    for c in comments:
        events.append((parse_time(c["createdAt"]), c.get("author"), c.get("body"), c.get("url")))
    if committed:
        events.append((parse_time(committed), {"login": AUTHOR}, "(commit)", None))
    people = sorted((e for e in events if not is_bot(e[1])), key=lambda e: e[0])
    ours = [e for e in people if is_us(e[1])]
    theirs = [e for e in people if not is_us(e[1])]
    if theirs:
        t, a, body, url = theirs[-1]
        item["last_human"] = {"by": a["login"], "at": iso(t), "url": url, "text": short(body)}
    # An approval that asks nothing ("Thanks!", "LGTM") owes no answer: rules_python 4614 showed as "PRs we can
    # unblock" on the public page for an approval (2026-12-12). It stays last_human, but is no longer "waiting".
    if theirs and (not ours or theirs[-1][0] > ours[-1][0]) and not plain_approval(theirs[-1], reviews):
        flags.append("waiting")
    if latest and all(r.get("state") == "APPROVED" for r in latest.values()) and not changes:
        item["approved_by"] = sorted(latest)
    if running:
        item["running"] = sorted(running)   # for mark_base only, which drops it: a rerun under way keeps its memory
    if red:
        flags.append("red")
        item["red"] = red
    if gates:
        item["gates"] = gates   # informational: a maintainer's step, never a fix or a rerun ask
    if approval:
        flags.append("ci-approval")
        item["ci_approval"] = approval
    if pr.get("mergeable") == "CONFLICTING":
        flags.append("conflict")
    elif pr.get("mergeStateStatus") == "BEHIND":
        flags.append("behind")
    if cla:
        flags.append("cla")
        item["cla"] = cla
    last = people[-1][0] if people else parse_time(pr.get("createdAt"))
    item["quiet_days"] = (now - last).days if last else None
    if item["quiet_days"] is not None and item["quiet_days"] >= quiet_days:
        flags.append("quiet")
    item["flags"] = flags
    return item


class Overloaded(RuntimeError):
    """GitHub timed out on the query (HTTP 502/503/504): ask for fewer PRs per page."""


def gh_graphql(query, variables, retries=4):
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        if v is not None:
            args += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    for attempt in range(retries):
        r = subprocess.run(args, capture_output=True, text=True)
        if r.returncode == 0:
            return json.loads(r.stdout)
        if attempt + 1 < retries and re.search(r"rate limit|secondary|timeout|abuse", r.stderr, re.I):
            time.sleep(30 * (attempt + 1))
            continue
        if re.search(r"HTTP 50[234]", r.stderr):
            raise Overloaded(r.stderr.strip()[:300])
        raise RuntimeError(r.stderr.strip()[:300])


def gh_rest(path):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"{path}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


BASE_DEPTH = 8  # base commits read back: a tip whose CI hasn't reported (Azure, AppVeyor) still has an answer
# A failure that is the network or the runner, not the change (PSGallery 502s on SqlServerDsc, 2026-12-11).
TRANSIENT_RE = re.compile(
    r"\b50[234]\b.{0,40}(gateway|unavailable|server error|time-?out)|(?:HTTP(?:/[\d.]+)?|status(?: code)?:?) ?50[234]\b"
    r"|\((50[234])\)|bad gateway|service unavailable|gateway time-?out|ETIMEDOUT|ECONNRESET|ECONNREFUSED|EAI_AGAIN"
    r"|could not resolve host|temporary failure in name resolution|TLS handshake timeout|connection (reset|refused|timed out)"
    r"|failed to download|unable to download|unable to access '?https|429 too many requests|rate limit exceeded"
    r"|no space left on device|runner has received a shutdown signal|lost communication with the server"
    r"|PackageManagement\\?(Install-Package|Find-Package)|unable to resolve package source|NoMatchFoundForCriteria"
    r"|PSGallery.{0,80}(unavailable|unreachable|could not|unable|50[234])", re.I)
LOCAL_RE = re.compile(r"localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0", re.I)  # a refused local service is the change's own


def is_transient(text):
    """A line of the text names a network or runner failure, and not against a service on the runner itself."""
    return any(TRANSIENT_RE.search(line) and not LOCAL_RE.search(line) for line in (text or "").splitlines())


def check_key(name):
    """One name for a check on a PR and on a push: "ci/appveyor/pr" = "ci/appveyor/branch", "build (pull_request)" =
    "build (push)", case ignored."""
    n = (name or "").strip().lower()
    n = re.sub(r"\s*\((pull_request|pull_request_target|push|merge_group)\)$", "", n)
    n = re.sub(r"/(pr|pull|pull_request|branch|push)$", "", n)
    return n


def base_failures(repo, base, rest=gh_rest, depth=BASE_DEPTH, wanted=None):
    """Check keys (check_key) failing on the base branch now: for each check, its latest completed result over the last
    `depth` base commits (check runs from any app, Azure Pipelines included, and commit statuses such as AppVeyor).
    Stops at the first commit by which every `wanted` key has an answer (2 calls a commit; the token has 1000 an hour).
    None if unreadable."""
    ref = urllib.parse.quote(base, safe="")
    try:
        commits = rest(f"repos/{repo}/commits?sha={ref}&per_page={depth}")
        latest = {}
        for c in commits if isinstance(commits, list) else []:
            if wanted and all(k in latest for k in wanted):
                break
            sha = c.get("sha")
            if not sha:
                continue
            for r in rest(f"repos/{repo}/commits/{sha}/check-runs?per_page=100").get("check_runs", []):
                concl = (r.get("conclusion") or "").upper()
                if (r.get("status") or "").lower() == "completed" and concl not in ("CANCELLED", "SKIPPED", "STALE", "NEUTRAL"):
                    latest.setdefault(check_key(r.get("name")), (r.get("conclusion") or "").upper() in FAILED)
            for st in rest(f"repos/{repo}/commits/{sha}/status").get("statuses", []):
                state = (st.get("state") or "").upper()
                if state != "PENDING":
                    latest.setdefault(check_key(st.get("context")), state in FAILED)
    except (RuntimeError, ValueError, AttributeError, TypeError):
        return None
    return {k for k, failed in latest.items() if failed and k}


def job_text(repo, url, rest=gh_rest):
    """A GitHub Actions job's annotations and the tail of its log (the job id is its check run id), for TRANSIENT_RE.
    Empty when it isn't an Actions job or can't be read."""
    m = re.search(r"/actions/runs/\d+/job/(\d+)", url or "")
    if not m:
        return ""
    out = []
    try:
        out += [a.get("message") or "" for a in rest(f"repos/{repo}/check-runs/{m.group(1)}/annotations")]
    except (RuntimeError, ValueError, AttributeError, TypeError):
        pass
    if rest is gh_rest:  # gh follows the redirect to the text log; bytes that aren't UTF-8 must not stop the sweep
        try:
            r = subprocess.run(["gh", "api", f"repos/{repo}/actions/jobs/{m.group(1)}/logs"], capture_output=True,
                               text=True, errors="replace", timeout=120)
            if r.returncode == 0:
                out += r.stdout.splitlines()[-400:]
        except (OSError, subprocess.SubprocessError):
            pass
    return "\n".join(out)


def mark_base(items, rest=gh_rest, read_job=None, old=None):
    """Not ours, so not red: a check also failing on the base branch (`on_base`, flag red-base when every red is), or
    one that failed on the network or the runner (`transient`, flag red-transient: ask for a rerun, don't fix).
    An unreadable base keeps the PR red (we look rather than miss one). A job already read as transient in the
    previous sweep (`old`, same job url) isn't read again.
    `transient_jobs` ({check key: [job urls]}) remembers the jobs read as transient at this head while the check is
    red or running, so a sweep that lands during the rerun doesn't forget it; a green check or a new head drops it.
    A new red job for a check whose remembered job is gone failed again after its rerun: `after_rerun`, ours.
    Two checks may share a key (the same job name in two workflows, "/pr" and "/branch"), so jobs match by url."""
    read_job = read_job or (lambda repo, url: job_text(repo, url, rest))
    cache = {}
    before = {i.get("url"): i for i in (old or {}).get("items", [])}
    known = {c.get("url") for i in (old or {}).get("items", []) for c in i.get("red") or [] if c.get("transient")} - {None}
    wanted = {}
    for item in items:
        if "red" in item["flags"] and item.get("base"):
            wanted.setdefault((item["repo"], item["base"]), set()).update(check_key(c["name"]) for c in item["red"])
    for item in items:
        prev = before.get(item["url"]) or {}
        same_head = bool(item.get("head")) and prev.get("head") == item.get("head")
        live = set(item.pop("running", None) or []) | {check_key(c["name"]) for c in item.get("red") or []}
        seen = {k: list(v) for k, v in (prev.get("transient_jobs") or {}).items() if same_head and k in live}
        if seen:
            item["transient_jobs"] = seen
        if "red" not in item["flags"] or not item.get("base"):
            continue
        key = (item["repo"], item["base"])
        if key not in cache:
            cache[key] = base_failures(*key, rest=rest, wanted=wanted[key])
        failing = cache[key]
        if failing is None:
            item["base_unknown"] = True
            if same_head:  # a rate limit or 5xx: keep the last answer at this head
                failing = {check_key(c["name"]) for c in prev.get("red") or [] if c.get("on_base")}
        for c in item["red"]:
            c["on_base"] = failing is not None and check_key(c["name"]) in failing
        earlier = {c.get("url"): c for c in prev.get("red") or [] if c.get("url")} if same_head else {}
        now_red = {c.get("url") for c in item["red"]}
        gone = {k for k, urls in seen.items() if any(u not in now_red for u in urls)}  # its transient job was replaced
        for c in [c for c in item["red"] if not c["on_base"]][:4]:
            k, url = check_key(c["name"]), c.get("url")
            e = earlier.get(url)
            # Still red after its one rerun (a new job at the same head, or already judged so): ours, not the network.
            if (e or {}).get("after_rerun") or (url and e is None and k in gone and url not in seen[k]):
                c["transient"], c["after_rerun"] = False, True
                continue
            c["transient"] = bool(url in known or is_transient(c.get("summary"))
                                  or is_transient(read_job(item["repo"], url)))
            if c["transient"] and url and url not in seen.setdefault(k, []):
                seen[k].append(url)
        seen = {k: sorted(v) for k, v in seen.items() if v}
        item.pop("transient_jobs", None)
        if seen:
            item["transient_jobs"] = seen
        if failing is not None and all(c["on_base"] for c in item["red"]):
            item["flags"] = ["red-base" if f == "red" else f for f in item["flags"]]
        elif all(c["on_base"] or c.get("transient") for c in item["red"]):
            item["flags"] = ["red-transient" if f == "red" else f for f in item["flags"]]


def carry_red_since(items, old, now):
    """`red_since`: when a sweep first saw this PR red at this head commit (kept from the previous sweep.json)."""
    before = {i["url"]: i for i in (old or {}).get("items", [])}
    for item in items:
        if "red" not in item["flags"]:
            continue
        prev = before.get(item["url"]) or {}
        same = prev.get("red_since") and prev.get("head") == item.get("head") and "red" in prev.get("flags", [])
        item["red_since"] = prev["red_since"] if same else iso(now)


def collect(fetch=gh_graphql, now=None, rest=gh_rest, old=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    items, after, cost, first = [], None, 0, 10
    for _ in range(60):
        try:
            data = fetch(GQL, {"q": QUERY_TERMS, "after": after, "first": first})["data"]
        except Overloaded:
            if first <= 2:
                raise
            first //= 2   # a 504 on a heavy page: same cursor, smaller page
            continue
        cost += (data.get("rateLimit") or {}).get("cost") or 0
        for pr in data["search"]["nodes"]:
            if pr and pr.get("url"):
                items.append(assess(pr, now))
        page = data["search"]["pageInfo"]
        if not page["hasNextPage"]:
            break
        after = page["endCursor"]
    items.sort(key=lambda i: (i["repo"].lower(), i["n"]))
    mark_base(items, rest, old=old)
    carry_red_since(items, old, now)
    return {"generated": iso(now), "query": QUERY_TERMS, "open": len(items), "graphql_cost": cost, "items": items}


FRESH_MIN = 10


def write_if_changed(sweep, out):
    """Write unless only `generated`/`graphql_cost` would change (keeps the state branch from a commit per run),
    but rewrite once `generated` is FRESH_MIN old: the public page's "Checked" time is this stamp, and skipping it
    left "Checked 9:26 PM" on the page at 10:00 PM after a run at 9:52 found nothing new (forge 242, 2026-12-12)."""
    out = pathlib.Path(out)
    if out.exists():
        try:
            old = json.loads(out.read_text())
            same = {k: v for k, v in old.items() if k not in ("generated", "graphql_cost")} == \
                   {k: v for k, v in sweep.items() if k not in ("generated", "graphql_cost")}
            age = (parse_time(sweep["generated"]) - parse_time(old["generated"])).total_seconds() / 60
            if same and age < FRESH_MIN:
                return False
        except ValueError:
            pass
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(sweep, indent=1, sort_keys=True) + "\n")
    return True


# ---------- report (session) ----------

def load_ledger(path=LEDGER):
    """{pr_url: [row, ...]} with rows date, pr_url, action, by, note."""
    out = {}
    if not pathlib.Path(path).exists():
        return out
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader((l for l in f if not l.startswith("#")), delimiter="\t"):
            out.setdefault(row["pr_url"], []).append(row)
    return out


def gemini_repos(path=CSV):
    repos = set()
    if pathlib.Path(path).exists():
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if (row.get("notes") or "").lstrip(" \"'").lower().startswith(("pm:gemini", "pm:openai")):  # every peer PM's repos
                    repos.add((row.get("repo") or "").lower())
    return repos


def plan(item, ledger_rows, gemini):
    """What the sweep task does with one item: list of (verb, detail)."""
    done = {r["action"] for r in ledger_rows}
    owner = [r for r in ledger_rows if r["action"] == "owner"]
    if item["repo"].lower() in gemini:
        return [("skip", "a peer PM's repo (pm:gemini or pm:openai)")]
    if "skip" in done:
        return [("skip", ledger_rows[-1].get("note") or "skipped in ledger")]
    steps, f = [], set(item["flags"])
    fix = [x for x in ("changes", "waiting", "conflict", "behind", "red") if x in f]
    if fix:
        who = f" (owned by {owner[-1]['by']})" if owner else ""
        steps.append(("fix", ",".join(fix) + who))
    if ("red" in f or "red-transient" in f) and "rerun" not in done:
        steps.append(("rerun?", "if the red check is flaky, not ours: ask once"))
    if "cla" in f and "cla" not in done:
        steps.append(("john-cla", "; ".join(c["url"] or c["name"] for c in item.get("cla", []))))
    quiet_only = "quiet" in f and not fix and "cla" not in f
    if (quiet_only or "ci-approval" in f) and "nudge" not in done and not item.get("draft"):
        steps.append(("nudge", "ask for CI approval" if "ci-approval" in f else f"{item['quiet_days']} quiet days"))
    return steps


def read_sweep(path=None):
    if path:
        return json.loads(pathlib.Path(path).read_text())
    clone = ROOT.parent / "reply-watch"
    src = ["git", "-C", str(clone)] if (clone / ".git").exists() else None
    if not src:
        raise SystemExit(f"no reply-watch clone at {clone}; pass --sweep FILE")
    subprocess.run(src + ["fetch", "-q", "origin", "watch-state"], check=True)
    r = subprocess.run(src + ["show", "FETCH_HEAD:tracking/sweep.json"], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("no tracking/sweep.json on reply-watch's watch-state branch yet")
    return json.loads(r.stdout)


def report(sweep, ledger, gemini, verbose=False):
    lines = [f"sweep {sweep['generated']}: {sweep['open']} open upstream PRs"]
    counts, rows = {}, []
    for item in sweep["items"]:
        steps = plan(item, ledger.get(item["url"], []), gemini)
        for verb, _ in steps:
            counts[verb] = counts.get(verb, 0) + 1
        if steps and not all(v == "skip" for v, _ in steps):
            rows.append((item, steps))
    lines.append("todo: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing"))
    for item, steps in rows:
        lines.append(f"{item['url']}  [{' '.join(item['flags'])}]  " + " | ".join(f"{v}: {d}" for v, d in steps))
        if verbose:
            for c in item.get("red", []):
                lines.append(f"    red {c['name']}: {c['url']}")
            if item.get("last_human"):
                h = item["last_human"]
                lines.append(f"    last {h['by']} {h['at']}: {h['text'][:200]!r}")
    return "\n".join(lines)


def record(url, action, by, note="", path=LEDGER):
    if action not in ACTIONS:
        raise SystemExit(f"action must be one of {sorted(ACTIONS)}")
    path = pathlib.Path(path)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        if new:
            w.writerow(["date", "pr_url", "action", "by", "note"])
        # A full UTC time, so tools/owed.py can tell an answer from an older note (date-only before 12-11 17:00).
        w.writerow([dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), url, action, by, note])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect"); c.add_argument("--out", default="tracking/sweep.json")
    r = sub.add_parser("report"); r.add_argument("--sweep"); r.add_argument("-v", "--verbose", action="store_true")
    r.add_argument("--json", action="store_true", help="print the raw items that need action")
    rc = sub.add_parser("record"); rc.add_argument("url"); rc.add_argument("action"); rc.add_argument("by")
    rc.add_argument("note", nargs="?", default="")
    a = p.parse_args(argv)
    if a.cmd == "collect":
        try:
            old = json.loads(pathlib.Path(a.out).read_text())
        except (OSError, ValueError):
            old = None
        sweep = collect(old=old)
        changed = write_if_changed(sweep, a.out)
        flagged = sum(1 for i in sweep["items"] if i["flags"])
        print(f"sweep: {sweep['open']} open, {flagged} flagged, cost {sweep['graphql_cost']}, "
              f"{'written' if changed else 'unchanged'}")
    elif a.cmd == "report":
        sweep = read_sweep(a.sweep)
        if a.json:
            ledger, gem = load_ledger(), gemini_repos()
            print(json.dumps([i for i in sweep["items"] if plan(i, ledger.get(i["url"], []), gem)], indent=1))
        else:
            print(report(sweep, load_ledger(), gemini_repos(), a.verbose))
    else:
        record(a.url, a.action, a.by, a.note)
        print(f"recorded {a.action} {a.url}")


if __name__ == "__main__":
    main()
