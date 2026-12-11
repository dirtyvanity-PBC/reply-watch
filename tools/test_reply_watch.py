"""Reply watch picks the right items and reports maintainer activity, not our own."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import datetime as dt  # noqa: E402
import reply_watch  # noqa: E402
from reply_watch import carried, changes, human, is_invite, is_bot, items, young  # noqa: E402

CSV = """date,repo,issue_url,branch,status,notes
2026-12-01,a/b,https://github.com/a/b/issues/1,,watch,"first look"
2026-12-02,a/b,https://github.com/a/b/issues/1,x,opened,"PR https://github.com/a/b/pull/9 opened; see also https://github.com/c/d/pull/5"
2026-12-01,a/b,https://github.com/a/b/issues/2,,opened,"PR https://github.com/a/b/pull/3"
2026-12-03,a/b,https://github.com/a/b/issues/2,,merged,"PR 3 merged"
2026-12-01,a/b,(new issue: not filed yet),,pushed,""
2026-12-01,e/f,https://github.com/e/f/issues/4,,skipped,"https://github.com/e/f/pull/8 already fixes it"
"""

BASE = {"url": "u", "title": "t", "state": "open", "comments": 1, "human_last_by": "maint", "human_last_url": "c1",
        "merged": False, "human_reviews": 0, "checks_failed": 0}


class Items(unittest.TestCase):
    def test_last_row_decides_and_prs_in_notes_join(self):
        w = items(CSV)
        self.assertEqual(w[("a/b", 1)], "issue")
        self.assertEqual(w[("a/b", 9)], "pr?")      # the owner's PR from the notes; author checked at fetch time
        self.assertNotIn(("c/d", 5), w)             # another repo's PR mentioned in passing
        self.assertNotIn(("a/b", 2), w)             # merged: done
        self.assertNotIn(("a/b", 3), w)
        self.assertNotIn(("e/f", 4), w)             # skipped
        self.assertNotIn(("e/f", 8), w)

    def test_extra_file_adds_items(self):
        w = items(CSV, "# hand-added\nx/y 7 pr\nbad line\nx/y 8 issue  # why\n")
        self.assertEqual(w[("x/y", 7)], "pr")
        self.assertEqual(w[("x/y", 8)], "issue")


class Carried(unittest.TestCase):
    def test_open_items_stay_until_closed(self):
        old = {"a/b#1": dict(BASE), "a/b#2": dict(BASE, state="closed"), "c/d#3": {"state": "open", "comments": 0}}
        self.assertEqual(carried(old), {("a/b", 1): "pr", ("c/d", 3): "issue"})


class Young(unittest.TestCase):
    def test_only_open_prs_opened_recently(self):
        now = dt.datetime(2026, 12, 7, 19, 0, tzinfo=dt.timezone.utc)
        state = {"a/b#1": dict(BASE, opened="2026-12-07T18:28:09Z"),
                 "a/b#2": dict(BASE, opened="2026-12-07T17:00:00Z"),
                 "a/b#3": {"state": "open", "opened": "2026-12-07T18:50:00Z"},  # an issue, not a PR
                 "a/b#4": dict(BASE, state="closed", opened="2026-12-07T18:50:00Z")}
        self.assertEqual(young(state, now=now), ["a/b#1"])


class Changes(unittest.TestCase):
    def test_nothing_changed(self):
        self.assertEqual(changes(BASE, dict(BASE)), [])

    def test_report_links_nothing_so_github_posts_no_cross_reference(self):
        # A plain link in the public inbox posts "referenced this" on the maintainers' PR (rstr#54, 2026-12-11).
        found = {"o/r#54": ({"url": "https://github.com/o/r/pull/54", "title": "Fix `x` for @someone, see a/b#3"},
                            ["new comment by m: https://github.com/o/r/pull/54#issuecomment-9", "MERGED upstream"])}
        body = reply_watch.report(found)
        self.assertIn("• `o/r#54` `Fix 'x' for @someone, see a/b#3`", body)
        self.assertIn("  • new comment by m: `https://github.com/o/r/pull/54#issuecomment-9`", body)
        self.assertIn("  • MERGED upstream", body)
        self.assertNotIn("](", body)
        outside = re.sub(r"`[^`]*`", "", body)  # nothing a reference could hide in outside a code span
        self.assertNotRegex(outside, r"github\.com|[\w.-]+/[\w.-]+#\d|@\w")

    def test_maintainer_comment_is_reported(self):
        out = changes(BASE, dict(BASE, comments=2, human_last_by="maint2", human_last_url="c2"))
        self.assertEqual(out, ["new comment by maint2: c2"])

    def test_our_own_comment_is_not(self):
        self.assertEqual(changes(BASE, dict(BASE, comments=2, human_last_by="dirtyvanity", human_last_url="c2")), [])

    def test_bot_comment_is_not(self):
        # a bot comment raises the count but leaves the newest human comment where it was
        self.assertEqual(changes(BASE, dict(BASE, comments=5)), [])

    def test_merge_review_and_red_checks(self):
        out = changes(BASE, dict(BASE, state="closed", merged=True, human_reviews=1, review_last="m APPROVED",
                                 review_url="r1", checks_failed=1))
        self.assertEqual(out, ["MERGED upstream", "new review: m APPROVED: r1", "1 check(s) failing"])

    def test_close_without_merge_and_green_is_quiet(self):
        self.assertEqual(changes(BASE, dict(BASE, state="closed")), ["closed without merge"])
        self.assertEqual(changes(dict(BASE, checks_failed=1), dict(BASE)), [])
        self.assertEqual(changes(dict(BASE, checks_failed=1), dict(BASE, checks_failed=2)), [])

    def test_old_state_without_human_fields_is_a_baseline(self):
        old = {"url": "u", "title": "t", "state": "open", "comments": 1, "last_by": "maint", "last_url": "c1",
               "merged": False, "reviews": 2, "review_comments": 0, "checks_failed": 0}
        self.assertEqual(changes(old, dict(BASE, human_reviews=1, review_last="m COMMENTED", review_url="r")), [])

    def test_new_item_reports_what_people_already_did(self):
        self.assertEqual(changes(None, BASE), ["newly watched; last comment is maint's: c1"])
        self.assertEqual(changes(None, dict(BASE, human_last_by="dirtyvanity")), [])
        self.assertEqual(changes(None, dict(BASE, comments=3, human_last_by=None, human_last_url=None)), [])
        self.assertIn("1 check(s) failing", " ".join(changes(None, dict(BASE, human_last_by=None, checks_failed=1))))

    def test_changes_requested_is_flagged(self):
        out = changes(BASE, dict(BASE, human_reviews=1, review_last="m CHANGES_REQUESTED", review_url="r"))
        self.assertEqual(out, ["CHANGES REQUESTED, new review: m CHANGES_REQUESTED: r"])


class Bots(unittest.TestCase):
    def test_bots_are_recognized(self):
        for u in ({"login": "coderabbitai[bot]", "type": "Bot"}, {"login": "copilot-pull-request-reviewer[bot]"},
                  {"login": "azure-pipelines", "type": "Bot"}, {"login": "codecov-commenter", "type": "User"},
                  {"login": "CLAassistant", "type": "User"}):
            self.assertTrue(is_bot(u), u)
            self.assertFalse(human(u), u)

    def test_people_are_not_bots(self):
        self.assertFalse(is_bot({"login": "nohwnd", "type": "User"}))
        self.assertTrue(human({"login": "nohwnd", "type": "User"}))
        self.assertFalse(human({"login": "dirtyvanity", "type": "User"}))


if __name__ == "__main__":
    unittest.main()


class Invites(unittest.TestCase):
    def test_only_open_unassigned_labeled_fresh_issues(self):
        ok = {"state": "open", "assignees": [], "labels": [{"name": "Help Wanted"}], "created_at": "2026-12-08T17:57:40Z"}
        self.assertTrue(is_invite(ok, "2026-12-05T00:00:00Z"))
        for bad in ({**ok, "pull_request": {}}, {**ok, "assignees": [{"login": "x"}]}, {**ok, "state": "closed"},
                    {**ok, "labels": [{"name": "bug"}]}, {**ok, "created_at": "2026-12-01T00:00:00Z"}):
            self.assertFalse(is_invite(bad, "2026-12-05T00:00:00Z"))

    def test_only_unseen_invites_are_new(self):
        merged = [{"repository_url": "https://api.github.com/repos/d/SqlServerDsc"}]
        hit = {"number": 2503, "state": "open", "assignees": [], "created_at": "2099-01-01T00:00:00Z",
               "html_url": "u", "title": "t", "labels": [{"name": "help wanted"}], "user": {"login": "johlju"}}
        old, old_gh = reply_watch.search, reply_watch.gh
        reply_watch.search = lambda q, pages=3: merged
        reply_watch.gh = lambda path: [hit] if path.startswith("repos/d/SqlServerDsc/issues?") else []
        try:
            fresh, keys = reply_watch.invites(set())
            self.assertEqual(list(fresh), ["d/SqlServerDsc#2503"])
            fresh, keys = reply_watch.invites(set(keys))
            self.assertEqual(fresh, {})
            self.assertEqual(keys, ["d/SqlServerDsc#2503"])
        finally:
            reply_watch.search, reply_watch.gh = old, old_gh

    def test_carried_and_young_skip_the_invite_list(self):
        self.assertEqual(carried({"_invites": ["a/b#1"]}), {})
        self.assertEqual(young({"_invites": ["a/b#1"]}), [])
