"""Issue gate, CI judgement and dispatcher transitions against an in-memory GitHub."""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import dispatcher  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402
import run_agent  # noqa: E402

BOT = gh_client.BOT
NOW = datetime.datetime(2026, 1, 1, 1, 0, tzinfo=datetime.timezone.utc)
ISSUE = """## 目的
x

## 作業範囲
- `calc.py`

## 仕様IDと固定参照
- 仕様ID：CALC-001
- SPEC：`docs/SPEC.md` @ `{sha}`

## 完了条件
1. x

## 対象外
- x
"""
FLOW = {"central": {"sha": "c0"}, "forbidden_paths": [".github/*"], "spec_paths": ["docs/SPEC.md"],
        "token_expires_on": None, "token_min_days_left": 14, "auto_merge": False,
        "ci": {"workflow": "ci.yml", "context": "ci-status", "version": 2}}
HEAD = "a" * 40


def sh(*args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        os.makedirs(f"{self.repo}/docs")
        os.makedirs(f"{self.repo}/.ai-flow/config")
        os.makedirs(f"{self.repo}/.ai-flow/roles")
        open(f"{self.repo}/docs/SPEC.md", "w").write("## CALC-001 x\n\ntext\n")
        common.write_json(f"{self.repo}/.ai-flow/config/flow.yml", FLOW)
        for role in ("implement", "fix", "review"):
            common.write_json(f"{self.repo}/.ai-flow/roles/{role}.yml", {"model_tier": "standard"})
        sh("git", "init", "-q", "-b", "main", cwd=self.repo)
        sh("git", "add", "-A", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "i", cwd=self.repo)
        self.sha = sh("git", "rev-parse", "HEAD", cwd=self.repo)
        self.issue = {"state": "open", "user": {"login": "o"}, "labels": [], "body": ISSUE.format(sha=self.sha)}
        self.comments, self.dispatched, self.running, self.stubs = [], [], [], []
        self.stage_runs, self.ci_runs, self.statuses = [], [], []
        self.definition = "env:\n  AI_FLOW_CI_VERSION: 2\n"
        self.pr = {"state": "open", "user": {"login": BOT}, "head": {"ref": "ai/issue-1", "sha": HEAD}}
        fakes = {
            "issue": lambda n: self.issue,
            "comments": lambda n: [dict(c) for c in self.comments],
            "comment": lambda n, b: self.post(b),
            "edit_comment": lambda i, b: self.comments[i].update(body=b),
            "add_label": lambda n, x: self.issue["labels"].append({"name": x}),
            "set_labels": lambda n, xs: self.issue.update(labels=[{"name": x} for x in xs]),
            "bot_comments": lambda n: [c["body"] for c in self.comments if c["login"] == BOT],
            "remove_label": lambda n, x: self.issue["labels"].remove({"name": x}),
            "issues_with": lambda x, state="open": self.running if x == "flow:running" else [],
            "dispatch_stage": lambda w, s, n, stub=None: (self.dispatched.append(s), self.stubs.append(stub)),
            "workflow_runs": lambda w, q="": self.ci_runs if w == "ci.yml" else self.stage_runs,
            "statuses": lambda s: self.statuses,
            "pr": lambda n: self.pr,
            "file_at": lambda p, r: self.definition,
        }
        patches = [mock.patch.object(gh_client, k, v) for k, v in fakes.items()]
        patches.append(mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "o/r"}))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def post(self, body, login=BOT):
        self.comments.append({"id": len(self.comments), "login": login, "body": body,
                              "created_at": "2026-01-01T00:00:00Z"})

    def labels(self, *names):
        self.issue["labels"] = [{"name": n} for n in names]

    def names(self):
        return sorted(x["name"] for x in self.issue["labels"])

    def go(self, now=NOW):
        return dispatcher.dispatch(1, f"{self.repo}/.ai-flow", self.repo, now)

    def locked(self, *markers):
        body = common.normalize_body(self.issue["body"])
        self.post(common.lock_marker(self.sha, common.sha256(body), common.core_sha256(body), self.sha))
        for m in markers:
            self.post(common.marker(**m))
        self.labels("flow:running")

    def reasons(self):
        return [c["body"].split("reason=")[1].split(" ")[0] for c in self.comments
                if c["body"].startswith("<!-- ai-flow:stop")]


