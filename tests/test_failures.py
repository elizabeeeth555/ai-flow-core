"""Failure injection: GitHub errors must not replace a decided reason, duplicate a post, or mark finished work."""
import json
import subprocess
import unittest
from unittest import mock

import test_dispatcher as base
import test_review_merge as flows
from test_dispatcher import BOT, FLOW

import common  # noqa: E402
import dispatcher  # noqa: E402
import gh_client  # noqa: E402
import merge  # noqa: E402

BOOM = gh_client.GhError("HTTP 503", transient=True)


def failing(real, times, when=lambda *a: True):
    """`real`, except that the first `times` matching calls raise (None: all of them)."""
    left = [times]

    def call(*args):
        if when(*args) and left[0] != 0:
            if left[0] is not None:
                left[0] -= 1
            raise BOOM
        return real(*args)
    return call


class StageFixture(flows.Stage):
    """The helpers of flows.Stage without running its tests a second time."""


for name in [n for n in dir(flows.Stage) if n.startswith("test_")]:
    setattr(StageFixture, name, None)


class GoPendingStop(StageFixture):
    def prepare(self):
        self.assertEqual(self.run_merge(), "go_pending")

    def check(self, name, times, when=lambda *a: True):
        self.prepare()
        with mock.patch.object(gh_client, name, failing(getattr(gh_client, name), times, when)):
            try:
                self.go()
            except gh_client.GhError:
                pass
        self.assertNotIn("error", self.reasons())

    def stop_comment(self, n, body):
        return body.startswith("<!-- ai-flow:stop")

    def status_comment(self, n, body):
        return body.startswith(dispatcher.STATUS_HEAD)

    def test_label_fails_once(self):
        self.check("set_labels", 1)
        self.assertEqual((self.names(), self.reasons()), (["needs-human"], ["go_pending"]))
        self.assertIn("HTTP 503", next(c["body"] for c in self.comments if c["body"].startswith(dispatcher.STATUS_HEAD)))

    def test_label_keeps_failing(self):
        self.check("set_labels", None)
        self.assertEqual((self.names(), self.reasons()), (["flow:running"], ["go_pending"]))

    def test_stop_comment_fails_once(self):
        self.check("comment", 1, self.stop_comment)
        self.assertEqual((self.names(), self.reasons()), (["needs-human"], ["go_pending"]))
        self.assertIn("dispatcher failed", next(c["body"] for c in self.comments
                                                if c["body"].startswith("<!-- ai-flow:stop")))

    def test_stop_comment_keeps_failing(self):
        self.check("comment", None, self.stop_comment)
        self.assertEqual((self.names(), self.reasons()), (["flow:running"], []))

    def test_status_comment_failure_is_only_a_warning(self):
        self.prepare()  # the status comment exists already, so the stop edits it
        with mock.patch.object(gh_client, "edit_comment", side_effect=BOOM):
            self.assertEqual(self.go(), "stop:go_pending")
        self.assertEqual((self.names(), self.reasons()), (["needs-human"], ["go_pending"]))

    def test_other_labels_survive_the_replacement(self):
        self.prepare()
        self.issue["labels"].append({"name": "bug"})
        self.go()
        self.assertEqual(self.names(), ["bug", "needs-human"])


class MergedAftermath(StageFixture):
    def test_marker_failure_does_not_fail_the_stage(self):
        merged = lambda n, b: "result=merged" in b
        with mock.patch.object(gh_client, "comment", failing(gh_client.comment, None, merged)):
            self.comments, self.pr_comments = [], []
            self.reviewed()
            self.to_review(self.done("review", "ok"))
            self.go()
            with mock.patch.object(merge, "evaluate", self.evaluate_on_main):
                self.assertEqual(merge.stage(1, {**FLOW, "auto_merge": True}, self.repo), 0)
        self.assertEqual(len(self.merged), 1)
        # the dispatcher finds the merge on the PR, with or without the cleanup job's workflow_failed
        self.pr.update(merged=True, state="closed")
        for cleanup in (False, True):
            if cleanup:
                self.post(common.marker(name="merge", status="failed", result="workflow_failed"))
                self.labels("flow:running")
            with mock.patch.object(dispatcher.Dispatcher, "locked_flow", lambda s, lock: {**FLOW, "auto_merge": True}):
                self.assertEqual(self.go(), "done")
            self.assertEqual((self.names(), self.reasons()), (["flow:done"], []))

    def test_done_label_failure_after_close(self):
        self.assertEqual(self.run_merge(auto=True), "merged")
        with mock.patch.object(gh_client, "set_labels", side_effect=BOOM):
            with self.assertRaises(gh_client.GhError):
                self.go()
        self.assertEqual((self.closed, self.names(), self.reasons()), ([1], ["flow:running"], []))


