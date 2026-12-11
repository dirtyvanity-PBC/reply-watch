#!/usr/bin/env python3
"""Tests for tools/harvest.py: repo list, fetch with ETags, PR references, pick filters."""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import harvest as h  # noqa: E402

NOW = dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc)
h.html_get = lambda url, timeout=30: None  # tests never touch github.com


def issue(n, **kw):
    base = {"number": n, "title": f"bug {n}", "labels": [], "author_association": "NONE", "comments": 0,
            "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-08T00:00:00Z", "assignees": []}
    base.update(kw)
    return base


class Repos(unittest.TestCase):
    def test_dedupes_to_github_and_keeps_max_downloads(self):
        pages = {
            "npmjs.org": [{"repository_url": "https://github.com/a/b", "downloads": 5},
                          {"repository_url": "https://gitlab.com/x/y", "downloads": 9}],
            "pypi.org": [{"repository_url": "https://github.com/A/b.git", "downloads": 50}],
        }

        def fake(url):
            reg = url.split("/registries/")[1].split("/")[0]
            page = int(url.split("page=")[-1])
            return (pages.get(reg, []) if page == 1 else []), {}

        h.time.sleep = lambda s: None
        rows = h.build_repos(100, fetch=fake)
        self.assertEqual(rows, [("A/b", "pypi.org", 50)])


