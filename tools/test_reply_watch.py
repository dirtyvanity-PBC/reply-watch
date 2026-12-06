"""Reply watch picks the right items and reports maintainer activity, not our own."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from reply_watch import carried, changes, items  # noqa: E402

CSV = """date,repo,issue_url,branch,status,notes
2026-12-01,a/b,https://github.com/a/b/issues/1,,watch,"first look"
2026-12-02,a/b,https://github.com/a/b/issues/1,x,opened,"PR https://github.com/a/b/pull/9 opened; see also https://github.com/c/d/pull/5"
2026-12-01,a/b,https://github.com/a/b/issues/2,,opened,"PR https://github.com/a/b/pull/3"
2026-12-03,a/b,https://github.com/a/b/issues/2,,merged,"PR 3 merged"
2026-12-01,a/b,(new issue: not filed yet),,pushed,""
2026-12-01,e/f,https://github.com/e/f/issues/4,,skipped,"https://github.com/e/f/pull/8 already fixes it"
"""

BASE = {"url": "u", "title": "t", "state": "open", "comments": 1, "last_by": "maint", "last_url": "c1",
        "merged": False, "reviews": 0, "review_comments": 0, "checks_failed": 0}


class Items(unittest.TestCase):
    def test_last_row_decides_and_prs_in_notes_join(self):
        w = items(CSV)
        self.assertEqual(w[("a/b", 1)], "issue")
        self.assertEqual(w[("a/b", 9)], "pr?")      # John's PR from the notes; author checked at fetch time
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


class Changes(unittest.TestCase):
    def test_nothing_changed(self):
        self.assertEqual(changes(BASE, dict(BASE)), [])

    def test_maintainer_comment_is_reported(self):
        out = changes(BASE, dict(BASE, comments=2, last_by="maint2", last_url="c2"))
        self.assertTrue(any("maint2" in o and "c2" in o for o in out), out)

    def test_our_own_comment_is_not(self):
        self.assertEqual(changes(BASE, dict(BASE, comments=2, last_by="dirtyvanity", last_url="c2")), [])

    def test_merge_review_and_checks(self):
        out = changes(BASE, dict(BASE, state="closed", merged=True, reviews=1, review_last="m APPROVED",
                                 review_url="r1", review_comments=2, checks_failed=1))
        text = " | ".join(out)
        for want in ("closed", "MERGED", "m APPROVED", "2 new inline", "1 check(s) failing"):
            self.assertIn(want, text)
        self.assertEqual(changes(dict(BASE, checks_failed=1), dict(BASE)), ["checks green again"])

    def test_new_item_reports_only_someone_elses_last_word(self):
        self.assertEqual(changes(None, BASE), ["newly watched; last comment is maint's: c1"])
        self.assertEqual(changes(None, dict(BASE, last_by="dirtyvanity")), [])
        self.assertEqual(changes(None, dict(BASE, comments=0, last_by=None)), [])


if __name__ == "__main__":
    unittest.main()
