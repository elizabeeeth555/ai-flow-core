"""The queue (design 3 #4, T16): one running Issue at a time, `flow:queued` in order, and a cancellation (closing the
Issue) that frees the queue. Several Issues in one in-memory GitHub, driven through the real dispatcher and stages."""
import argparse
import json
import os
import tempfile
from unittest import mock

import test_dispatcher as base
from test_dispatcher import BOT, ISSUE

import common  # noqa: E402
import dispatcher  # noqa: E402
import gh_client  # noqa: E402
import publish  # noqa: E402
import run_stage  # noqa: E402


class Queue(base.Base):
    def setUp(self):
        super().setUp()
        self.gh, self.all_comments, self.queued_at, self.clock = {}, [], {}, 0
        self.woke, self.closed_by_dispatcher = [], []
        fakes = {
            "issue": lambda n: self.gh[n],
            "comments": lambda n: [dict(c) for c in self.all_comments if c["issue"] == n],
            "comment": lambda n, b: self.say(n, b),
            "edit_comment": lambda i, b: self.all_comments[i].update(body=b),
            "bot_comments": lambda n: [c["body"] for c in self.all_comments if c["issue"] == n and c["login"] == BOT],
            "add_label": lambda n, x: self.set(n, self.names(n) + [x]),
            "set_labels": lambda n, xs: self.set(n, xs),
            "remove_label": lambda n, x: self.set(n, [y for y in self.names(n) if y != x]),
            "issues_with": lambda x, state="open": [n for n, i in sorted(self.gh.items())
                                                    if x in self.names(n) and (state == "all" or i["state"] == "open")],
            "queued_since": lambda n: f"{self.queued_at.get(n, 0):04d}",
            "dispatch_stage": lambda w, s, n, stub=None: self.dispatched.append((n, s)),
            "close_issue": lambda n: self.gh[n].update(state="closed"),
            "wake_dispatcher": self.wake,
        }
        for k, v in fakes.items():
            p = mock.patch.object(gh_client, k, v)
            p.start()
            self.addCleanup(p.stop)

    # the fake GitHub
    def say(self, n, body, login=BOT):
        self.all_comments.append({"id": len(self.all_comments), "issue": n, "login": login, "body": body,
                                  "created_at": "2026-01-01T00:00:00Z"})

    def names(self, n):
        return sorted(x["name"] for x in self.gh[n]["labels"])

    def set(self, n, names):
        if "flow:queued" in names and "flow:queued" not in self.names(n):
            self.queued_at[n] = self.clock
        self.gh[n]["labels"] = [{"name": x} for x in sorted(set(names))]

    def wake(self, n):  # the entry workflow: runs the dispatcher on that Issue
        self.woke.append(n)
        dispatcher.dispatch(n, f"{self.repo}/.ai-flow", self.repo, base.NOW)

    # helpers
    def new(self, n, *labels):
        self.gh[n] = {"state": "open", "user": {"login": "o"}, "labels": [], "title": f"t{n}",
                      "body": ISSUE.format(sha=self.sha)}
        self.set(n, labels)

    def drive(self, n):
        return dispatcher.dispatch(n, f"{self.repo}/.ai-flow", self.repo, base.NOW)

    def start(self, n):
        self.new(n, "flow:start")
        return self.drive(n)

    def marker(self, n, **m):
        self.say(n, common.marker(**m))

    def merged(self, n):
        self.marker(n, name="merge", status="done", result="merged", pr=7, head="a" * 40, round=1)

    def running_now(self):
        return [n for n in sorted(self.gh) if "flow:running" in self.names(n)]

    def locks(self, n):
        return len(common.parse_locks([c for c in self.all_comments if c["issue"] == n]))

    def stage_args(self, n, stage="implement"):
        art = tempfile.mkdtemp()
        common.write_json(f"{art}/meta.json", {"issue": n, "stage": stage, "round": 1})
        common.write_json(f"{art}/result.json", {"status": "ok"})
        return argparse.Namespace(stage=stage, issue=n, config=f"{self.repo}/.ai-flow", artifacts=art)

    # ------------------------------------------------------------ T16
    def test_t16_two_issues_run_one_at_a_time_in_order(self):
        self.assertEqual(self.start(1), "dispatch:implement:1")
        self.assertEqual(self.start(2), "queued")
        self.assertEqual((self.running_now(), self.names(2), self.locks(2)), ([1], ["flow:queued"], 0))
        self.assertEqual(self.dispatched, [(1, "implement")])
        self.merged(1)
        self.assertEqual(self.drive(1), "done")  # the run that finishes #1 starts #2, in the same run
        self.assertEqual((self.gh[1]["state"], self.names(1)), ("closed", ["flow:done"]))
        self.assertEqual((self.running_now(), self.locks(2)), ([2], 1))
        self.assertEqual(self.dispatched, [(1, "implement"), (2, "implement")])
        self.merged(2)
        self.assertEqual(self.drive(2), "done")
        self.assertEqual((self.running_now(), self.names(2)), ([], ["flow:done"]))
        self.assertEqual(self.dispatched, [(1, "implement"), (2, "implement")])  # nothing left to start

    def test_queue_order_is_queue_time_then_number(self):
        self.start(1)
        for n, at in ((5, 2), (3, 3), (4, 2)):  # #5 and #4 were queued together, #3 later
            self.clock = at
            self.start(n)
        self.assertEqual([self.names(n) for n in (3, 4, 5)], [["flow:queued"]] * 3)
        order = []
        for n in (1, 4, 5, 3):
            self.merged(n)
            self.drive(n)
            order.append(self.running_now())
        self.assertEqual(order, [[4], [5], [3], []])

    def test_a_stop_frees_the_queue_in_the_same_run(self):
        self.start(1)
        self.start(2)
        self.marker(1, name="implement", status="failed", result="quota", round=1)
        self.assertEqual(self.drive(1), "stop:quota")
        self.assertEqual((self.names(1), self.running_now()), (["needs-human"], [2]))

    def test_a_failed_run_still_frees_the_queue(self):
        self.start(1)
        self.start(2)
        with mock.patch.object(dispatcher.Dispatcher, "advance", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.drive(1)
        self.assertEqual(self.names(1), ["needs-human"])
        self.assertEqual(self.running_now(), [2])

    def test_an_issue_that_cannot_start_does_not_block_the_ones_behind_it(self):
        self.start(1)
        self.clock = 1
        self.start(2)
        self.clock = 2
        self.start(3)
        self.gh[2]["body"] = self.gh[2]["body"].replace("## 完了条件\n1. x\n", "")  # broken while it waited
        self.merged(1)
        self.drive(1)
        self.assertEqual((self.names(2), self.running_now()), (["needs-human"], [3]))

    def test_needs_human_and_closed_queued_issues_are_not_in_the_queue(self):
        self.start(1)
        self.clock = 1
        self.start(2)
        self.clock = 2
        self.start(3)
        self.gh[2]["state"] = "closed"  # cancelled while it waited: never started, the label is left alone
        self.merged(1)
        self.drive(1)
        self.assertEqual((self.running_now(), self.locks(2), self.names(2)), ([3], 0, ["flow:queued"]))
        self.new(4, "needs-human")  # a stopped Issue neither runs nor holds the queue
        self.merged(3)
        self.drive(3)
        self.assertEqual(self.running_now(), [])

    # ------------------------------------------------------------ cancellation (design 7.2)
    def test_cancelling_the_running_issue_starts_the_next_after_the_cleanup(self):
        self.start(1)
        self.start(2)
        self.gh[1]["state"] = "closed"  # the agent job is not stopped by the close
        self.assertEqual(self.drive(2), "queued")  # a closed Issue with `flow:running` still counts as running
        self.assertEqual((self.running_now(), self.locks(2)), ([1], 0))
        self.assertEqual(self.drive(1), "closed")  # the cleanup removes the label ... and the queue goes on
        self.assertEqual((self.names(1), self.running_now(), self.locks(2)), ([], [2], 1))
        self.assertEqual(self.dispatched, [(1, "implement"), (2, "implement")])

    def test_closed_before_the_stage_starts_the_queue_keeps_going(self):
        self.start(1)
        self.start(2)
        self.gh[1]["state"] = "closed"
        before = len([c for c in self.all_comments if c["issue"] == 1])
        self.assertEqual(publish.publish(self.stage_args(1)), 0)
        self.assertEqual(len([c for c in self.all_comments if c["issue"] == 1]), before)  # nothing written
        self.assertEqual((self.names(1), self.running_now(), self.woke), ([], [2], [1]))
        self.assertEqual(self.dispatched, [(1, "implement"), (2, "implement")])

    def test_cancelling_with_nothing_queued_just_frees_the_label(self):
        self.start(1)
        self.gh[1]["state"] = "closed"
        self.assertEqual(publish.publish(self.stage_args(1)), 0)
        self.assertEqual((self.names(1), self.running_now()), ([], []))
        self.start(2)  # the next Issue is not held back
        self.assertEqual(self.running_now(), [2])

    def test_prepare_does_not_run_a_closed_issue(self):
        self.start(1)
        self.gh[1]["state"] = "closed"
        os.makedirs(f"{self.repo}/.ai-flow/agents")
        common.write_json(f"{self.repo}/.ai-flow/agents/claude-code.yml", {})
        run = tempfile.mkdtemp()
        args = argparse.Namespace(stage="implement", issue=1, config=f"{self.repo}/.ai-flow", run_dir=run,
                                  workdir=self.repo, config_repo=self.repo)
        with mock.patch.object(run_stage, "output") as out:
            run_stage.prepare(args)
        result = json.load(open(f"{run}/out/result.json"))
        self.assertEqual((result["status"], out.call_args.kwargs["proceed"]), ("issue_closed", "false"))
        self.assertEqual(self.dispatched, [(1, "implement")])

    def test_a_bot_comment_is_enough_for_the_closed_stage_to_stay_silent(self):
        # the dispatcher run on a closed Issue only drops labels; it posts nothing either
        self.start(1)
        self.gh[1]["state"] = "closed"
        before = len([c for c in self.all_comments if c["issue"] == 1])
        self.drive(1)
        self.assertEqual(len([c for c in self.all_comments if c["issue"] == 1]), before)