class Gate(Base):
    def check(self, **change):
        return gates.issue_gate({**self.issue, **change}, FLOW, self.repo, "o")[0]

    def test_pass_and_failures(self):
        self.assertEqual(self.check(), [])
        body = self.issue["body"]
        self.assertIn("完了条件", self.check(body=body.replace("## 完了条件\n1. x\n", ""))[0])
        self.assertIn("forbidden", self.check(body=body.replace("`calc.py`", "`.github/x.yml`"))[0])
        self.assertIn("not on main", self.check(body=body.replace(self.sha, "b" * 40))[0])
        self.assertIn("spec id", self.check(body=body.replace("CALC-001", "CALC-999"))[0])
        self.assertIn("author", self.check(user={"login": "x"})[0])

    def test_commit_off_main_is_rejected(self):
        sh("git", "checkout", "-qb", "side", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "s", "--allow-empty",
           cwd=self.repo)
        side = sh("git", "rev-parse", "HEAD", cwd=self.repo)
        issue = {**self.issue, "body": self.issue["body"].replace(self.sha, side)}
        self.assertIn("not on main", gates.issue_gate(issue, FLOW, self.repo, "o", "main")[0][0])

    def test_lock_comparison(self):
        info = gates.issue_gate(self.issue, FLOW, self.repo, "o")[1]
        lock = {"issue-sha256": info["issue_sha256"], "core-sha256": info["core_sha256"], "spec-sha": self.sha}
        self.assertEqual(gates.lock_mismatches(lock, info), [])
        self.assertEqual(len(gates.lock_mismatches({**lock, "spec-sha": "0"}, info)), 1)

    def test_auto_merge_default(self):
        self.assertFalse(common.auto_merge({}))
        with self.assertRaises(ValueError):
            common.auto_merge({"auto_merge": "false"})

    def test_cannot_fix_needs_a_reason(self):
        schema = json.load(open(f"{ROOT}/schemas/result-fix.schema.json"))
        block = lambda d: "```json\n" + json.dumps({"summary": "s", "spec_status_updated": False, **d}) + "\n```"
        self.assertEqual(run_agent.extract_payload(block({"outcome": "cannot_fix"}), schema)[1], "schema")
        self.assertEqual(run_agent.extract_payload(block({"outcome": "maybe"}), schema)[1], "schema")
        self.assertIsNone(run_agent.extract_payload(block({"outcome": "cannot_fix", "reason": "r"}), schema)[1])


class Transitions(Base):
    def test_start(self):
        self.labels("flow:start")
        self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertEqual(self.names(), ["flow:running"])
        self.assertEqual(self.dispatched, ["implement"])
        self.assertEqual(len(common.parse_locks(self.comments)), 1)

    def test_stub_is_fixed_at_the_first_stage_and_inherited(self):
        with mock.patch.dict(os.environ, {"AI_FLOW_STUB": "fail-loop"}):
            self.labels("flow:start")
            self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertIn("stub=fail-loop", self.comments[-1]["body"].split("\n")[0])
        self.post(common.marker(name="implement", status="done", result="test_fail"))
        with mock.patch.dict(os.environ, {"AI_FLOW_STUB": "scope"}):  # a later input cannot change it
            self.assertEqual(self.go(), "dispatch:fix:2")
        self.assertEqual(self.stubs, ["fail-loop", "fail-loop"])

    def test_stub_is_never_taken_from_the_issue_or_unknown_names(self):
        self.issue["body"] += "\nagent_stub=scope stub=scope\n"
        self.labels("flow:start", "stub:scope")
        self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertEqual(self.stubs, [None])
        self.comments, self.dispatched, self.stubs = [], [], []
        self.labels("flow:start")
        with mock.patch.dict(os.environ, {"AI_FLOW_STUB": "../../bin/sh"}):
            self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertEqual(self.stubs, [None])

    def test_gate_failure_stops_without_lock(self):
        self.issue["body"] = self.issue["body"].replace("## 完了条件\n1. x\n", "")
        self.labels("flow:start")
        self.assertEqual(self.go(), "stop:issue_gate")
        self.assertEqual(self.names(), ["needs-human"])
        self.assertEqual((self.dispatched, common.parse_locks(self.comments)), ([], []))
        self.assertEqual(self.go(), "idle")

    def test_queued_behind_another(self):
        self.running = [9]
        self.labels("flow:start")
        self.assertEqual(self.go(), "queued")
        self.assertEqual(self.names(), ["flow:queued"])

    def test_untouched_issue(self):
        self.assertEqual(self.go(), "ignore")
        self.assertEqual(self.comments, [])

    def test_failed_rounds_are_consumed(self):
        self.locked({"name": "implement", "status": "started", "round": 1},
                    {"name": "implement", "status": "done", "result": "test_fail"},
                    {"name": "fix", "status": "started", "round": 2},
                    {"name": "fix", "status": "failed", "result": "empty_diff"},
                    {"name": "fix", "status": "started", "round": 3},
                    {"name": "fix", "status": "done", "result": "test_fail"})
        self.assertEqual(self.go(), "stop:test_fail")
        self.assertEqual(self.dispatched, [])

    def test_test_fail_starts_fix(self):
        self.locked({"name": "implement", "status": "started", "round": 1},
                    {"name": "implement", "status": "done", "result": "test_fail"})
        self.assertEqual(self.go(), "dispatch:fix:2")
        self.assertEqual(self.go(), "wait")  # idempotent: the started marker is now last
        self.assertEqual(self.dispatched, ["fix"])

    def test_stop_results(self):
        for status, result, want in (("done", "cannot_fix", "cannot_fix"), ("failed", "empty_diff", "empty_diff"),
                                     ("failed", "quota", "quota"), ("failed", "issue_closed", "error"),
                                     ("done", "surprise", "error")):
            self.comments = []
            self.locked({"name": "implement", "status": "started", "round": 1},
                        {"name": "implement", "status": status, "result": result})
            self.assertEqual(self.go(), f"stop:{want}", result)
        self.assertEqual(self.dispatched, [])

    def test_stall(self):
        self.locked({"name": "implement", "status": "started", "round": 1})
        self.assertEqual(self.go(), "wait")
        self.stage_runs = [{"status": "in_progress", "display_title": "ai-flow-stage implement #1"}]
        self.assertEqual(self.go(NOW + datetime.timedelta(hours=9)), "wait")
        self.stage_runs = []
        self.assertEqual(self.go(NOW + datetime.timedelta(hours=9)), "stop:stalled")

    def test_inconsistent_and_hash(self):
        self.labels("flow:running", "needs-human")
        self.assertEqual(self.go(), "stop:inconsistent")
        self.comments = []
        self.locked()
        self.post(common.lock_marker("x", "y", "z", "w"), login="someone")
        self.assertEqual(self.go(), "stop:inconsistent")
        self.comments = []
        self.locked({"name": "implement", "status": "started", "round": 1})
        self.issue["body"] += "\nedited"
        self.assertEqual(self.go(), "stop:hash_mismatch")

    def test_unexpected_exception_stops(self):
        self.locked({"name": "implement", "status": "started", "round": 1})
        with mock.patch.object(gh_client, "workflow_runs", side_effect=gh_client.GhError("boom")):
            with self.assertRaises(gh_client.GhError):
                self.go()
        self.assertEqual((self.names(), self.reasons()), (["needs-human"], ["error"]))


