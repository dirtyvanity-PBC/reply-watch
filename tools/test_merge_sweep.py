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
            self.assertFalse(ms.write_if_changed(dict(s, generated="2026-12-11T13:00:00Z"), out))
            self.assertTrue(ms.write_if_changed(dict(s, generated="2026-12-12T13:00:00Z"), out))


class RedOnBase(unittest.TestCase):
    """EFCorePowerTools 3586 (2026-12-11): our red check sat 2 hours unseen. Only a red that is ours counts."""
    def red_item(self, *names, head="h1"):
        i = ms.assess(pr(baseRefName="main", commits=with_checks(*(run(n, "FAILURE") for n in names))), NOW)
        i["head"] = head
        return i

    def rest(self, base_failing, fail=False):
        calls = []
        def rest(path):
            calls.append(path)
            if fail:
                raise RuntimeError("HTTP 500")
            if path.endswith("/status"):
                return {"statuses": [{"context": "ci/legacy", "state": "failure"}] if "ci/legacy" in base_failing else []}
            return {"check_runs": [{"name": n, "conclusion": "failure"} for n in base_failing if n != "ci/legacy"]}
        return rest, calls

    def test_red_also_on_base_is_not_ours(self):
        i = self.red_item("build")
        rest, calls = self.rest({"build", "ci/legacy"})
        ms.mark_base([i], rest)
        self.assertEqual(i["flags"], ["red-base"])
        self.assertTrue(i["red"][0]["on_base"])
        self.assertIn("repos/o/r/commits/main/check-runs?per_page=100", calls)

    def test_red_only_on_our_head_stays_red(self):
        i = self.red_item("build", "format")
        ms.mark_base([i], self.rest({"build"})[0])
        self.assertIn("red", i["flags"])
        self.assertEqual([c["on_base"] for c in i["red"]], [True, False])

    def test_unreadable_base_keeps_it_red(self):
        i = self.red_item("build")
        ms.mark_base([i], self.rest(set(), fail=True)[0])
        self.assertIn("red", i["flags"])
        self.assertTrue(i["base_unknown"])

    def test_one_base_read_per_repo(self):
        a, b = self.red_item("x"), self.red_item("y")
        rest, calls = self.rest(set())
        ms.mark_base([a, b], rest)
        self.assertEqual(len(calls), 2)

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
