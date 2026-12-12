"""The two definitions that used to be spelled out in many places: the work branch name and "this PR is merged".
These tests pin the conditions each caller relied on, so that sharing the code did not change any of them."""
import re
import unittest

import test_dispatcher as base
from test_dispatcher import BOT, HEAD

import common  # noqa: E402


def pr(**kw):
    return {"merged": True, "state": "closed", "user": {"login": BOT}, "head": {"ref": "ai/issue-1", "sha": HEAD}, **kw}


class BranchName(unittest.TestCase):
    def test_name_is_ai_issue_number(self):
        self.assertEqual(common.branch_name(12), "ai/issue-12")
        self.assertEqual(common.branch_name("12"), "ai/issue-12")  # publish passes the number from the meta file

    def test_only_exact_work_branches_match(self):
        self.assertTrue(common.is_work_branch("ai/issue-1"))
        self.assertTrue(common.is_work_branch(common.branch_name(345)))
        for name in ("main", "ai/issue-1x", "ai/issue-", "ai/issue-1-r2", "feature/ai/issue-1", "ai/issue-1\n", ""):
            self.assertFalse(common.is_work_branch(name), name)

    def test_no_script_spells_the_name_out(self):
        import glob
        import os
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
        for path in glob.glob(os.path.join(root, "*.py")):
            if path.endswith("common.py"):
                continue
            with open(path, encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    code = line.split("#")[0]
                    if re.search(r"""["']ai/issue-""", code) or re.search(r"f[\"']ai/issue", code):
                        self.fail(f"{os.path.basename(path)}:{n} spells out the branch name: {line.strip()}")


class PrMerged(unittest.TestCase):
    def test_not_merged_is_never_merged(self):
        self.assertFalse(common.pr_merged(pr(merged=False)))
        self.assertFalse(common.pr_merged({"state": "open"}))  # `merged` absent
        self.assertFalse(common.pr_merged(pr(merged=False), head=HEAD, author=BOT, branch="ai/issue-1"))

    def test_without_conditions_merged_is_enough(self):
        self.assertTrue(common.pr_merged(pr()))

    def test_head_condition(self):  # merge_pr read-back and merged_without_marker
        self.assertTrue(common.pr_merged(pr(), head=HEAD))
        self.assertFalse(common.pr_merged(pr(head={"ref": "ai/issue-1", "sha": "other"}), head=HEAD))

    def test_author_and_branch_conditions(self):  # merged_by_hand
        self.assertTrue(common.pr_merged(pr(), author=BOT, branch="ai/issue-1"))
        self.assertFalse(common.pr_merged(pr(user={"login": "someone"}), author=BOT, branch="ai/issue-1"))
        self.assertFalse(common.pr_merged(pr(head={"ref": "other", "sha": HEAD}), author=BOT, branch="ai/issue-1"))
        self.assertFalse(common.pr_merged(pr(head={"ref": "ai/issue-2", "sha": HEAD}), author=BOT, branch="ai/issue-1"))

    def test_merged_by_hand_does_not_look_at_the_head(self):
        """A person may have pushed to the PR before merging: the head is not the one the stage saw, still ours."""
        self.assertTrue(common.pr_merged(pr(head={"ref": "ai/issue-1", "sha": "pushed-later"}), author=BOT, branch="ai/issue-1"))

    def test_merged_without_marker_does_not_look_at_author_or_branch(self):
        """The merge stage's own PR number comes from our marker, and the head is what pins it."""
        self.assertTrue(common.pr_merged(pr(user={"login": "x"}, head={"ref": "z", "sha": HEAD}), head=HEAD))


if __name__ == "__main__":
    unittest.main()