class Resume(Base):
    """Design 7.5. T18: the stage a resume goes back to and the round reset. T19: edits to the required sections."""

    def stopped(self, *markers):
        self.locked({"name": "implement", "status": "started", "round": 1}, *markers)
        self.labels("needs-human", "flow:resume", "keep")

    def resets(self):
        return [c for c in self.comments if c["body"].startswith("<!-- ai-flow:round-reset at=")]

    def test_busy_run_changes_nothing(self):
        self.stopped()
        self.stage_runs = [{"status": "in_progress", "display_title": "ai-flow-stage implement #1"}]
        self.assertEqual(self.go(), "resume_busy")
        self.assertEqual((self.names(), self.dispatched, self.resets()), (["keep", "needs-human"], [], []))

    def test_t18_no_pr_goes_to_implement_with_a_reset(self):
        self.stopped({"name": "fix", "status": "started", "round": 2}, {"name": "fix", "status": "failed", "result": "limit"})
        self.assertEqual(self.go(), "dispatch:implement:1")  # rounds counted from the reset
        self.assertEqual((self.names(), self.dispatched, len(self.resets())), (["flow:running", "keep"], ["implement"], 1))

    def test_t18_open_pr_goes_to_review(self):
        self.pr["head"]["sha"] = self.sha
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": self.sha})
        self.assertEqual(self.go(), "dispatch:review:1")
        self.assertEqual((self.names(), self.dispatched, len(self.resets())), (["flow:running", "keep"], ["review"], 1))

    def test_t18_closed_pr_counts_as_no_pr(self):
        self.pr["state"] = "closed"
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": HEAD})
        self.assertEqual(self.go(), "dispatch:implement:1")

    def test_t18_every_resume_resets(self):
        self.stopped()
        self.go()
        self.labels("needs-human", "flow:resume")
        self.post(common.marker(name="implement", status="failed", result="limit"))
        self.go()
        self.assertEqual(len(self.resets()), 2)

    def test_t19_changed_required_section_is_recorded_and_resume_continues(self):
        self.stopped()
        lock = common.parse_locks(self.comments)[0][1]
        self.issue["body"] = self.issue["body"].replace("- x\n", "- y\n")  # 対象外
        self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertTrue(any("必須の節" in c["body"] and "変更" in c["body"] for c in self.comments))
        new = common.parse_locks(self.comments)[0][1]
        body = common.normalize_body(self.issue["body"])
        self.assertEqual(new["flow-sha"], lock["flow-sha"])  # the flow version stays
        self.assertEqual((new["issue-sha256"], new["core-sha256"]), (common.sha256(body), common.core_sha256(body)))
        self.assertEqual(len(common.parse_locks(self.comments)), 1)
        # what run_stage checks after the stage starts
        info = gates.issue_gate(self.issue, FLOW, self.repo, "o")[1]
        self.assertEqual(gates.lock_mismatches(new, info), [])
        # and the dispatcher's own check on the next run (advance): the stage finishes, the review is started
        self.pr["head"]["sha"] = self.sha
        self.post(common.marker(name="implement", status="done", result="ok", pr=7, head=self.sha))
        self.assertEqual(self.go(), "dispatch:review:1")

    def test_t19_resume_into_review_passes_advance_hash_check(self):
        self.pr["head"]["sha"] = self.sha
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": self.sha})
        self.issue["body"] = self.issue["body"].replace("- x\n", "- y\n")
        self.assertEqual(self.go(), "dispatch:review:1")
        self.post(common.marker(name="review", status="done", result="ok", pr=7, head=self.sha))
        self.go()
        self.assertNotIn("hash_mismatch", self.reasons())

    def test_a2_resume_into_review_then_needs_fix_goes_to_fix(self):
        self.pr["head"]["sha"] = self.sha
        self.stopped({"name": "implement", "status": "done", "result": "ok", "pr": 7, "head": self.sha})
        self.assertEqual(self.go(), "dispatch:review:1")
        self.post(common.marker(name="review", status="done", result="needs_fix", pr=7, head=self.sha))
        self.assertEqual(self.go(), "dispatch:fix:2")
        self.assertNotIn("inconsistent", self.reasons())
        self.post(common.marker(name="fix", status="done", result="ok", pr=7, head=self.sha))
        self.assertEqual(self.go(), "dispatch:review:2")
        self.post(common.marker(name="review", status="done", result="needs_fix", pr=7, head=self.sha))
        self.assertEqual(self.go(), "dispatch:fix:3")  # the resumed review counts as round 1

    def test_t19_supplement_only_edit_resumes_and_passes_later_checks(self):
        self.stopped()
        lock = common.parse_locks(self.comments)[0][1]
        self.issue["body"] += "\n\n## 補足・方針\nこの方針で進める\n"  # not a required section
        self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertFalse(any("必須の節" in c["body"] for c in self.comments))  # no change comment
        new = common.parse_locks(self.comments)[0][1]
        body = common.normalize_body(self.issue["body"])
        self.assertEqual((new["flow-sha"], new["spec-sha"]), (lock["flow-sha"], lock["spec-sha"]))
        self.assertEqual(new["core-sha256"], lock["core-sha256"])
        self.assertEqual(new["issue-sha256"], common.sha256(body))
        info = gates.issue_gate(self.issue, FLOW, self.repo, "o")[1]
        self.assertEqual(gates.lock_mismatches(new, info), [])
        self.pr["head"]["sha"] = self.sha
        self.post(common.marker(name="implement", status="done", result="ok", pr=7, head=self.sha))
        self.assertEqual(self.go(), "dispatch:review:1")

    def test_unchanged_required_sections_leave_no_change_comment(self):
        self.stopped()
        self.go()
        self.assertFalse(any("必須の節" in c["body"] for c in self.comments))

    def test_without_lock_the_gate_decides(self):
        self.labels("needs-human", "flow:resume")
        self.assertEqual(self.go(), "dispatch:implement:1")
        self.assertEqual(len(common.parse_locks(self.comments)), 1)
        self.comments, self.dispatched = [], []
        self.issue["body"] = self.issue["body"].replace("## 完了条件\n1. x\n", "")
        self.labels("needs-human", "flow:resume")
        self.assertEqual(self.go(), "stop:issue_gate")
        self.assertEqual((self.names(), self.dispatched), (["needs-human"], []))

    def test_gate_is_not_skipped_and_waits_behind_another(self):
        self.stopped()
        self.running = [9]
        self.assertEqual(self.go(), "queued")
        self.assertEqual((self.names(), self.dispatched), (["flow:queued", "keep"], []))
        self.running = []
        self.assertEqual(self.go(), "dispatch:implement:1")  # queued with a lock is picked up again
        self.assertEqual(len(self.resets()), 1)


if __name__ == "__main__":
    unittest.main()
