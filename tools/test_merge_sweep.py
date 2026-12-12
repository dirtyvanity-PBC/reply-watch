"""Tests for tools/merge_sweep.py: each flag fires on its input and stays quiet without it."""
import datetime as dt, json, pathlib, sys, tempfile, unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import merge_sweep as ms

NOW = dt.datetime(2026, 12, 11, 12, tzinfo=dt.timezone.utc)
US = {"login": "dirtyvanity", "__typename": "User"}
MAINT = {"login": "maint", "__typename": "User"}
BOT = {"login": "codecov", "__typename": "Bot"}


def pr(**kw):
    base = {"url": "https://github.com/o/r/pull/1", "number": 1, "title": "t", "isDraft": False,
            "createdAt": "2026-12-09T00:00:00Z", "updatedAt": "2026-12-10T00:00:00Z", "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN", "reviewDecision": None, "repository": {"nameWithOwner": "o/r"},
            "commits": {"nodes": [{"commit": {"committedDate": "2026-12-10T00:00:00Z",
                                              "statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}}}}]},
            "reviews": {"nodes": []}, "comments": {"nodes": []}}
    base.update(kw)
    return base


def with_checks(*nodes):
    return {"nodes": [{"commit": {"committedDate": "2026-12-10T00:00:00Z",
                                  "statusCheckRollup": {"contexts": {"nodes": list(nodes)}}}}]}


def run(name, concl, status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "conclusion": concl, "status": status, "detailsUrl": f"u/{name}", "title": ""}


class Flags(unittest.TestCase):
    def test_clean_pr_has_no_flags(self):
        self.assertEqual(ms.assess(pr(), NOW)["flags"], [])

    def test_red_check_listed_with_url(self):
        i = ms.assess(pr(commits=with_checks(run("test", "FAILURE"), run("lint", "SUCCESS"))), NOW)
        self.assertEqual(i["flags"], ["red"])
        self.assertEqual(i["red"], [{"name": "test", "url": "u/test", "summary": ""}])

    def test_maintainer_gate_is_not_red(self):
        i = ms.assess(pr(commits=with_checks(run("Validate milestone", "FAILURE"), run("pr-required-labels", "FAILURE"))), NOW)
        self.assertEqual(i["flags"], [])
        self.assertEqual(i["gates"], ["Validate milestone", "pr-required-labels"])

    def test_cla_check_is_cla_not_red(self):
        status = {"__typename": "StatusContext", "context": "license/cla", "state": "PENDING", "targetUrl": "cla", "description": ""}
        i = ms.assess(pr(commits=with_checks(status)), NOW)
        self.assertEqual(i["flags"], ["cla"])

    def test_cla_bot_comment_unsigned_then_signed(self):
        bot = {"login": "CLAassistant", "__typename": "User"}
        c1 = {"author": bot, "body": "Please sign our CLA. Not signed yet.", "createdAt": "2026-12-10T01:00:00Z", "url": "c1"}
        self.assertIn("cla", ms.assess(pr(comments={"nodes": [c1]}), NOW)["flags"])
        c2 = dict(c1, body="All committers have signed the CLA.", url="c2")
        self.assertNotIn("cla", ms.assess(pr(comments={"nodes": [c1, c2]}), NOW)["flags"])

    def test_changes_requested_by_latest_review_only(self):
        r1 = {"author": MAINT, "state": "CHANGES_REQUESTED", "body": "fix x", "submittedAt": "2026-12-09T10:00:00Z", "url": "r1"}
        r2 = dict(r1, state="APPROVED", submittedAt="2026-12-10T10:00:00Z", url="r2", body="")
        self.assertIn("changes", ms.assess(pr(reviews={"nodes": [r1]}), NOW)["flags"])
        self.assertNotIn("changes", ms.assess(pr(reviews={"nodes": [r1, r2]}), NOW)["flags"])

    def test_waiting_when_person_spoke_last_not_bot(self):
        c = {"author": MAINT, "body": "can you add a test?", "createdAt": "2026-12-10T05:00:00Z", "url": "c"}
        i = ms.assess(pr(comments={"nodes": [c]}), NOW)
        self.assertIn("waiting", i["flags"])
        self.assertEqual(i["last_human"]["text"], "can you add a test?")
        b = dict(c, author=BOT)
        self.assertNotIn("waiting", ms.assess(pr(comments={"nodes": [b]}), NOW)["flags"])
        ours = {"author": US, "body": "done", "createdAt": "2026-12-10T06:00:00Z", "url": "o"}
        self.assertNotIn("waiting", ms.assess(pr(comments={"nodes": [c, ours]}), NOW)["flags"])

    def test_plain_approval_is_not_waiting(self):
        # rules_python 4614, 2026-12-12: aignas approved with "Thanks!" and the page listed it as ours to unblock.
        r = {"author": MAINT, "state": "APPROVED", "body": "Thanks!", "submittedAt": "2026-12-10T05:00:00Z", "url": "r"}
        i = ms.assess(pr(reviews={"nodes": [r]}), NOW)
        self.assertNotIn("waiting", i["flags"])
        self.assertEqual(i["last_human"]["by"], "maint")
        self.assertEqual(i["approved_by"], ["maint"])
        asks = dict(r, body="LGTM, but could you also add a changelog entry?")
        self.assertIn("waiting", ms.assess(pr(reviews={"nodes": [asks]}), NOW)["flags"])
        comment = dict(r, state="COMMENTED", body="Thanks!")
        self.assertIn("waiting", ms.assess(pr(reviews={"nodes": [comment]}), NOW)["flags"])

    def test_conflict_and_behind(self):
        self.assertEqual(ms.assess(pr(mergeable="CONFLICTING", mergeStateStatus="DIRTY"), NOW)["flags"], ["conflict"])
        self.assertEqual(ms.assess(pr(mergeStateStatus="BEHIND"), NOW)["flags"], ["behind"])

    def test_ci_approval(self):
        i = ms.assess(pr(commits=with_checks(run("ci", "ACTION_REQUIRED"))), NOW)
        self.assertEqual(i["flags"], ["ci-approval"])

    def test_quiet_counts_people_not_bots(self):
        old = pr(createdAt="2026-11-01T00:00:00Z", commits=with_checks())
        old["commits"]["nodes"][0]["commit"]["committedDate"] = "2026-12-01T00:00:00Z"
        b = {"author": BOT, "body": "coverage", "createdAt": "2026-12-11T00:00:00Z", "url": "b"}
        i = ms.assess(dict(old, comments={"nodes": [b]}), NOW)
        self.assertIn("quiet", i["flags"])
        self.assertEqual(i["quiet_days"], 10)
        self.assertNotIn("quiet", ms.assess(pr(), NOW)["flags"])


class Collect(unittest.TestCase):
    def test_every_peer_pms_repos_are_left_to_them(self):  # forge 246: pm:openai repos were swept as Marlow's
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "c.csv"
            path.write_text("date,repo,issue_url,branch,status,notes\nd,O/Ai,u,,building,pm:openai P1\n"
                            "d,g/em,u,,opened,pm:gemini\nd,m/ar,u,,opened,plain\n", encoding="utf-8")
            repos = ms.gemini_repos(path)
        self.assertEqual(repos, {"o/ai", "g/em"})
        self.assertEqual(ms.plan({"repo": "o/ai", "flags": ["red"]}, [], repos)[0][0], "skip")

    def test_pages_and_sorts(self):
        pages = [
            {"data": {"rateLimit": {"cost": 1}, "search": {"pageInfo": {"hasNextPage": True, "endCursor": "a"},
                      "nodes": [pr(url="https://github.com/z/z/pull/2", number=2, repository={"nameWithOwner": "z/z"})]}}},
            {"data": {"rateLimit": {"cost": 1}, "search": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                      "nodes": [pr(), {}]}}},
        ]
        seen = []
        def fetch(q, v):
            seen.append(v["after"])
            return pages[len(seen) - 1]
        s = ms.collect(fetch, NOW)
        self.assertEqual(seen, [None, "a"])
        self.assertEqual([i["repo"] for i in s["items"]], ["o/r", "z/z"])
        self.assertEqual((s["open"], s["graphql_cost"]), (2, 2))

    def test_halves_page_on_timeout(self):
        sizes = []
        def fetch(q, v):
            sizes.append(v["first"])
            if v["first"] > 2:
                raise ms.Overloaded("HTTP 504")
            return {"data": {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [pr()]}}}
        self.assertEqual(ms.collect(fetch, NOW)["open"], 1)
        self.assertEqual(sizes, [10, 5, 2])

    def test_write_skips_same_day_no_change(self):
        s = ms.collect(lambda q, v: {"data": {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [pr()]}}}, NOW)
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "sweep.json"
            self.assertTrue(ms.write_if_changed(s, out))
            self.assertFalse(ms.write_if_changed(dict(s, generated="2026-12-11T12:05:00Z"), out))  # 5 min later
            # forge 242: 26 minutes on, nothing new, the stamp still moves (the page's "Checked" time)
            self.assertTrue(ms.write_if_changed(dict(s, generated="2026-12-11T12:26:00Z"), out))
            self.assertTrue(ms.write_if_changed(dict(s, generated="2026-12-12T13:00:00Z"), out))


class RedOnBase(unittest.TestCase):
    """EFCorePowerTools 3586 (2026-12-11): our red check sat 2 hours unseen. Only a red that is ours counts."""
    def red_item(self, *names, head="h1"):
        i = ms.assess(pr(baseRefName="main", commits=with_checks(*(run(n, "FAILURE") for n in names))), NOW)
        i["head"] = head
        return i

    def rest(self, base_failing, fail=False, commits=None):
        """commits: [(sha, {check_key or status context: conclusion})] newest first; default one commit failing base_failing."""
        commits = commits or [("s1", {n: "failure" for n in base_failing})]
        calls = []
        def rest(path):
            calls.append(path)
            if fail:
                raise RuntimeError("HTTP 500")
            if "/commits?sha=" in path:
                return [{"sha": sha} for sha, _ in commits]
            sha = path.split("/commits/")[1].split("/")[0]
            res = dict(commits)[sha]
            if path.endswith("/status"):
                return {"statuses": [{"context": n, "state": v} for n, v in res.items() if "/" in n]}
            if "/annotations" in path:
                return []
            return {"check_runs": [{"name": n, "status": "completed", "conclusion": v} for n, v in res.items() if "/" not in n]}
        return rest, calls

    def test_red_also_on_base_is_not_ours(self):
        i = self.red_item("build")
        rest, calls = self.rest({"build", "ci/legacy"})
        ms.mark_base([i], rest, read_job=lambda r, u: "")
        self.assertEqual(i["flags"], ["red-base"])
        self.assertTrue(i["red"][0]["on_base"])
        self.assertIn("repos/o/r/commits?sha=main&per_page=8", calls)

    def test_red_only_on_our_head_stays_red(self):
        i = self.red_item("build", "format")
        ms.mark_base([i], self.rest({"build"})[0], read_job=lambda r, u: "")
        self.assertIn("red", i["flags"])
        self.assertEqual([c["on_base"] for c in i["red"]], [True, False])

    def test_unreadable_base_keeps_it_red(self):
        i = self.red_item("build")
        ms.mark_base([i], self.rest(set(), fail=True)[0], read_job=lambda r, u: "")
        self.assertIn("red", i["flags"])
        self.assertTrue(i["base_unknown"])

    def test_one_base_read_per_repo(self):
        a, b = self.red_item("x"), self.red_item("y")
        rest, calls = self.rest(set())
        ms.mark_base([a, b], rest, read_job=lambda r, u: "")
        self.assertEqual(len(calls), 3)  # one commits list, one commit's check runs and statuses

    def test_sqlserverdsc_external_ci_on_older_base_commits_and_renamed_statuses(self):
        # 2026-12-11: SqlServerDsc 2494/2495/2498 flagged ours; main's Azure Pipelines and AppVeyor had failed the
        # same jobs since 12-07, on base commits behind the tip, and AppVeyor names its status /pr vs /branch.
        azure = "dsccommunity.SqlServerDsc (Integration Test Resources - SQL Server Integration SQL2019_WIN2022)"
        i = self.red_item("continuous-integration/appveyor/pr", "dsccommunity.SqlServerDsc", azure)
        commits = [("tip", {"build": "success"}),                       # Azure hasn't reported on the tip yet
                   ("c2", {"dsccommunity.SqlServerDsc": "failure", azure: "failure", "build": "success",
                           "continuous-integration/appveyor/branch": "failure"}),
                   ("c3", {"dsccommunity.SqlServerDsc": "success"})]   # older green: the newest result wins
        ms.mark_base([i], self.rest(set(), commits=commits)[0], read_job=lambda r, u: "")
        self.assertEqual(i["flags"], ["red-base"])

    def test_fixed_on_base_since_means_ours(self):
        i = self.red_item("lint")
        commits = [("tip", {"lint": "success"}), ("old", {"lint": "failure"})]
        ms.mark_base([i], self.rest(set(), commits=commits)[0], read_job=lambda r, u: "")
        self.assertEqual(i["flags"], ["red"])

    def test_cancelled_on_base_is_no_answer(self):
        i = self.red_item("lint")
        ms.mark_base([i], self.rest(set(), commits=[("tip", {"lint": "cancelled"})])[0], read_job=lambda r, u: "")
        self.assertEqual(i["flags"], ["red"])

    def test_transient_download_failure_is_a_rerun_not_a_fix(self):
        i = self.red_item("build")
        log = "Install-Module : Response status code does not indicate success: 502 (Bad Gateway).\nPSGallery"
        ms.mark_base([i], self.rest(set())[0], read_job=lambda r, u: log)
        self.assertEqual(i["flags"], ["red-transient"])
        self.assertEqual(ms.plan(i, [], set())[0][0], "rerun?")
        j = self.red_item("build")
        ms.mark_base([j], self.rest(set())[0], read_job=lambda r, u: "AssertionError: expected 502 tests to pass")
        self.assertEqual(j["flags"], ["red"])

    def test_base_walk_stops_once_every_red_check_has_an_answer(self):
        i = self.red_item("lint")
        rest, calls = self.rest(set(), commits=[("tip", {"lint": "failure"}), ("c2", {"lint": "success"})])
        ms.mark_base([i], rest, read_job=lambda r, u: "")
        self.assertEqual(i["flags"], ["red-base"])
        self.assertFalse([c for c in calls if "/c2/" in c])

    def test_refused_local_service_is_ours_and_a_known_transient_job_is_not_read_again(self):
        i = self.red_item("build")
        ms.mark_base([i], self.rest(set())[0], read_job=lambda r, u: "connect ECONNREFUSED 127.0.0.1:1433\n1 failed")
        self.assertEqual(i["flags"], ["red"])
        self.assertTrue(ms.is_transient("npm ERR! connect ECONNRESET registry.npmjs.org"))
        j = self.red_item("build")
        j["red"][0]["url"] = "https://github.com/o/r/actions/runs/1/job/2"
        old = {"items": [{"red": [{"url": j["red"][0]["url"], "transient": True}]}]}
        def boom(r, u):
            raise AssertionError("read again")
        ms.mark_base([j], self.rest(set())[0], read_job=boom, old=old)
        self.assertEqual(j["flags"], ["red-transient"])

    def test_unreadable_base_keeps_last_answer_at_same_head(self):
        i = self.red_item("build")
        old = {"items": [{"url": i["url"], "head": "h1", "red": [{"name": "build", "on_base": True}]}]}
        ms.mark_base([i], self.rest(set(), fail=True)[0], read_job=lambda r, u: "", old=old)
        self.assertEqual(i["flags"], ["red-base"])
        j = self.red_item("build", head="h2")
        ms.mark_base([j], self.rest(set(), fail=True)[0], read_job=lambda r, u: "", old=old)
        self.assertEqual(j["flags"], ["red"])

    def test_still_red_after_its_rerun_is_ours(self):
        log = "Install-Module : Response status code does not indicate success: 502 (Bad Gateway)."
        first = self.red_item("build")
        first["red"][0]["url"] = "https://github.com/o/r/actions/runs/1/job/10"
        ms.mark_base([first], self.rest(set())[0], read_job=lambda r, u: log)
        self.assertEqual(first["flags"], ["red-transient"])
        old = {"items": [first]}
        same = self.red_item("build")   # the same job, next sweep: still waiting on the rerun
        same["red"][0]["url"] = "https://github.com/o/r/actions/runs/1/job/10"
        ms.mark_base([same], self.rest(set())[0], read_job=lambda r, u: log, old=old)
        self.assertEqual(same["flags"], ["red-transient"])
        rerun = self.red_item("build")  # rerun failed again, even with the same 502 text
        rerun["red"][0]["url"] = "https://github.com/o/r/actions/runs/1/job/11"
        ms.mark_base([rerun], self.rest(set())[0], read_job=lambda r, u: log, old=old)
        self.assertEqual(rerun["flags"], ["red"])
        self.assertTrue(rerun["red"][0]["after_rerun"])
        later = self.red_item("build")  # stays ours on later sweeps
        later["red"][0]["url"] = "https://github.com/o/r/actions/runs/1/job/11"
        ms.mark_base([later], self.rest(set())[0], read_job=lambda r, u: log, old={"items": [rerun]})
        self.assertEqual(later["flags"], ["red"])
        pushed = self.red_item("build", head="h2")  # a new push starts fresh
        pushed["red"][0]["url"] = "https://github.com/o/r/actions/runs/2/job/20"
        ms.mark_base([pushed], self.rest(set())[0], read_job=lambda r, u: log, old={"items": [rerun]})
        self.assertEqual(pushed["flags"], ["red-transient"])

    def test_rerun_under_way_is_remembered_and_a_green_one_forgotten(self):
        log = "Install-Module : Response status code does not indicate success: 502 (Bad Gateway)."
        job = "https://github.com/o/r/actions/runs/1/job/%d"
        def sweep(old, conclusion, n, status="COMPLETED"):
            check = dict(run("build", conclusion, status=status), detailsUrl=job % n)
            i = ms.assess(pr(baseRefName="main", commits=with_checks(check)), NOW)
            i["head"] = "h1"
            ms.mark_base([i], self.rest(set())[0], read_job=lambda r, u: log, old=old and {"items": [old]})
            self.assertNotIn("running", i)
            return i
        first = sweep(None, "FAILURE", 10)
        self.assertEqual(first["flags"], ["red-transient"])
        during = sweep(first, None, 11, status="IN_PROGRESS")   # this sweep lands while the rerun runs
        self.assertEqual(during["flags"], [])
        failed = sweep(during, "FAILURE", 11)
        self.assertEqual(failed["flags"], ["red"])
        self.assertTrue(failed["red"][0]["after_rerun"])
        again = sweep(sweep(failed, None, 12, status="IN_PROGRESS"), "FAILURE", 12)   # a second rerun: still ours
        self.assertEqual(again["flags"], ["red"])
        green = sweep(during, "SUCCESS", 11)                    # the rerun passed: nothing is remembered
        self.assertNotIn("transient_jobs", green)
        self.assertEqual(sweep(green, "FAILURE", 12)["flags"], ["red-transient"])

    def test_two_checks_with_one_key_are_not_each_others_rerun(self):
        log = "Install-Module : Response status code does not indicate success: 502 (Bad Gateway)."
        def sweep(old, a, b):
            i = self.red_item("build", "build")   # the same job name in two workflows
            i["red"][0]["url"], i["red"][1]["url"] = a, b
            ms.mark_base([i], self.rest(set())[0], read_job=lambda r, u: log, old=old and {"items": [old]})
            return i
        first = sweep(None, "https://x/job/1", "https://x/job/2")
        self.assertEqual(first["flags"], ["red-transient"])
        self.assertEqual(sweep(first, "https://x/job/1", "https://x/job/2")["flags"], ["red-transient"])
        self.assertEqual(sweep(first, "https://x/job/2", "https://x/job/1")["flags"], ["red-transient"])
        rerun = sweep(first, "https://x/job/1", "https://x/job/3")
        self.assertEqual(rerun["flags"], ["red"])
        self.assertEqual([bool(c.get("after_rerun")) for c in rerun["red"]], [False, True])

    def test_status_without_a_url_never_counts_as_rerun(self):
        def sweep(old):
            i = self.red_item("build")
            i["red"][0].update(url=None, summary="connection reset by peer")
            ms.mark_base([i], self.rest(set())[0], read_job=lambda r, u: "", old=old and {"items": [old]})
            return i
        self.assertEqual(sweep(sweep(None))["flags"], ["red-transient"])

    def test_check_key(self):
        self.assertEqual(ms.check_key("Build (pull_request)"), ms.check_key("build (push)"))
        self.assertEqual(ms.check_key("ci/appveyor/pr"), ms.check_key("ci/appveyor/branch"))

    def test_red_since_kept_for_same_head_reset_for_a_new_push(self):
        i = self.red_item("format")
        old = {"items": [dict(i, red_since="2026-12-11T10:00:00Z")]}
        ms.carry_red_since([i], old, NOW)
        self.assertEqual(i["red_since"], "2026-12-11T10:00:00Z")
        j = self.red_item("format", head="h2")
        ms.carry_red_since([j], old, NOW)
        self.assertEqual(j["red_since"], "2026-12-11T12:00:00Z")
        k = self.red_item("format")
        ms.carry_red_since([k], None, NOW)
        self.assertEqual(k["red_since"], "2026-12-11T12:00:00Z")

    def test_collect_marks_base_and_carries_red_since(self):
        node = pr(baseRefName="main", commits={"nodes": [{"commit": {
            "oid": "h1", "committedDate": "2026-12-10T00:00:00Z",
            "statusCheckRollup": {"contexts": {"nodes": [run("format", "FAILURE")]}}}}]})
        fetch = lambda q, v: {"data": {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [node]}}}
        old = {"items": [{"url": node["url"], "head": "h1", "flags": ["red"], "red_since": "2026-12-11T11:00:00Z"}]}
        s = ms.collect(fetch, NOW, rest=self.rest(set())[0], old=old)
        self.assertEqual((s["items"][0]["head"], s["items"][0]["red_since"]), ("h1", "2026-12-11T11:00:00Z"))