class Fetch(unittest.TestCase):
    def test_filters_marks_prs_and_uses_etags(self):
        calls = []

        def get(path, etag, token):
            calls.append((path.split("?")[0], etag))
            if "/pulls" in path:
                prs = [{"title": "Fix #2", "body": "", "head": {"ref": "x"}, "merged_at": "2026-12-01T00:00:00Z",
                        "author_association": "CONTRIBUTOR"},
                       {"title": "chore", "body": "", "head": {"ref": "fix-5"}, "merged_at": None,
                        "author_association": "MEMBER"}]
                return 200, prs, "P1", 900
            its = [issue(1), issue(2), issue(3, assignees=[{"login": "z"}]), issue(4, pull_request={}),
                   issue(5), issue(6, created_at="2024-01-01T00:00:00Z")]
            return 200, its, "I1", 900

        state, out = {}, {}
        n = h.fetch([("o/r", "npmjs.org", 10)], state, out, 10, None, get=get, now=NOW)
        self.assertEqual(n, 2)
        got = {i["n"]: i["has_pr"] for i in out["o/r"]["issues"]}  # unlabeled: no comment reads
        self.assertEqual(got, {1: False, 2: True, 5: True})
        self.assertEqual(out["o/r"]["outside_merged_90d"], 1)
        self.assertEqual(state["o/r"]["etag_i"], "I1")

        def get304(path, etag, token):
            calls.append((path.split("?")[0], etag))
            return 304, None, etag, 900

        h.fetch([("o/r", "npmjs.org", 10)], state, out, 10, None, get=get304, now=NOW)
        self.assertEqual(calls[-1][1], "I1")
        self.assertEqual(len(out["o/r"]["issues"]), 3)  # 304 keeps the cached list

    def test_timeline_drops_claims_and_linked_prs(self):
        def get(path, etag, token):
            if "/timeline" in path:
                n = int(path.split("/issues/")[1].split("/")[0])
                if n == 1:
                    return 200, [{"event": "commented", "body": "I'd like to work on this", "author_association": "NONE"}], None, 900
                if n == 5:  # docling #864: an outside PR linked only through the timeline
                    return 200, [{"event": "cross-referenced", "source": {"issue": {"state": "open", "pull_request": {}}}}], None, 900
                if n == 6:  # a closed, unmerged PR doesn't block
                    return 200, [{"event": "cross-referenced", "source": {"issue": {"state": "closed", "pull_request": {"merged_at": None}}}}], None, 900
                return 200, [{"event": "commented", "body": "same here, +1", "author_association": "NONE"}], None, 900
            if "/pulls" in path:
                return 200, [], "P", 900
            hw = [{"name": "help wanted"}]
            return 200, [issue(1, labels=hw, comments=1), issue(2, labels=hw, comments=2),
                         issue(3, labels=[{"name": "Known Build Error"}]), issue(4, title="[Operational Issue]: hang"),
                         issue(5, labels=hw), issue(6, labels=hw)], "I", 900

        out = {}
        h.fetch([("o/r", "x", 1)], {}, out, 50, None, get=get, now=NOW)
        self.assertEqual([i["n"] for i in out["o/r"]["issues"]], [2, 6])
        self.assertEqual(out["o/r"]["issues"][0]["tl"], "2026-12-08")
        self.assertFalse(out["o/r"]["outside_opened_90d"])

    def test_restricted_pulls_page_marks_repo(self):  # Kozea/WeasyPrint #2979, 2026-12-09
        def get(path, etag, token):
            if "/timeline" in path:
                return 200, [], None, 900
            if "/pulls" in path:
                return 200, [], "P", 900
            return 200, [issue(1, title="export drops the last row", labels=[{"name": "help wanted"}])], "I", 900
        seen = []
        def page(url):
            seen.append(url)
            if "raw.githubusercontent.com/snipe/" in url:
                return "An open issue is not an invitation to submit a fix."
            if url.endswith("raw.githubusercontent.com/aiban/r/HEAD/AGENTS.md"):  # forge #208
                return "## OpenTofu does not accept LLM-generated contributions"
            if "raw.githubusercontent.com/aiban/" in url:
                return None
            return "<span>Only collaborators can create PRs</span>" if "closed/" in url else "<span>New pull request</span>"
        out, state = {}, {}
        h.fetch([("closed/r", "x", 1), ("open/r", "x", 1), ("snipe/r", "x", 1), ("aiban/r", "x", 1)], state, out, 50,
                None, get=get, now=NOW, page=page)
        self.assertTrue(out["aiban/r"]["contrib_bar"])  # forge #208
        self.assertFalse(out["open/r"]["contrib_bar"])
        read = len([u for u in seen if "/closed/r" in u])
        self.assertTrue(out["closed/r"]["pr_restricted"])
        self.assertTrue(out["snipe/r"]["contrib_bar"])  # vitessio/vitess #21488
        self.assertIsNone(h.score_issue(dict(out["snipe/r"], outside_merged_90d=3, outside_opened_90d=True),
                                        out["snipe/r"]["issues"][0], NOW.date()))
        self.assertFalse(out["open/r"]["pr_restricted"])
        h.fetch([("closed/r", "x", 1)], state, out, 50, None, get=get, now=NOW, page=page)
        self.assertEqual(len([u for u in seen if "/closed/r" in u]), read)  # /pulls and its files: read at most weekly
        self.assertIsNone(h.score_issue(dict(out["closed/r"], outside_merged_90d=3, outside_opened_90d=True), out["closed/r"]["issues"][0], NOW.date()))
        self.assertIsNotNone(h.score_issue(dict(out["open/r"], outside_merged_90d=3, outside_opened_90d=True), out["open/r"]["issues"][0], NOW.date()))

    def test_self_labeled_issues_are_dropped(self):
        k = {"labels": ["bug"], "assoc": "NONE", "author": "rep"}
        by_rep = [{"event": "labeled", "label": {"name": "bug"}, "actor": {"login": "rep"}}]
        by_maint = [{"event": "labeled", "label": {"name": "bug"}, "actor": {"login": "maint"}}]
        self.assertTrue(h.self_labeled(by_rep, k))
        self.assertTrue(h.self_labeled([], k))  # template label: no event, applied with the issue
        self.assertFalse(h.self_labeled(by_maint, k))
        self.assertFalse(h.self_labeled(by_rep, dict(k, assoc="MEMBER")))
        self.assertTrue(h.dead({"labels": ["bug"], "title": "Crash on start", "comments": 0, "self_labeled": True}))

    def test_collab_only_and_unread_timeline_never_picked(self):
        today = dt.date(2026, 12, 9)
        it = {"n": 1, "title": "Crash on empty input file", "labels": ["help wanted"], "assoc": "NONE",
              "comments": 0, "created": "2026-12-01", "reactions": 0, "has_pr": False, "tl": "2026-12-08"}
        e = {"downloads": 10_000, "outside_merged_90d": 3, "outside_opened_90d": True, "issues": [it]}
        self.assertEqual(len(h.pick({"o/r": e}, set(), set(), 5, today)), 1)
        self.assertEqual(h.pick({"o/r": dict(e, outside_opened_90d=False)}, set(), set(), 5, today), [])
        self.assertEqual(h.pick({"o/r": dict(e, issues=[dict(it, tl=None)])}, set(), set(), 5, today), [])

    def test_busy_repo_reads_wanted_labels(self):
        paths = []

        def get(path, etag, token):
            paths.append(path)
            if "/labels?" in path:
                return 200, [{"name": "bug"}, {"name": "help wanted"}], None, 900
            if "labels=help%20wanted" in path:
                return 200, [issue(500, labels=[{"name": "help wanted"}])], None, 900
            if "/pulls" in path:
                return 200, [], "P", 900
            return 200, [issue(n) for n in range(1, 101)], "I", 900

        out = {}
        h.fetch([("o/r", "x", 1)], {}, out, 50, None, get=get, now=NOW)
        self.assertIn(500, [i["n"] for i in out["o/r"]["issues"]])
        self.assertEqual(sum("labels=help%20wanted" in p for p in paths), 1)

    def test_good_first_issues_are_never_picked(self):  # kept for human newcomers (John, 2026-12-09)
        for labels in (["good first issue", "help wanted"], ["first-timers-only"], ["E-easy", "bug"]):
            it = {"n": 1, "title": "Crash when parsing an empty file", "labels": labels, "assoc": "NONE",
                  "comments": 0, "created": "2026-12-01", "reactions": 0, "has_pr": False, "tl": "x"}
            self.assertIsNone(h.score_issue({"downloads": 1, "outside_merged_90d": 3}, it, dt.date(2026, 12, 9)))
        it["labels"] = ["help wanted"]
        self.assertIsNotNone(h.score_issue({"downloads": 1, "outside_merged_90d": 3}, it, dt.date(2026, 12, 9)))

    def test_unconfirmed_is_not_confirmed(self):
        it = {"n": 1, "title": "Crash when parsing an empty file", "labels": ["Status: Unconfirmed"], "assoc": "NONE",
              "comments": 0, "created": "2026-12-01", "reactions": 0, "has_pr": False, "tl": "x"}
        self.assertIsNone(h.score_issue({"downloads": 1, "outside_merged_90d": 3}, it, dt.date(2026, 12, 9)))

    def test_budget_and_stalest_first(self):
        seen = []

        def get(path, etag, token):
            seen.append(path.split("/")[2] + "/" + path.split("/")[3])
            return 200, [], None, 900

        state = {"a/a": {"fetched": "2026-12-09T00:00:00Z"}, "b/b": {"fetched": "2026-12-01T00:00:00Z"}}
        h.fetch([("a/a", "x", 1), ("b/b", "x", 1), ("c/c", "x", 1)], state, {}, 4, None, get=get, now=NOW)
        self.assertEqual(seen, ["c/c", "c/c", "b/b", "b/b"])


    def test_scout_adds_new_repos_and_stops_on_rate_limit(self):  # John 12-09: "entire world out there"
        calls = []

        def get(path, etag, token):
            calls.append(path)
            if len(calls) == 3:
                return 403, None, None, 0
            items = [{"full_name": r, "stargazers_count": 900} for r in ("big/one", "known/one", "big/one")]
            return 200, {"items": items}, None, 29

        state = {}
        found = h.scout(state, {"known/one"}, None, n=5, get=get, today=NOW.date(), pause=0)
        self.assertEqual(found, [("big/one", 900)])
        self.assertEqual(state["_scout"]["i"], 2)  # the limited query is retried next run
        self.assertTrue(all(c.startswith("/search/repositories") for c in calls))
        qs = h.scout_queries(NOW.date())
        self.assertIn("stars:500..1999", qs[0][0])
        self.assertEqual({sort for _, sort in qs}, {"updated", "stars"})
        self.assertTrue(any("topic:home-assistant" in q for q, _ in qs))
        self.assertTrue(any("sort=stars" in c for c in calls) or len(calls) < len(qs) // 2)


class Files(unittest.TestCase):
    def test_dump_lines_round_trips_and_extra_merges(self):
        import json, tempfile
        data = {"b/b": {"issues": []}, "a/a": {"issues": [{"n": 1}]}}
        text = h.dump_lines(data)
        self.assertEqual(json.loads(text), data)
        self.assertEqual(len(text.splitlines()), 4)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "r.tsv").write_text("o/r\tpypi.org\t5\n")
            Path(d, "x.txt").write_text("# extras\nO/R\nm/m\n")
            self.assertEqual(h.read_repos(f"{d}/r.tsv", f"{d}/x.txt"), [("o/r", "pypi.org", 5), ("m/m", "extra", 0)])