class NothingWritten(base.Base):
    def snapshot(self):
        return json.dumps([self.comments, self.issue["labels"]])

    def check(self, name):
        before = self.snapshot()
        with mock.patch.object(gh_client, name, side_effect=BOOM):
            with self.assertRaises(gh_client.GhError):
                self.go()
        self.assertEqual(self.snapshot(), before)

    def test_read_failure_on_a_stopped_or_running_issue(self):
        for labels in (["needs-human"], ["flow:done"], ["flow:running"]):
            self.comments = []
            self.locked({"name": "implement", "status": "started", "round": 1})
            self.labels(*labels)
            self.check("issue")
            self.check("comments")

    def test_write_failure_on_a_stopped_issue(self):
        for label in ("needs-human", "flow:done"):
            self.comments = []
            self.locked()
            self.labels(label, "flow:resume")
            self.check("set_labels")  # resume: the first write is the label normalization

    def test_running_stage_with_a_failing_status_comment(self):
        self.labels("flow:start")
        with mock.patch.object(gh_client, "comment", failing(gh_client.comment, None,
                               lambda n, b: b.startswith(dispatcher.STATUS_HEAD))):
            self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertEqual((self.names(), self.reasons()), (["flow:running"], []))


class Client(unittest.TestCase):
    """gh_client itself, with `gh` replaced."""

    def setUp(self):
        self.calls, self.stored = [], []
        for p in (mock.patch.object(gh_client.time, "sleep"), mock.patch.dict("os.environ", {"GITHUB_REPOSITORY": "o/r"})):
            p.start()
            self.addCleanup(p.stop)

    def gh(self, answer):
        def run(args, **kw):
            self.assertIn("timeout", kw)
            self.calls.append(args[1:])
            code, out, err = answer(args[1:], kw.get("input"))
            return subprocess.CompletedProcess(args, code, out, err)
        p = mock.patch.object(subprocess, "run", run)
        p.start()
        self.addCleanup(p.stop)

    def posts(self):
        return sum(1 for a in self.calls if "POST" in a)

    def server(self, apply_post, fail_posts):
        left = [fail_posts]

        def answer(args, stdin):
            if "POST" not in args:
                return 0, "".join(json.dumps(b) + "\n" for b in self.stored), ""
            if left[0]:
                left[0] -= 1
                if apply_post:
                    self.stored.append(json.loads(stdin)["body"])
                return 1, "", "gh: Service Unavailable (HTTP 503)"
            self.stored.append(json.loads(stdin)["body"])
            return 0, "", ""
        self.gh(answer)

    def test_comment_that_arrived_is_not_posted_again(self):
        self.server(apply_post=True, fail_posts=1)
        gh_client.comment(1, "same text")
        self.assertEqual((self.posts(), len(self.stored)), (1, 1))

    def test_lost_comment_is_posted_again(self):
        self.stored.append("same text")  # an older comment with the same words must not count
        self.server(apply_post=False, fail_posts=1)
        gh_client.comment(1, "same text")
        self.assertEqual((self.posts(), len(self.stored)), (2, 2))
        self.assertEqual(common.strip_post_tag(self.stored[-1]), "same text")

    def test_retries_are_per_operation_and_only_for_transient_errors(self):
        status = ["HTTP 503"]
        self.gh(lambda a, s: (1, "", status[0]))
        for call, want in ((lambda: gh_client.issue(1), 4), (lambda: gh_client.set_labels(1, []), 4),
                           (lambda: gh_client.close_issue(1), 4), (lambda: gh_client.edit_comment(1, "x"), 4),
                           (lambda: gh_client._gh(["x"]), 1)):
            self.calls = []
            with self.assertRaises(gh_client.GhError):
                call()
            self.assertEqual(len(self.calls), want)
        status[0], self.calls = "gh: Not Found (HTTP 404)", []
        with self.assertRaises(gh_client.GhError):
            gh_client.issue(1)
        self.assertEqual(len(self.calls), 1)

    def test_timeout_is_transient(self):
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 30)) as run:
            with self.assertRaises(gh_client.GhError) as caught:
                gh_client.issue(1)
        self.assertEqual((run.call_count, caught.exception.transient), (4, True))

    def test_dispatch_is_sent_once_and_read_back(self):
        runs = [{"event": "workflow_dispatch", "created_at": "9999", "display_title": "ai-flow-stage merge #1"}]
        self.gh(lambda a, s: (1, "", "HTTP 502") if a[0] == "workflow" else (0, json.dumps({"workflow_runs": runs}), ""))
        gh_client.dispatch_stage("w.yml", "merge", 1)
        self.assertEqual(sum(a[0] == "workflow" for a in self.calls), 1)
        runs.clear()
        self.calls = []
        with self.assertRaises(gh_client.GhError):
            gh_client.dispatch_stage("w.yml", "merge", 1)
        self.assertEqual(sum(a[0] == "workflow" for a in self.calls), 1)

    def test_merge_is_sent_once_and_read_back(self):
        state = {"merged": True, "head": {"sha": "h"}}
        self.gh(lambda a, s: (1, "", "HTTP 503") if a[0] == "pr" else (0, json.dumps(state), ""))
        gh_client.merge_pr(7, "h")
        state["merged"] = False
        with self.assertRaises(gh_client.GhError):
            gh_client.merge_pr(7, "h")
        self.assertEqual(sum(a[0] == "pr" for a in self.calls), 2)

    def test_pr_creation_is_read_back(self):
        self.gh(lambda a, s: (1, "", "HTTP 503") if a[:2] == ["pr", "create"] else
                (0, '[{"number": 9}]' if "pulls?" in a[1] else "", ""))
        self.assertEqual(gh_client.create_pr("ai/issue-1", "t", "b"), 9)
        self.assertEqual(sum(a[:2] == ["pr", "create"] for a in self.calls), 1)


if __name__ == "__main__":
    unittest.main()