class Plan(unittest.TestCase):
    def item(self, *flags, **kw):
        return dict({"url": "u", "repo": "o/r", "flags": list(flags), "quiet_days": 9, "draft": False}, **kw)

    def test_nudge_once(self):
        self.assertEqual(ms.plan(self.item("quiet"), [], set()), [("nudge", "9 quiet days")])
        self.assertEqual(ms.plan(self.item("quiet"), [{"action": "nudge", "by": "x", "note": ""}], set()), [])

    def test_no_nudge_when_ours_to_fix(self):
        steps = ms.plan(self.item("quiet", "changes"), [], set())
        self.assertEqual([v for v, _ in steps], ["fix"])

    def test_owner_shown_and_gemini_skipped(self):
        steps = ms.plan(self.item("red"), [{"action": "owner", "by": "Builder 1", "note": ""}], set())
        self.assertEqual(steps[0], ("fix", "red (owned by Builder 1)"))
        self.assertEqual(ms.plan(self.item("red"), [], {"o/r"})[0][0], "skip")

    def test_cla_goes_to_john_once(self):
        it = self.item("cla", cla=[{"name": "license/cla", "url": "c"}])
        self.assertEqual(ms.plan(it, [], set()), [("john-cla", "c")])
        self.assertEqual(ms.plan(it, [{"action": "cla", "by": "x", "note": ""}], set()), [])

    def test_record_and_load_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "l.tsv"
            ms.record("u", "owner", "Builder 1", "sequelize", path=p)
            ms.record("u", "nudge", "sweep", path=p)
            rows = ms.load_ledger(p)["u"]
            self.assertEqual([r["action"] for r in rows], ["owner", "nudge"])
            with self.assertRaises(SystemExit):
                ms.record("u", "bogus", "x", path=p)


if __name__ == "__main__":
    unittest.main()