class Pick(unittest.TestCase):
    def entry(self, **kw):
        e = {"downloads": 10_000_000, "outside_merged_90d": 8,
             "issues": [{"n": 1, "title": "Crash on empty input", "labels": ["help wanted"], "assoc": "MEMBER",
                         "comments": 1, "created": "2026-12-01", "reactions": 2, "has_pr": False,
                         "tl": "2026-12-08"}]}
        e.update(kw)
        return e

    def test_scores_and_filters(self):
        today = dt.date(2026, 12, 9)
        issues = {"o/good": self.entry(), "o/done": self.entry(), "nodejs/node": self.entry()}
        issues["o/done"]["issues"] = [dict(issues["o/done"]["issues"][0], has_pr=True)]
        names = h.skip_names("repo\tdate\treason\trecheck\tby\tnote\nnodejs/node\t2026-12-08\tai-ban\tnever\tclaude\tx\n"
                             "old/r\t2026-12-01\tswarmed\t2026-12-02\tclaude\tx\nantfu/*\t2026-12-08\tai-ban\tnever\tclaude\tx\n",
                             "# header\ndataplat/dbatools\treason\n")
        self.assertIn("nodejs/node", names)
        self.assertIn("dataplat/dbatools", names)
        self.assertIn("antfu", names)  # owner/* skips the whole owner
        self.assertNotIn("old/r", names)  # its recheck date has come
        got = h.pick(issues, set(), names, 10, today)
        self.assertEqual([u for _, u, _ in got], ["https://github.com/o/good/issues/1"])
        self.assertEqual(h.pick(issues, {"https://github.com/o/good/issues/1"}, names, 10, today), [])

    def test_fast_merging_repo_ranks_first(self):  # John, 2026-12-09: favor repos that merge outside PRs fast
        today = dt.date(2026, 12, 9)
        issues = {"o/slow": self.entry(outside_merge_days=75), "o/fast": self.entry(outside_merge_days=2)}
        got = h.pick(issues, set(), set(), 10, today)
        self.assertEqual([u.split("/")[4] for _, u, _ in got], ["fast", "slow"])

    def test_merge_days_median_of_outsiders_only(self):
        prs = [{"created_at": "2026-12-01T00:00:00Z", "merged_at": "2026-12-02T00:00:00Z", "author_association": "NONE"},
               {"created_at": "2026-11-20T00:00:00Z", "merged_at": "2026-12-01T00:00:00Z", "author_association": "CONTRIBUTOR"},
               {"created_at": "2026-12-01T00:00:00Z", "merged_at": "2026-12-01T00:00:00Z", "author_association": "MEMBER"},
               {"created_at": "2026-12-01T00:00:00Z", "merged_at": None, "author_association": "NONE"},
               {"created_at": "2026-12-01T00:00:00Z", "merged_at": "2026-12-05T00:00:00Z", "author_association": "NONE",
                "user": {"login": "renovate[bot]"}}]
        self.assertEqual(h.merge_days(prs, NOW), 6.0)
        self.assertIsNone(h.merge_days([], NOW))

    def test_blocking_label_docs_and_no_outside_merges_drop(self):
        today = dt.date(2026, 12, 9)
        base = self.entry()["issues"][0]
        for change in ({"labels": ["needs-repro"]}, {"title": "Fix typo in README"}):
            e = self.entry(issues=[dict(base, **change)])
            self.assertEqual(h.pick({"o/r": e}, set(), set(), 5, today), [], change)
        # No outside merge in 90 days: outsiders may not be able to open a PR at all (lightningcss #1401).
        self.assertEqual(h.pick({"o/r": self.entry(outside_merged_90d=0)}, set(), set(), 5, today), [])

    def test_collaborators_only_repo_is_skipped(self):
        self.assertTrue(h.skipped("Parcel-Bundler/lightningcss", set(), {"parcel-bundler/lightningcss"}))
        self.assertFalse(h.skipped("pester/Pester", set(), {"parcel-bundler/lightningcss"}))
        self.assertIn("parcel-bundler/lightningcss", h.collab_only.repos())

    def test_ai_banned_repo_is_skipped(self):  # tracking/ai-policy.tsv, 2026-12-09
        self.assertTrue(h.skipped("yt-dlp/yt-dlp", set(), set(), {"yt-dlp/yt-dlp"}))
        self.assertFalse(h.skipped("pester/Pester", set(), set(), {"yt-dlp/yt-dlp"}))
        if (Path(__file__).parent / "ai_policy.py").exists():  # reply-watch's copy fetches only, without the list
            self.assertTrue(h.skipped("JHY/jsoup", set(), set()))  # the real list, loaded when none is passed

    def test_three_per_repo(self):
        today = dt.date(2026, 12, 9)
        base = self.entry()["issues"][0]
        e = self.entry(issues=[dict(base, n=i) for i in range(1, 7)])
        self.assertEqual(len(h.pick({"o/r": e}, set(), set(), 10, today)), 3)

    def test_self_filed_backlogs_and_dependency_bumps_drop(self):  # erkamyaman/rust-anything, rocketmq-rust, 12-09
        today = dt.date(2026, 12, 9)
        base = self.entry()["issues"][0]
        own = [dict(base, n=i, assoc="OWNER", created="2026-12-01") for i in range(1, 17)]
        self.assertEqual(h.pick({"o/r": self.entry(issues=own)}, set(), set(), 10, today), [])
        self.assertTrue(h.dead(dict(base, title="[Enhancement] Update rmcp from 3.12.0 to 3.12.1 (cargo)")))
        self.assertEqual(len(h.pick({"o/r": self.entry(issues=own[:5])}, set(), set(), 10, today)), 3)

    def test_real_repo_skips_file_parses(self):
        skips = Path(__file__).resolve().parent.parent / "tracking/repo-skips.tsv"
        if not skips.exists():
            self.skipTest("repo-skips.tsv lives in oss-contributions only")
        names = h.skip_names(skips.read_text(), "")
        for want in ("duckdb/duckdb", "nodejs/node", "pola-rs/polars", "immich-app/immich", "astral-sh"):
            self.assertIn(want, names)


