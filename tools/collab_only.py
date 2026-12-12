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
- `check()` also refuses a repo whose CONTRIBUTING, AGENTS.md, AI_POLICY or copilot-instructions bar AI-written
  contributions or AI attribution (`ai_bar()`, forge #208): opentofu, rubocop.
- Before claiming: `python3 tools/collab_only.py check <owner/repo>` (exit 1: don't claim, log the issue in
  tools/screened.py with reason collab-only, or ai-ban for an AI bar).
- tools/rank.py and tools/harvest.py drop listed repos and repos with no outside merges in 90 days; tools/log_check.py
  fails a `building` row in a listed repo; tools/push_guard.py refuses a push for one; tools/upstream_publish.py
  refuses open_pr for one, and adds the repo to the list itself when GitHub answers 404 to the create call after
  every read passed.

  python3 tools/collab_only.py check <owner/repo>        # exit 1 with the reason (needs gh for the search)
  python3 tools/collab_only.py add <owner/repo> <why>    # list a repo
Standard library only.
"""
import datetime, http.client, json, pathlib, posixpath, re, subprocess, sys, urllib.error, urllib.request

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


# CONTRIBUTING rules that bar picking issues off the tracker, or ask that contributors be users of the project
# (vitessio/vitess #21488, 2026-12-09: "issue sniping ... may be closed without review"). Our flow is exactly that.
SNIPE = re.compile(r"issue.?snip|an open issue is not an invitation|(problem|bug|issue) affects you|"
                   r"authors? who (do not|don't) use|must (already )?be (a |an )?(active |real )?users? of|"
                   r"only (accept|review|merge) (contributions|pull requests|prs) from (people|users|contributors) who use",
                   re.I)
CONTRIB_PATHS = ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md", "CONTRIBUTING.rst",
                 "Contributing.md")  # raw paths are case-sensitive (rustfmt, 2026-12-11)


class Unreachable(Exception):
    """A file couldn't be read for a reason other than 404 (an outage, a timeout, a rate limit)."""


def raw_get(url, timeout=20, strict=False):
    """The file's text, or None when it doesn't exist. Any other failure is None too, unless strict: then Unreachable,
    so a caller can tell "no such file" from "couldn't look" and fail closed (forge #208 review)."""
    req = urllib.request.Request(url, headers={"User-Agent": "oss-issue-ranker/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(400_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if strict and e.code != 404:
            raise Unreachable(f"{url}: HTTP {e.code}") from e
        return None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:  # ValueError: malformed name
        if strict and not isinstance(e, (ValueError, http.client.InvalidURL)):
            raise Unreachable(f"{url}: {e}") from e
        return None


VOUCH_PATHS = (".github/VOUCHED.td", "VOUCHED.td")
OUR_LOGIN = "dirtyvanity"


def contributing_bar(repo, get=raw_get):
    """The CONTRIBUTING line that bars issue sniping or non-users, or None. A vouch list (granian .github/VOUCHED.td,
    12-12: 5 of 5 outside PRs in 30 days closed unmerged) that doesn't name us bars us too: unvouched PRs are closed."""
    for p in VOUCH_PATHS:
        text = get(f"https://raw.githubusercontent.com/{repo}/HEAD/{p}")
        if text and "<" not in text:  # a page, not a plain list of logins
            names = {ln.strip().lstrip("+-").lower() for ln in text.splitlines()}
            if OUR_LOGIN not in names:
                return f"{repo} {p}: only vouched contributors' pull requests are accepted, and {OUR_LOGIN} isn't vouched"
            break
    for p in CONTRIB_PATHS:
        text = get(f"https://raw.githubusercontent.com/{repo}/HEAD/{p}")
        if not text:
            continue
        m = SNIPE.search(text)
        if m:
            line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.end()) % (len(text) + 1)].strip()
            return f"{repo} {p} bars picking issues off the tracker or non-users: \"{line[:200]}\""
        return None
    return None


# A repo's own files that bar AI- or LLM-written contributions (forge #208, 2026-12-11; opentofu's AGENTS.md: "OpenTofu
# does not accept LLM-generated contributions"), or bar AI attribution in commits and PR text, which our disclosure
# line breaks (rubocop's CONTRIBUTING.md: "Keep AI attribution out of commit messages and pull request descriptions").
# Matched in Python on raw files, no model call (John, 2026-12-09: "will that burn tokens"). A repo that only asks
# for disclosure passes.
_AI = r"(?:ai|llms?|gen(?:erative)?[- ]?ai|chatgpt|copilot)"
_MADE = r"(?:generated|written|assisted|authored|created|produced|implemented)"
_WORK = r"(?:code|contributions?|pull requests?|prs?|patch(?:es)?|changes|submissions|commits)"  # not issues or reports
_NO = r"(?:do(?:es)? not|don'?t|won'?t|will not|cannot|can'?t|never|no longer)"
_CLOSED = (r"(?:(?:will be|are|is|get|gets) (?:closed|rejected|declined|banned|prohibited|forbidden|"
           r"not (?:be )?(?:accepted|allowed|welcome|merged|reviewed|permitted))"
           r"|will not be (?:accepted|allowed|merged|reviewed|considered))")
AI_BAN = re.compile(
    rf"{_NO} (?:accept|allow|merge|review|take|want)\b[^.]{{0,40}}?\b{_AI}[- ]{_MADE} {_WORK}\b"
    rf"|{_NO} (?:accept|allow|merge|review|take|want) {_WORK} {_MADE} (?:by|with|using) (?:an? )?{_AI}\b"
    rf"|{_NO} (?:accept|allow|merge|review|take|want) (?:any |all )?{_WORK}\b[^.]{{0,30}}?\b(?:are|is|were) {_AI}[- ]{_MADE}\b"
    rf"|\b(?:use|usage) of {_AI}(?: tools)? to (?:write|generate|create|author) (?:any )?{_WORK} is (?:prohibited|forbidden|"
    r"banned|not (?:allowed|permitted|accepted))"
    rf"|\brejects? (?:all |any )?{_AI}[- ]{_MADE} {_WORK}\b"
    rf"|\b{_AI}[- ]{_MADE} {_WORK}\b[^.]{{0,40}}?\b{_CLOSED}"
    rf"|\b{_WORK} (?:that (?:is|are|were) )?{_MADE} (?:by|with|using) (?:an? )?{_AI}\b[^.]{{0,40}}?\b{_CLOSED}"
    rf"|\b{_WORK} (?:that|which) (?:is|are|were) {_AI}[- ]{_MADE}\b[^.]{{0,40}}?\b{_CLOSED}"
    rf"|{_NO} (?:accept|allow|merge|review|take|want) (?:any |all )?{_WORK} (?:that|which) (?:is|are|were) {_MADE} "
    rf"(?:by|with|using) (?:an? )?{_AI}\b"
    rf"|(?:do not|don'?t|must not|may not) (?:submit|open|send) {_AI}[- ]{_MADE} {_WORK}\b"
    r"|\bstrict no[- ](?:ai|llm)\b"
    rf"|{_NO} (?:accept|allow|merge|review|take|want) (?:any )?{_AI} {_WORK}\b"  # manyfold AGENTS.md, 12-12
    rf"|{_NO} (?:accept|allow|merge|review|take|want) (?:any )?{_WORK} (?:with|whose) (?:descriptions?|text|comments?) "
    rf"(?:is |are )?(?:written|generated|authored) by (?:an? )?(?:{_AI}|agents?)\b"  # harper AGENT_POLICY.md, 12-12
    rf"|\bno {_AI}s? (?:tools )?(?:for|in) {_WORK}\b"
    rf"|\bno {_AI}[- ]{_MADE} {_WORK}\b"
    rf"|\b{_AI}[- ]?{_WORK} (?:are|is) (?:not (?:accepted|allowed|welcome|permitted)|banned|prohibited|forbidden)"
    rf"|(?:do not|don'?t|must not|may not) (?:use|submit) {_AI}(?: tools| assistants| models)?[^.]{{0,30}}?"
    rf"(?:to (?:write|generate|create|author) (?:any |your )?{_WORK}|for {_WORK}(?! review))\b"
    rf"|(?:do not|don'?t|must not|may not) (?:submit|open|send) {_WORK} {_MADE} (?:by|with|using) (?:an? )?{_AI}\b"
    r"|(?:keep|leave) ai attribution out|(?:never|do not|don'?t|must not) (?:add|include) ai attribution"
    r"|\bno ai attribution"
    # AI-written PR text or comments barred (2026-12-11 misses: jj, zellij, typst, fd, yazi, rustfmt, Rust's policy).
    # Our PR descriptions and replies are written by Claude, so these bar our flow. "Answers to questions" (home-assistant)
    # stays allowed: it is not the PR itself.
    rf"|(?:do not|don'?t|must not|should not|may not|never|avoid|refrain from) (?:use|using) (?:an? )?{_AI}(?: and agents|"
    rf" tools?| assistants?| models?| bots?)? to (?:(?:write|generate|create|author|draft) (?:the |your |any |a |an )?"
    r"(?:[\w/-]+ ){0,2}?(?<!code )(?:descriptions?|comments?|pull requests?|prs?)\b|communicate\b)"
    rf"|\b{_AI}(?: tools?)? should not be used to (?:write|generate|create|author) (?:the |your |any )?"
    rf"(?:[\w/-]+ ){{0,2}}?(?<!code )(?:comments?|descriptions?|{_WORK})\b(?![^.]{{0,40}}\bwithout (?:\w+ )?review)"
    r"|\b(?<!code )(?:descriptions?|comments?|text|prose)\b[^.]{0,40}?\b(?:must|should) be (?:authored|written|made) by "
    r"(?:a )?humans?\b"
    rf"|(?:do not|don'?t|never|must not|may not) (?:post|submit|send) {_AI}[- ]{_MADE} (?:comments?|descriptions?|replies)\b"
    rf"|\b(?:descriptions?|comments?) (?:may|must|should) not be {_AI}[- ]{_MADE}\b"
    rf"|\b{_AI}[- ]{_MADE} (?:descriptions?|comments?)\b[^.]{{0,40}}?\b{_CLOSED}"
    rf"|\b{_AI} (?:bots?|agents?) (?:are|is) not (?:allowed|permitted|welcome) to (?:open|submit|create|file) "
    r"(?:a |any )?(?:prs?|pull requests?)\b"
    r"|\bagents? (?:must not|may not|should not|(?:is|are) not allowed to) (?:autonomously )?(?:file|open|submit|"
    r"create|post) (?:a |any |new )?(?:issues,? (?:or |and )?)?(?:prs?|pull requests?)\b"
    r"(?! (?:until|before|unless|without|against))"
    rf"|\bbanned\W+{_AI}[- ]{_MADE} (?:comments?|docs|descriptions?|{_WORK})\b", re.I)
# A ban with a condition we meet (a human reviews and tests it, we disclose, we can explain it) is not a ban on us.
# Looked for only near the match, inside its own sentence (forge #208 review: "fully", "isn't", "closed without review"
# must not hide a ban). "Fully/purely AI-generated" stays a ban: ours are.
QUALIFIED = re.compile(r"\b(?:unless|if you (?:have|did|do) not|if you (?:haven|didn|don|can)'?t|if you cannot|without (?:a )?(?:disclos|human|test|understand|explain|verif)\w*|unreviewed|"
                       r"undisclosed|unvalidated|unverified|untested|low[- ]quality|not (?:been )?(?:reviewed|tested|"
                       r"verified)|that (?:are|is) not|can'?t explain|cannot explain|(?:does|do) not understand|"
                       r"categorically|not (?:\w+ )?reject|don'?t understand|or (?:\w+ )?reviewed)",
                       re.I)
AI_PATHS = CONTRIB_PATHS + ("AGENTS.md", "AI_POLICY.md", ".github/AI_POLICY.md", "docs/AI_POLICY.md",
                            "AGENT_POLICY.md", ".github/AGENT_POLICY.md",  # harper (12-12)
                            ".github/copilot-instructions.md", "CLAUDE.md", "CODE_OF_CONDUCT.md",
                            ".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md",
                            "PULL_REQUEST_TEMPLATE.md", ".github/PULL_REQUEST_TEMPLATE.MD",  # MudBlazor (12-12)
                            ".github/pull_request_template.MD", "docs/pull_request_template.md",
                            ".github/PULL_REQUEST_TEMPLATE/pull_request_template.md")
# "A human answers the maintainers" rules (ESLint's AI policy, 2026-12-11): AI may write the PR, but review replies must
# come from a person. Our replies are written by Claude, so these bar a repo unless John answers its reviews himself and
# it is listed in tracking/human-replies.txt (home-assistant: his own PRs). Kept apart from AI_BAN, which passes them.
HUMAN_REPLY = re.compile(
    r"\b(?:expect|require|ask)s?\b[^.]{0,20}?\ba human to (?:respond|reply|answer)\b"
    r"|\b(?:feedback|comments?|questions?|reviews?)\b[^.]{0,60}?\b(?:is |are )?(?:expected to|must|should|needs? to) be "
    r"(?:answered|responded to|addressed|handled) by (?:a )?(?:humans?|person|people)\b"
    rf"|\b(?:do not|don'?t|never|must not|should not) (?:feed|paste|copy|pass|forward|put) (?:\w+ ){{0,3}}?"
    rf"(?:comments?|feedback|questions?|reviews?)\b[^.]{{0,20}}?\binto (?:an? )?{_AI}\b"
    rf"|\b(?:do not|don'?t|never|must not|should not) use (?:an? )?{_AI}(?: tools?)? to (?:generate|write|draft) "
    r"(?:the |your )?(?:answers?|responses?|replies) to (?:\w+ ){0,3}?(?:questions?|comments?|feedback|reviews?)\b"
    r"|\b(?:responses?|replies|answers?) to (?:\w+ ){0,3}?(?:feedback|comments?|reviews?|questions?)\b[^.]{0,20}?"
    r"\b(?:must|should) (?:come from|be written by|be from) (?:a )?humans?\b", re.I)
REPLIES_FILE = ROOT / "tracking" / "human-replies.txt"
# "A human reads every line / you remain the author" rules (oxidized CONTRIBUTING.md, 2026-12-11): AI help is fine, but a
# person must read, understand and be able to explain every line, or must be (and agree to be) the author. QUALIFIED
# reads "a human reviews" as met, so these are looked for apart from AI_BAN. Our diffs are read by Claude and Fable,
# not John, so they bar a repo (verdict HUMAN-REQUIRED) unless John does that step there and it is listed in
# tracking/human-replies.txt, the same list as the human-answers rule.
_EVERY_LINE = r"(?:every|each|all(?: of the)?) (?:single |changed |modified )?(?:lines?|changes?)(?: of (?:the )?code)?"
HUMAN_AUTHOR = re.compile(
    r"\ba (?:human|person) (?:must|needs? to|has to|should|is required to)\b[^.]{0,40}?\b(?:read|review|understand)"
    rf"\w*\b[^.]{{0,60}}?\b{_EVERY_LINE}"
    rf"|\byou (?:must|need to|have to|should) (?:personally )?(?:(?:read|review),? (?:and )?)?understand\b[^.]{{0,40}}?\b{_EVERY_LINE}"
    # "You are responsible for the change: review and understand every line" and the PR template box "I have reviewed and
    # understand every line of this change" (JFryy/qq CONTRIBUTING.md, 12-12): the imperative and the checkbox forms.
    rf"|(?:^|[:\-] |\bi have |\bi've )(?:read|review)(?:ed)?,? and understand\b[^.]{{0,20}}?\b{_EVERY_LINE}"
    r"|\byou (?:remain|are|stay) (?:the |its )?(?:sole |human )?author\b(?![^.;]{0,60}?\bor (?:have|hold)\b)"
    r"|\b(?:the )?(?:human |submitting )?(?:contributor|submitter) (?:remains|is) the (?:sole )?author\b"
    # "A person must read and approve each comment, review reply, and push before it is sent" (vllm-project/aibrix
    # AGENTS.md, 12-11): every upstream write we make goes out without John reading it first.
    r"|\ba (?:human|person|maintainer|operator) (?:must|needs? to|has to|should|is required to) (?:\w+ (?:and )?){0,3}?"
    r"(?:approve|sign off on|okay|ok)\b[^.]{0,30}?\b(?:each|every|all|any)\b[^.]{0,20}?\b(?:comments?|repl(?:y|ies)|push(?:es)?|"
    r"posts?|messages?|reviews?)\b"
    r"|\b(?:each|every|all|any) (?:\w+ )?(?:comments?|repl(?:y|ies)|push(?:es)?|posts?|messages?)\b[^.]{0,60}?\bmust be "
    r"(?:\w+ (?:and )?){0,2}?approved by (?:a |the )?(?:humans?|person|people|operator|maintainer)\b"
    r"|\bdo not (?:act on|comment on|reply to|push to) (?:a |any )?(?:pull requests?|prs?|issues?)(?: or (?:issues?|pull requests?|prs?))? unattended\b"
    # "The human submitter must understand and defend the change end-to-end, review every changed line" (vllm AGENTS.md,
    # peft .ai/AGENTS.md, 12-12): the human named by role rather than "a human".
    rf"|\b(?:the |a )?(?:human|submitting human|human (?:submitter|contributor|author)|submitter)\b[^.]{{0,20}}?\b(?:must|has to|needs? to|"
    rf"is responsible for)\b[^.]{{0,80}}?\b(?:review|read|understand)\w*\b[^.]{{0,40}}?\b{_EVERY_LINE}"
    # "Ask the user for confirmation before each of these actions: git commit, git push, gh pr create, gh pr comment"
    # (llama.cpp AGENTS.md, 12-12): John would have to approve every write.
    r"|\bask (?:the |your )?(?:user|human|operator|person) (?:for )?(?:confirmation|approval|permission) before (?:each|every|any)\b"
    r"[^.]{0,120}?\b(?:push|commit|pr create|pr comment|issue comment|comment)"
    # "Include a before and after video that you recorded yourself, by hand ... Recordings in which an AI tool, agent or
    # script operates the app are not accepted" (MudBlazor CONTRIBUTING, AGENTS.md and PR template, 12-12: 11704 was
    # built and then stuck on John). A person must record, test or verify by hand; we can't.
    r"|\b(?:videos?|recordings?|screen ?casts?|gifs?|screenshots?|captures?|media)\b[^.]{0,80}?\b(?:recorded|captured|made|taken|filmed)"
    r"\b[^.]{0,30}?\b(?:by (?:a )?(?:human|person)|by hand|yourself)\b"
    r"|\b(?:recordings?|videos?|screenshots?|screen ?casts?|gifs?|media|tests?|testing|verification)\b[^.]{0,80}?\b(?:ai|llms?|agents?|"
    r"scripts?|bots?|automated|automation)\b[^.]{0,60}?\b(?:(?:are|is|will be) (?:not|never) (?:accepted|allowed|valid)|"
    r"(?:are|is|will be) rejected|won'?t be accepted|do(?:es)? not count)\b"
    r"|\ba (?:human|person) (?:must|needs? to|has to|is required to) (?:\w+ (?:and )?){0,2}?(?:test|verify|try|record|run)\b"
    r"[^.]{0,60}?\b(?:by hand|manually|themsel(?:f|ves)|personally|on a live)\b",
    re.I)
# "Only a human may sign off" rules (Nextcloud's AI policy, 2026-12-11): agents must not add Signed-off-by, because only
# a person can certify the DCO. Our commits are made by the agent, so these bar a repo unless John signs off there himself
# and it is listed in tracking/human-signoff.txt.
HUMAN_SIGNOFF = re.compile(
    r"\b(?:do not|don'?t|must not|may not|should not|never|cannot|can'?t|are not allowed to|is not allowed to) "
    r"(?:add|include|write|insert|append|use)\b[^.]{0,30}?\bsigned-off-by\b"
    r"|\bonly (?:a )?(?:humans?|people|persons?|the (?:human )?(?:contributor|author|submitter)) (?:can|may|must) "
    r"(?:legally )?(?:certify|sign off|add (?:the |a )?sign-?off)"
    r"|\bleave the sign-?off to the (?:human |human )?(?:contributor|author|submitter)\b"
    r"|\bsign-?offs? (?:must|has to|have to|should) (?:be )?(?:made|added|done|written) by (?:a )?(?:humans?|person|people)\b",
    re.I)
SIGNOFF_FILE = ROOT / "tracking" / "human-signoff.txt"
# A policy kept elsewhere and linked ("This repository follows the [Yazi AI Policy](...)", rust-lang's "[LLM usage
# policy]: https://forge.rust-lang.org/policies/llm-usage.html"): followed one hop, raw GitHub files only.
POLICY_LINK = re.compile(r"\[([^\]\n]{0,200})\]\(<?([^)\s>]{1,500})>?\)|^[ \t]{0,3}\[([^\]\n]{1,200})\]:[ \t]*<?([^\s>]{1,500})",
                         re.M)  # bounded: a 400 KB file of newlines took 117 s with unbounded classes (Fable, 12-11)
POLICY_WORDS = re.compile(r"(?:\b(?:ai|llm)s?[-_ ]?(?:usage[-_ ]?)?polic|ai_policy|llm[-_]usage)", re.I)
MAX_LINKS = 3
# A file that is only a pointer to another one (".ai/AGENTS.md", "@AGENTS.md"): read the file it names.
POINTER = re.compile(r"@?((?:[\w-]+/|\.[\w-]+/)*[\w.-]+\.md)")
# An org's policy in its <org>/.github repo binds every repo in the org (nextcloud/.github AI_POLICY.md, 12-11: the
# gate passed nextcloud/serverinfo, whose own files don't restate it). Read after the repo's own files.
ORG_PATHS = ("AI_POLICY.md", ".github/AI_POLICY.md", "CONTRIBUTING.md", ".github/CONTRIBUTING.md",
             "CODE_OF_CONDUCT.md", ".github/CODE_OF_CONDUCT.md")


def _sentences(text):
    """Sentences of a markdown file: blocks split at blank lines and at bullets, headings and quotes; wrapped lines
    joined; emphasis and code marks dropped ("We do **not** accept"); then split at . ; ! ?"""
    blocks, cur = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or re.match(r"([-*+>]|#+|\d+[.)])\s", line):
            blocks.append(" ".join(cur))
            cur = [re.sub(r"^([-*+>#]+|\d+[.)])\s*", "", line)] if line else []
        else:
            cur.append(line)
    blocks.append(" ".join(cur))
    for b in blocks:
        b = re.sub(r"<!--|-->", " ", b)
        for s in re.split(r"(?<=[.;!?])\s+", " ".join(re.sub(r"[*_`]", "", b).split())):
            if s:
                yield s


# "You may not use AI assistance for contributing to Chatterino, unless ... You have made substantial (non-AI generated)
# Pull Requests before" (Chatterino CONTRIBUTING, 12-12): a ban with conditions we can't meet. QUALIFIED reads "unless"
# as a softening, so this one is checked on its own.
AI_BAN_CONDITIONAL = re.compile(
    # "I ensured that this PR is not entirely written by any generative AI model" (jsonpickle PR template, 12-12) and
    # "Do NOT execute any git commands that modify the repository" (ice_cube CLAUDE.md, 12-12): our PRs are written,
    # committed and pushed by the agent.
    r"\bnot (?:be )?(?:entirely|fully|wholly|completely) (?:written|generated|authored|created) by (?:any |an? )?(?:generative )?(?:ai|llms?)\b"
    r"|\bdo not (?:execute|run) any git commands? that (?:modify|alter|change)\b"
    # "Contributions made entirely by AI are not welcome and will be rejected." (slskd CONTRIBUTING, 12-12)
    r"|\b(?:(?:made|written|generated|authored|created|produced) )?(?:entirely|fully|wholly|completely|purely) (?:(?:made|written|generated|authored|created|produced) )?by (?:an? )?(?:ai|llms?)\b[^.]{0,40}?\b(?:not (?:be )?(?:welcome|accepted|allowed|merged)|rejected|closed)\b"
    r"|\b(?:ai|llm)[- ](?:only|generated) (?:contributions?|prs?|pull requests?)\b[^.]{0,30}?\b(?:not (?:be )?(?:welcome|accepted|allowed)|rejected|closed)\b"
    # "Never create a PR." (JFryy/qq AGENTS.md, 12-12): an agent file that forbids agents from opening pull requests.
    r"|^(?:never|do not|don't) (?:create|open|submit|file|make) (?:a |any )?(?:prs?|pull requests?)\W*$"
    r"|"
    r"\byou (?:may|must|can|are) ?not (?:allowed to )?use (?:any )?(?:ai|llms?|generative ai|ai tools?|ai assistance)\b[^.]{0,60}?\b(?:unless|except|for contribut)", re.I)


def ai_ban_line(text):
    """The sentence in text that bars AI-written contributions or AI attribution, or None."""
    for s in _sentences(text):
        if AI_BAN_CONDITIONAL.search(s):
            return s
        for m in AI_BAN.finditer(s):
            if not QUALIFIED.search(s[max(0, m.start() - 60):m.end() + 60]):
                return s
    return None


def human_reply_line(text):
    """The sentence in text that asks for review replies written by a human, not an AI, or None."""
    for s in _sentences(text):
        if HUMAN_REPLY.search(s):
            return s
    return None


def human_author_line(text):
    """The sentence in text that asks a human to read and understand every line, or to be the author, or None."""
    for s in _sentences(text):
        if HUMAN_AUTHOR.search(s):
            return s
    return None


def human_signoff_line(text):
    """The sentence in text that says only a human, not an agent, may add a DCO sign-off, or None."""
    for s in _sentences(text):
        if HUMAN_SIGNOFF.search(s):
            return s
    return None


def _john_does_it(repo, path):
    """True if repo is in path's list of repos where John does a step himself ('owner/*' covers an owner)."""
    listed_ = repos(path)
    repo = (repo or "").lower()
    return repo in listed_ or repo.split("/")[0] + "/*" in listed_


def policy_links(repo, path, text):
    """Raw URLs of AI or LLM policies that text (repo's file at path) links to, in order, without repeats."""
    out = []
    for m in POLICY_LINK.finditer(text or ""):
        label, url = (m.group(1), m.group(2)) if m.group(2) else (m.group(3), m.group(4))
        if not (POLICY_WORDS.search(label or "") or POLICY_WORDS.search(url)):
            continue
        url = url.split("#")[0].split("?")[0]
        raw = None
        f = re.match(r"https?://forge\.rust-lang\.org/(.+?)\.html$", url)
        g = re.match(r"https?://github\.com/([\w.-]+/[\w.-]+)/blob/([^/]+)/(.+)$", url)
        if f:
            raw = f"https://raw.githubusercontent.com/rust-lang/rust-forge/HEAD/src/{f.group(1)}.md"
        elif g:
            raw = f"https://raw.githubusercontent.com/{g.group(1)}/{g.group(2)}/{g.group(3)}"
        elif url.startswith("https://raw.githubusercontent.com/"):
            raw = url
        elif url and not re.match(r"[a-z]+:", url):
            rel = posixpath.normpath(url.lstrip("/") if url.startswith("/") else posixpath.join(posixpath.dirname(path), url))
            if not rel.startswith(".."):
                raw = f"https://raw.githubusercontent.com/{repo}/HEAD/{rel}"
        if raw and re.search(r"(?:^|/)\.\.?(?:/|$)", raw.split("://", 1)[1]):
            raw = None  # no "..": a link can't climb out of the repo or into another API path
        if raw and raw.endswith((".md", ".txt", ".rst")) and raw not in out:
            out.append(raw)
    return out


def ai_bar(repo, get=None, replies=REPLIES_FILE, signoff=SIGNOFF_FILE):
    """The line in repo's own files, its org's <org>/.github policy files, or an AI policy they link to, that bars AI-written contributions, AI-written PR
    text or AI attribution, or that asks for a step only John can do (a human answers review comments, a human reads
    every line or is the author, a human adds the DCO sign-off) unless the repo is listed as one where he does it (`replies`, `signoff`), or None. With the default
    reader, a file that couldn't be read (not a 404) raises Unreachable, so a caller fails closed or retries."""
    get = get or (lambda url: raw_get(url, strict=True))
    checks = [(ai_ban_line, "bars AI-written contributions or AI disclosure")]
    if not _john_does_it(repo, replies):
        checks.append((human_reply_line, "asks that a human, not an AI, answer review comments (fits only if John "
                                         "answers them; then list it in tracking/human-replies.txt)"))
        checks.append((human_author_line, "HUMAN-REQUIRED: asks that a human read and understand every line, be the "
                                          "author, approve every comment or push, or record, test or verify by hand (fits only if John does that; then list it in tracking/human-replies.txt)"))
    if not _john_does_it(repo, signoff):
        checks.append((human_signoff_line, "says only a human may add the DCO Signed-off-by (fits only if John signs "
                                           "off himself; then list it in tracking/human-signoff.txt)"))

    def bar(text, where):
        for find, what in checks:
            line = find(text)
            if line:
                return f"{repo} {where} {what}: \"{line[:200]}\""
        return None

    links = []
    org = (repo or "").split("/")[0]
    sources = [(repo, p, p) for p in AI_PATHS]
    if org and repo.lower() != f"{org}/.github".lower():
        sources += [(f"{org}/.github", p, f"org policy {org}/.github/{p}") for p in ORG_PATHS]
    for where_repo, p, where in sources:
        text = get(f"https://raw.githubusercontent.com/{where_repo}/HEAD/{p}")
        found = bar(text, where)
        if found:
            return found
        pointer = POINTER.fullmatch((text or "").strip())  # peft AGENTS.md is just ".ai/AGENTS.md" (12-12)
        if pointer:
            rel = posixpath.normpath(posixpath.join(posixpath.dirname(p), pointer.group(1)))
            url = f"https://raw.githubusercontent.com/{where_repo}/HEAD/{rel}"
            if not rel.startswith("..") and url not in links and rel not in AI_PATHS:
                links.insert(0, url)
        links += [u for u in policy_links(where_repo, p, text) if u not in links]
    for url in links[:MAX_LINKS]:
        found = bar(get(url), f"links an AI policy ({url}) that")
        if found:
            return found
    return None


def check(repo, path=FILE, search=gh_search, today=None, contrib=contributing_bar, ai=ai_bar):
    """The reason outsiders can't land a PR in repo, or None. A failed search fails closed."""
    if listed(repo, path):
        return f"{repo} is in tracking/collab-only.txt: GitHub refuses pull requests from outside contributors"
    bar = contrib(repo) if contrib else None
    if bar:
        return bar
    try:
        bar = ai(repo) if ai else None
    except Unreachable as e:
        return f"couldn't read {repo}'s contributing and AI policy files ({e}); try again before claiming"
    if bar:
        return bar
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
