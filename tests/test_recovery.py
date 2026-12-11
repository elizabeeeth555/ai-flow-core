"""Issue #7: the ways out of the usual stopping places, end to end through the real dispatcher (in-memory GitHub).
Each test names the stopping place and the way out: `flow:resume`, the next wake-up, or the clean-up run."""
import datetime
from unittest import mock

import test_dispatcher as base
import test_queue
from test_dispatcher import HEAD, NOW

import common  # noqa: E402
import dispatcher  # noqa: E402
import gh_client  # noqa: E402


class SingleIssue(base.Base):
    def setUp(self):
        super().setUp()
        self.closed = []

        def close(n):
            self.closed.append(n)
            self.issue["state"] = "closed"
        p = mock.patch.object(gh_client, "close_issue", close)
        p.start()
        self.addCleanup(p.stop)

    def stopped(self, *markers):
        self.locked({"name": "implement", "status": "started", "round": 1}, *markers)
        self.labels("needs-human")

    def resume(self):
        self.labels(*self.names(), "flow:resume")
        return self.go()


class NeedsHuman(SingleIssue):
    def test_every_stop_reason_can_be_resumed(self):
        """Stops that come from a stage result (limit, quota, error, workflow_failed, ...): resume starts over."""
        for result in ("limit", "quota", "error", "workflow_failed", "dispatch_failed", "scope", "empty_diff"):
            self.comments, self.dispatched = [], []
            self.stopped({"name": "fix", "status": "started", "round": 2},
                         {"name": "fix", "status": "failed", "result": result})
            self.assertEqual(self.resume(), "dispatch:implement:1", result)
            self.assertEqual((self.names(), self.dispatched), (["flow:running"], ["implement"]), result)

    def test_round_limit_resume_gets_a_fresh_budget(self):
        self.stopped({"name": "implement", "status": "done", "result": "test_fail"},
                     {"name": "fix", "status": "started", "round": 2},
                     {"name": "fix", "status": "done", "result": "test_fail"},
                     {"name": "fix", "status": "started", "round": 3},
                     {"name": "fix", "status": "done", "result": "test_fail"})
        self.assertEqual(self.go(), "idle")  # a stopped Issue stays stopped until a person acts
        self.assertEqual(self.resume(), "dispatch:implement:1")

    def test_stopped_without_lock_resumes_through_the_gate(self):
        self.labels("needs-human")
        self.assertEqual(self.resume(), "dispatch:implement:1")

    def test_stopped_without_lock_and_a_broken_body_stops_again(self):
        self.issue["body"] = "nothing"
        self.labels("needs-human")
        self.assertEqual(self.resume(), "stop:issue_gate")
        self.assertEqual(self.names(), ["needs-human"])


class MergedPr(SingleIssue):
    """A PR that is already merged must never lead back to a new implementation (the known risk of Issue #7)."""

    def merged_pr(self):
        self.pr.update(merged=True, state="closed")

    def test_resume_with_a_merged_pr_completes_instead_of_reimplementing(self):
        self.merged_pr()
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD},
                     {"name": "merge", "status": "failed", "result": "workflow_failed"})
        self.assertEqual(self.resume(), "done")
        self.assertEqual((self.closed, self.names(), self.dispatched), ([1], ["flow:done"], []))
        self.assertEqual(self.go(), "closed")  # a second wake-up changes nothing

    def test_resume_with_a_merged_pr_after_fix_rounds_uses_the_last_pr(self):
        self.merged_pr()
        self.stopped({"name": "implement", "status": "done", "result": "test_fail"},
                     {"name": "fix", "status": "started", "round": 2},
                     {"name": "fix", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.assertEqual(self.resume(), "done")
        self.assertEqual(self.dispatched, [])

    def test_resume_with_a_merged_pr_does_not_wait_for_the_queue(self):
        self.merged_pr()
        self.running = [9]
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.assertEqual(self.resume(), "done")

    def test_queued_with_lock_and_merged_pr_completes(self):
        """A resume that waited behind another Issue, and the PR was merged meanwhile."""
        self.merged_pr()
        self.running = [9]
        self.locked({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.labels("flow:queued")
        self.assertEqual(self.go(), "done")

    def test_a_merged_pr_of_somebody_else_is_not_ours(self):
        self.pr.update(merged=True, state="closed", user={"login": "someone"})
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.assertEqual(self.resume(), "dispatch:implement:1")

    def test_a_closed_unmerged_pr_still_means_a_new_implementation(self):
        self.pr.update(merged=False, state="closed")
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.assertEqual(self.resume(), "dispatch:implement:1")


class RunningResidue(SingleIssue):
    """`flow:running` that no stage will ever finish (the job died before its clean-up)."""

    def test_wait_then_stall_then_resume(self):
        self.locked({"name": "implement", "status": "started", "round": 1})
        self.assertEqual(self.go(NOW + datetime.timedelta(hours=1)), "wait")
        self.assertEqual(self.go(NOW + datetime.timedelta(hours=9)), "stop:stalled")
        self.assertEqual(self.names(), ["needs-human"])
        self.assertEqual(self.resume(), "dispatch:implement:1")

    def test_a_stalled_review_resumes_into_review_when_the_pr_is_open(self):
        self.pr["head"]["sha"] = self.sha
        self.locked({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": self.sha},
                    {"name": "review", "status": "started", "round": 1})
        self.assertEqual(self.go(NOW + datetime.timedelta(hours=9)), "stop:stalled")
        self.assertEqual(self.resume(), "dispatch:review:1")

    def test_running_without_any_marker_stops_instead_of_hanging(self):
        self.locked()
        self.assertEqual(self.go(), "stop:inconsistent")
        self.assertEqual(self.resume(), "dispatch:implement:1")

    def test_resume_while_the_stage_still_runs_changes_nothing(self):
        self.locked({"name": "implement", "status": "started", "round": 1})
        self.stage_runs = [{"status": "in_progress", "display_title": "ai-flow-stage implement #1"}]
        self.assertEqual(self.resume(), "resume_busy")
        self.assertEqual((self.names(), self.dispatched), (["flow:running"], []))


class QueueStall(test_queue.Queue):
    def test_a_stalled_running_issue_gives_the_turn_to_the_next_when_woken(self):
        self.start(1)
        self.start(2)
        self.assertEqual(self.drive(1), "wait")  # inside the stall window
        later = base.NOW + datetime.timedelta(hours=9)
        self.assertEqual(dispatcher.dispatch(1, f"{self.repo}/.ai-flow", self.repo, later), "stop:stalled")
        self.assertEqual((self.names(1), self.running_now()), (["needs-human"], [2]))

    def test_resuming_behind_a_busy_queue_waits_and_is_started_when_the_turn_frees(self):
        self.start(1)
        self.new(2, "needs-human", "flow:resume")
        self.assertEqual(self.drive(2), "queued")
        self.assertEqual(self.names(2), ["flow:queued"])
        self.merged(1)
        self.assertEqual(self.drive(1), "done")
        self.assertEqual((self.running_now(), self.dispatched[-1]), ([2], (2, "implement")))