class ReadIssue(unittest.TestCase):
    def fake(self, routes):
        calls = []

        def get(path, etag, token):
            calls.append(path)
            for k, v in routes.items():
                if path.startswith(k):
                    return 200, v, None, 999
            return 404, None, None, 999
        return get, calls

    def test_reads_comments_label_setters_claims_and_closed_prs(self):
        it = issue(7, labels=[{"name": "bug"}, {"name": "help wanted"}], comments=2,
                   user={"login": "rep"}, body="it breaks")
        comments = [{"user": {"login": "maint"}, "author_association": "MEMBER", "created_at": "2026-12-04T1",
                     "body": "Confirmed, PRs welcome"},
                    {"user": {"login": "sam"}, "author_association": "NONE", "created_at": "2026-12-05T1",
                     "body": "I'm taking this together with #6"}]
        timeline = [{"event": "labeled", "label": {"name": "bug"}, "actor": {"login": "maint"}},
                    {"event": "cross-referenced", "source": {"issue": {
                        "html_url": "https://github.com/o/r/pull/9", "title": "fix 7", "state": "closed",
                        "user": {"login": "x"}, "pull_request": {"merged_at": None}}}},
                    {"event": "cross-referenced", "source": {"issue": {"html_url": "https://github.com/o/r/issues/3"}}}]
        get, calls = self.fake({"/repos/o/r/issues/7/comments": comments, "/repos/o/r/issues/7/timeline": timeline,
                                "/repos/o/r/issues/7": it})
        got = h.read_issue("https://github.com/o/r/issues/7", None, get=get)
        self.assertEqual([c["author"] for c in got["comments"]], ["maint", "sam"])
        self.assertEqual(got["comments"][0]["assoc"], "MEMBER")
        self.assertEqual(got["labels"], [{"name": "bug", "by": "maint"}, {"name": "help wanted", "by": ""}])
        self.assertEqual(got["claims"], ["sam"])
        self.assertEqual(got["prs"], [{"url": "https://github.com/o/r/pull/9", "title": "fix 7", "state": "closed",
                                       "author": "x", "merged": False}])
        self.assertEqual(got["comment_count"], 2)

    def test_pr_reviews_and_inline_comments_are_read(self):  # mssql-django 641, 2026-12-11
        it = issue(8, user={"login": "us"}, body="fix", pull_request={"url": "x"})
        reviews = [{"user": {"login": "copilot-pull-request-reviewer[bot]"}, "author_association": "NONE",
                    "state": "COMMENTED", "submitted_at": "2026-12-08T00:40:00Z", "body": "2 comments",
                    "html_url": "https://github.com/o/r/pull/8#pullrequestreview-1"}]
        inline = [{"id": 11, "user": {"login": "copilot-pull-request-reviewer[bot]"}, "path": "mssql/operations.py",
                   "line": 634, "created_at": "2026-12-08T00:40:00Z", "body": "escape the apostrophe",
                   "html_url": "https://github.com/o/r/pull/8#discussion_r11"},
                  {"id": 12, "in_reply_to_id": 11, "user": {"login": "us"}, "original_line": 630,
                   "path": "mssql/operations.py", "created_at": "2026-12-08T01:00:00Z", "body": "fixed"}]
        get, calls = self.fake({"/repos/o/r/issues/8/comments": [], "/repos/o/r/issues/8/timeline": [],
                                "/repos/o/r/pulls/8/reviews": reviews, "/repos/o/r/pulls/8/comments": inline,
                                "/repos/o/r/issues/8": it})
        got = h.read_issue("https://github.com/o/r/pull/8", None, get=get)
        self.assertEqual(got["reviews"][0]["state"], "COMMENTED")
        self.assertEqual([(c["id"], c["in_reply_to"], c["line"]) for c in got["review_comments"]],
                         [(11, None, 634), (12, 11, 630)])
        self.assertEqual(got["review_comments"][0]["body"], "escape the apostrophe")

    def test_an_issue_reads_no_pr_lists(self):
        get, calls = self.fake({"/repos/o/r/issues/7/comments": [], "/repos/o/r/issues/7/timeline": [],
                                "/repos/o/r/issues/7": issue(7)})
        got = h.read_issue("https://github.com/o/r/issues/7", None, get=get)
        self.assertEqual((got["reviews"], got["review_comments"]), ([], []))
        self.assertFalse([c for c in calls if "/pulls/" in c])

    def test_fork_commits_forks_and_branch_named_prs_are_read(self):  # mypyllant 497/542, 2026-12-11
        it = issue(497, user={"login": "rep"}, body="refresh token reuse exceeded", created_at="2026-09-26T10:00:00Z")
        sha = "4548aae0d1f0c5c4f2f0a1b2c3d4e5f60718293a"
        timeline = [{"event": "referenced", "commit_id": sha, "actor": {"login": "mKenfenheuer"},
                     "created_at": "2026-10-23T09:00:00Z",
                     "commit_url": f"https://api.github.com/repos/mKenfenheuer/mypyllant-component/commits/{sha}"}]
        forks = [{"full_name": "mKenfenheuer/mypyllant-component", "owner": {"login": "mKenfenheuer"},
                  "default_branch": "main", "pushed_at": "2026-10-23T09:00:00Z"},
                 {"full_name": "dirtyvanity/mypyllant-component", "owner": {"login": "dirtyvanity"},
                  "default_branch": "main", "pushed_at": "2026-12-07T09:00:00Z"},
                 {"full_name": "old/mypyllant-component", "owner": {"login": "old"}, "default_branch": "main",
                  "pushed_at": "2025-01-01T00:00:00Z"}]
        compare = {"ahead_by": 2, "files": [{"filename": "custom_components/mypyllant/coordinator.py"}],
                   "commits": [{"sha": sha, "commit": {"message": "fix: recover from revoked sessions (#497)",
                                                       "author": {"date": "2026-10-23T09:00:00Z"}}},
                               {"sha": "b" * 40, "commit": {"message": "unrelated", "author": {"date": "2026-10-23"}}}]}
        pulls = [{"html_url": "https://github.com/o/r/pull/600", "title": "Serialize refresh", "body": "",
                  "state": "open", "user": {"login": "z"}, "head": {"ref": "fix-497-lock", "label": "z:fix-497-lock"},
                  "updated_at": "2026-12-06T00:00:00Z"},
                 {"html_url": "https://github.com/o/r/pull/601", "title": "bump 4970", "body": "", "state": "open",
                  "user": {"login": "w"}, "head": {"ref": "deps"}}]
        get, calls = self.fake({"/repos/o/r/issues/497/comments": [], "/repos/o/r/issues/497/timeline": timeline,
                                "/repos/o/r/issues/497": it, "/repos/o/r/pulls?": pulls, "/repos/o/r/forks?": forks,
                                "/repos/o/r/compare/main...mKenfenheuer:main": compare, "/repos/o/r": {"default_branch": "main"}})
        got = h.read_issue("https://github.com/o/r/issues/497", None, get=get)
        self.assertEqual(got["commits"], [{"sha": sha, "repo": "mKenfenheuer/mypyllant-component", "by": "mKenfenheuer",
                                           "date": "2026-10-23"}])
        self.assertEqual(got["forks"], [{"fork": "mKenfenheuer/mypyllant-component", "pushed": "2026-10-23",
                                         "commits": 2, "mentions": [sha[:12]],
                                         "files": ["custom_components/mypyllant/coordinator.py"]}])
        self.assertEqual([p["url"] for p in got["prs"]], ["https://github.com/o/r/pull/600"])
        self.assertFalse(any("dirtyvanity:" in c or "old:" in c for c in calls))

    def test_branch_names_need_an_issue_word(self):  # Fable, 12-11: version numbers are not issues
        for head in ("fix-497-lock", "issue_497", "gh-497", "bug/497", "fixes-497", "497-token-refresh-lock",
                     "feature/497-lock", "hotfix-497", "bugfix/497", "patch-497", "497"):
            self.assertTrue(h.branch_names(497).search(head), head)
        for n, head in ((4, "renovate/actions-checkout-4"), (20, "update-node-20"), (12, "python-3-12"),
                        (2025, "copyright-2025"), (497, "fix-4970")):
            self.assertFalse(h.branch_names(n).search(head), head)

    def test_rate_limits_and_old_divergence_are_recorded(self):
        it = issue(5, created_at="2026-12-01T00:00:00Z")
        forks = [{"full_name": "a/r", "owner": {"login": "a"}, "default_branch": "main", "pushed_at": "2026-12-05"},
                 {"full_name": "b/r", "owner": {"login": "b"}, "default_branch": "dev/x", "pushed_at": "2026-12-04"}]
        old = {"ahead_by": 40, "files": [{"filename": "src/a.py"}],
               "commits": [{"sha": "c" * 40, "commit": {"message": "merge upstream", "author": {"date": "2026-12-05"}}}]}
        routes = {"/repos/o/r/issues/5/comments": [], "/repos/o/r/issues/5/timeline": [], "/repos/o/r/issues/5": it,
                  "/repos/o/r/pulls?": [], "/repos/o/r/forks?": forks, "/repos/o/r/compare/main...a:main": old,
                  "/repos/o/r": {"default_branch": "main"}}
        calls = []

        def get(path, etag, token):
            calls.append(path)
            if path.startswith("/repos/o/r/compare/main...b:"):
                return 403, None, None, 0
            for k, v in routes.items():
                if path.startswith(k):
                    return 200, v, None, 999
            return 404, None, None, 999
        got = h.read_issue("https://github.com/o/r/issues/5", None, get=get)
        self.assertEqual(got["forks"][0]["files"], [])  # 40 ahead, 1 new: the files are old divergence
        self.assertEqual(got["errors"], ["1 fork compares refused (rate limit or server error)"])
        self.assertIn("/repos/o/r/compare/main...b:dev%2Fx", calls)

    def test_bad_url_and_missing_issue_say_so(self):
        get, _ = self.fake({})
        self.assertEqual(h.read_issue("https://example.com/x", None, get=get)["error"], "not an issue url")
        self.assertEqual(h.read_issue("https://github.com/o/r/issues/1", None, get=get)["error"], "HTTP 404")

    def test_file_name(self):
        self.assertEqual(h.read_name("https://github.com/o/r.js/issues/12"), "o__r.js__12.json")
        self.assertIsNone(h.read_name("https://github.com/o/r"))


if __name__ == "__main__":
    unittest.main()
