"""Review stage, sub-review, merge gate and the dispatcher transitions between them."""
import argparse
import json
import os
import tempfile
import unittest
from unittest import mock

import test_dispatcher as base
from test_dispatcher import BOT, FLOW, NOW, ROOT, sh

import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402
import merge  # noqa: E402
import publish  # noqa: E402
import run_agent  # noqa: E402
import subreview  # noqa: E402
from adapters import claude_code  # noqa: E402

SPEC = "## CALC-001 x\n\ntext\n\n<!-- impl-status:start -->\n状態：未実装\n<!-- impl-status:end -->\n"
OK = {"verdict": "ok", "confidence": "high", "findings": [], "unverified": []}
FIX = {"verdict": "needs-fix", "confidence": "high", "unverified": [],
       "findings": [{"id": "R1", "severity": "must-fix", "file": "calc.py", "line": "2", "summary": "bad"}]}
SUB = {"model": "luna", "family": "openai-gpt", "prompt": "prompts/subreview.md", "max_input_bytes": 100000,
       "max_output_tokens": 100, "monthly_call_limit": 3}


def commit(repo, files, message="c"):
    for path, text in files.items():
        os.makedirs(os.path.dirname(f"{repo}/{path}") or repo, exist_ok=True)
        with open(f"{repo}/{path}", "w") as f:
            f.write(text)
    sh("git", "add", "-A", cwd=repo)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message, cwd=repo)
    return sh("git", "rev-parse", "HEAD", cwd=repo)


class Repo(base.Base):
    """main plus a pipeline branch `ai/issue-1` with one change."""

    def setUp(self):
        super().setUp()
        self.sha = commit(self.repo, {"docs/SPEC.md": SPEC, "calc.py": "x = 1\n"})
        self.issue["body"] = base.ISSUE.format(sha=self.sha)
        self.head = self.branch({"calc.py": "x = 2\n", "docs/SPEC.md": SPEC.replace("未実装", "実装済み")})

    def branch(self, files):
        sh("git", "checkout", "-qB", "ai/issue-1", self.sha, cwd=self.repo)
        head = commit(self.repo, files)
        sh("git", "checkout", "-q", "main", cwd=self.repo)
        self.pr = {"state": "open", "user": {"login": BOT}, "head": {"ref": "ai/issue-1", "sha": head},
                   "base": {"sha": self.sha}, "mergeable": True}
        return head

    def diff(self, head=None):
        return gates.pr_diff(self.repo, "main", head or self.head)


class Classify(Repo):
    def test_small_status_only_change(self):
        info = gates.classify(self.diff(), FLOW)
        self.assertEqual((info["files"], info["lines"], info["spec"], info["sensitive"]), (2, 4, [], []))
        self.assertEqual(gates.review_tier(info), "standard")
        self.assertEqual(gates.subreview_reasons(info), [])
        self.assertEqual(gates.strict_files(self.diff(), FLOW), [])

    def test_triggers(self):
        cases = [({f"f{i}.py": "a\n" for i in range(5)}, "size", "top"),
                 ({"big.py": "a\n" * 301}, "size", "top"),
                 ({"calc.py": "api_key = None\n"}, "sensitive:key", "top"),
                 ({"calc.py": "email = None\n"}, "sensitive:pii", "standard"),
                 ({"docs/SPEC.md": SPEC.replace("text", "other")}, "spec", "top")]
        for files, reason, tier in cases:
            info = gates.classify(self.diff(self.branch(files)), FLOW)
            self.assertEqual((gates.subreview_reasons(info), gates.review_tier(info)), ([reason], tier), reason)
        info = gates.classify(self.diff(self.branch({"big.py": "a\n" * 300})), FLOW)
        self.assertEqual(gates.subreview_reasons(info), [])
        self.assertEqual(gates.subreview_reasons(info, forced=True, confidence_low=True),
                         ["dispatcher", "confidence_low"])

    def test_strict_paths(self):
        head = self.branch({".github/workflows/a.yml": "a\n", ".claude/s": "a\n", ".ai-flow/x": "a\n",
                            "deploy.toml": "a\n", "docs/SPEC.md": SPEC.replace("text", "other"), "calc.py": "x = 3\n"})
        self.assertEqual(gates.strict_files(self.diff(head), {**FLOW, "strict_paths": ["deploy.toml"]}),
                         [".ai-flow/x", ".claude/s", ".github/workflows/a.yml", "deploy.toml", "docs/SPEC.md"])


class MergeGate(Repo):
    def review(self, **change):
        return {"role": "review", "verdict": "ok", "unverified": "0", "confidence": "high",
                "reviewed-sha": self.head, "flow-sha": "L", **change}

    def decide(self, reviews=None, ci=("success", 5), head=None, forced=False, **pr):
        return gates.merge_decision(
            flow=FLOW, diff=self.diff(head), pr={**self.pr, **pr}, lock_sha="L", allowed=["calc.py"],
            reviews=[self.review()] if reviews is None else reviews, forced_subreview=forced, ci=ci, bot=BOT)[0]

    def test_go_and_refusals(self):
        self.assertEqual(self.decide(), "go")
        self.assertEqual(self.decide(reviews=[]), "gate_ng")
        for change in ({"verdict": "needs-fix"}, {"unverified": "1"}, {"reviewed-sha": "0"}, {"flow-sha": "x"}):
            self.assertEqual(self.decide(reviews=[self.review(**change)]), "gate_ng", change)
        self.assertEqual(self.decide(reviews=[self.review(), self.review(verdict="needs-fix")]), "gate_ng")
        self.assertEqual(self.decide(mergeable=False), "conflict")
        self.assertEqual(self.decide(mergeable=None), "gate_ng")
        for ci, want in (("failure", "ci_fail"), ("pending", "ci_pending"), ("unconfirmed", "ci_unconfirmed"),
                         ("version_mismatch", "yaml_mismatch")):
            self.assertEqual(self.decide(ci=(ci, 5)), want)

    def test_required_subreview_must_be_ok(self):
        self.assertEqual(self.decide(forced=True), "gate_ng")
        self.assertEqual(self.decide(forced=True, reviews=[self.review(), self.review(role="subreview")]), "go")
        self.assertEqual(self.decide(reviews=[self.review(confidence="low")]), "gate_ng")

    def test_strict_only_when_everything_else_passes(self):
        self.head = self.branch({"docs/SPEC.md": SPEC.replace("text", "other")})
        reviews = [self.review(), self.review(role="subreview")]
        self.assertEqual(self.decide(reviews=reviews), "strict")
        self.assertEqual(self.decide(reviews=reviews, ci=("failure", 5)), "ci_fail")

    def test_newest_status_must_agree(self):
        run = {"id": 5, "head_sha": "h", "head_branch": "b", "event": "workflow_dispatch", "status": "completed",
               "triggering_actor": {"login": BOT}}
        status = lambda state, n: {"context": "ci-status", "state": state, "creator": {"login": BOT},
                                   "target_url": f"x/runs/{n}"}
        judge = lambda statuses, **kw: gates.ci_result(
            runs=[run], statuses=statuses, branch="b", head_sha="h", context="ci-status",
            definition="AI_FLOW_CI_VERSION: 2", required_version=2, bot=BOT, **kw)[0]
        history = [status("failure", 4), status("success", 5)]
        self.assertEqual(judge(history), "success")
        self.assertEqual(judge(history, require_latest=True), "unconfirmed")
        self.assertEqual(judge(history[1:], require_latest=True, expected_run="5"), "success")
        self.assertEqual(judge(history[1:], expected_run="4"), "unconfirmed")


class Stage(Repo):
    """merge.stage and the dispatcher around it, with the in-memory GitHub of test_dispatcher."""

    def setUp(self):
        super().setUp()
        self.restarts, self.merged, self.closed, self.pr_comments = [], [], [], []
        self.ci_runs = [{"id": 5, "head_sha": self.head, "head_branch": "ai/issue-1", "event": "workflow_dispatch",
                         "status": "completed", "triggering_actor": {"login": BOT}}]
        self.ci("success")
        issue_comments = gh_client.comments
        fakes = {"comments": lambda n: list(self.pr_comments) if int(n) == 7 else issue_comments(n),
                 "dispatch": lambda w, ref: self.restarts.append(ref),
                 "merge_pr": lambda n, sha: self.merged.append((n, sha)),
                 "close_issue": lambda n: self.closed.append(n)}
        for name, fake in fakes.items():
            p = mock.patch.object(gh_client, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def ci(self, state):
        self.statuses = [{"context": "ci-status", "state": state, "creator": {"login": BOT},
                          "target_url": "x/runs/5"}]

    def done(self, name, result, **extra):
        return {"name": name, "status": "done", "result": result, "head": self.head, "pr": 7, **extra}

    def to_review(self, *more):
        self.locked({"name": "implement", "status": "started", "round": 1}, self.done("implement", "ok"), *more)

    def last(self):
        return common.parse_markers([c["body"] for c in self.comments])[-1]

    def reviewed(self, verdict="ok"):
        self.pr_comments.append({"id": 1, "login": BOT, "created_at": "", "body":
            f"<!-- ai-flow:review role=review verdict={verdict} confidence=high unverified=0 "
            f"reviewed-sha={self.head} flow-sha={self.sha} -->\n## レビュー（Claude Code）\nbody"})

    def test_review_is_started_with_the_tier(self):
        self.to_review()
        self.assertEqual(self.go(), "dispatch:review:1")
        m = self.last()
        self.assertEqual((m["tier"], m["head"], m["files"], m["sensitive"]), ("standard", self.head, "2", "none"))
        self.assertEqual(self.go(), "wait")

    def test_lock_without_review_role_uses_main_config(self):
        self.to_review()
        self.go()
        self.assertNotIn("config-sha", self.last())  # base repo has roles/review.yml at the lock
        sh("git", "rm", "-q", "--cached", ".ai-flow/roles/review.yml", cwd=self.repo)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "old", cwd=self.repo)
        old = sh("git", "rev-parse", "HEAD", cwd=self.repo)
        sh("git", "add", ".ai-flow", cwd=self.repo)
        new = commit(self.repo, {"calc.py": "x = 9\n"})
        d = base.dispatcher.Dispatcher(1, f"{self.repo}/.ai-flow", self.repo)
        self.assertEqual(d.config_sha({"flow-sha": old}), new)

    def test_needs_fix_until_the_budget_is_used(self):
        self.to_review({"name": "review", "status": "started", "round": 1}, self.done("review", "needs_fix"))
        self.assertEqual(self.go(), "dispatch:fix:2")
        self.assertEqual(self.last()["cause"], "review")
        self.comments = []
        self.reviewed("needs-fix")
        self.to_review({"name": "fix", "status": "started", "round": 2},
                       {"name": "fix", "status": "failed", "result": "empty_diff"},
                       {"name": "fix", "status": "started", "round": 3}, self.done("review", "needs_fix"))
        self.assertEqual(self.go(), "stop:round_limit")
        stop = next(c["body"] for c in self.comments if c["body"].startswith("<!-- ai-flow:stop"))
        self.assertIn("レビュー（Claude Code）", stop)

    def test_review_stops(self):
        for result, want in (("review_unverified", "error"), ("subreview_limit", "subreview_limit")):
            self.comments = []
            self.to_review({"name": "review", "status": "failed", "result": result})
            self.assertEqual(self.go(), f"stop:{want}")

    def run_merge(self, ci="success", auto=False):
        self.comments, self.pr_comments = [], []
        self.reviewed()
        self.ci(ci)
        self.to_review(self.done("review", "ok"))
        self.assertEqual(self.go(), "dispatch:merge:1")
        flow = {**FLOW, "auto_merge": auto}
        with mock.patch.object(merge, "evaluate", self.evaluate_on_main):
            merge.stage(1, flow, self.repo)
        return self.last()["result"]

    def evaluate_on_main(self, issue, flow, repo_dir, ci_run=None):
        return self.real(issue, flow, repo_dir, ci_run, "main")

    real = staticmethod(merge.evaluate)

    def test_go_pending_does_not_merge(self):
        self.assertEqual(self.run_merge(), "go_pending")
        self.assertEqual(self.go(), "stop:go_pending")
        self.assertEqual((self.merged, self.names()), ([], ["needs-human"]))

    def test_human_merge_after_go_pending_completes_the_issue(self):
        """The whole path: GO held for a person -> the person merges -> the entry wakes the dispatcher -> done."""
        self.assertEqual(self.run_merge(), "go_pending")
        self.assertEqual(self.go(), "stop:go_pending")
        self.assertEqual(self.names(), ["needs-human"])
        self.assertEqual(self.go(), "idle")  # not merged yet: still waiting for the person
        self.assertEqual((self.closed, self.names()), ([], ["needs-human"]))
        self.pr.update(merged=True, state="closed")  # the person merges
        self.assertEqual(self.go(), "done")
        self.assertEqual((self.merged, self.closed, self.names()), ([], [1], ["flow:done"]))
        self.assertEqual(self.go(), "idle")  # a second wake-up changes nothing
        self.assertEqual((self.closed, self.names()), ([1], ["flow:done"]))

    def test_merged_pr_that_is_not_ours_does_not_complete_a_stopped_issue(self):
        self.assertEqual(self.run_merge(), "go_pending")
        self.assertEqual(self.go(), "stop:go_pending")
        self.pr.update(merged=True, state="closed", user={"login": "someone"})
        self.assertEqual(self.go(), "idle")
        self.assertEqual((self.closed, self.names()), ([], ["needs-human"]))

    def test_stopped_before_merge_stage_and_merged_by_hand_completes(self):
        self.to_review({"name": "review", "status": "failed", "result": "subreview_limit"})
        self.assertEqual(self.go(), "stop:subreview_limit")
        self.pr.update(merged=True, state="closed")
        self.assertEqual(self.go(), "done")
        self.assertEqual((self.closed, self.names()), ([1], ["flow:done"]))

    def test_merge_stage_wakes_the_dispatcher_except_when_it_restarted_the_ci(self):
        woke = []
        with mock.patch.object(gh_client, "wake_dispatcher", woke.append):
            self.assertEqual(self.run_merge(), "go_pending")
            self.assertEqual(woke, [1])  # the marker is written; nothing else would wake the dispatcher
            woke.clear()
            self.assertEqual(self.run_merge("pending"), "ci_pending")
            self.assertEqual(woke, [])  # the restarted CI wakes it

    def test_a_failed_wake_does_not_fail_the_stage(self):
        def broken(n):
            raise gh_client.GhError("boom")
        with mock.patch.object(gh_client, "wake_dispatcher", broken):
            self.assertEqual(self.run_merge(), "go_pending")

    def test_auto_merge(self):
        self.assertEqual(self.run_merge(auto=True), "merged")
        self.assertEqual(self.go(), "done")
        self.assertEqual((self.merged, self.closed, self.names()), ([(7, self.head)], [1], ["flow:done"]))

    def closed_stage(self, auto, close_when):
        """Run the merge stage on an Issue that is closed at `close_when` ("start" or "gate"); returns the wake-ups."""
        woke = []
        self.comments, self.pr_comments = [], []
        self.reviewed()
        self.to_review(self.done("review", "ok"))
        self.assertEqual(self.go(), "dispatch:merge:1")
        before = len(self.comments)
        if close_when == "start":
            self.issue["state"] = "closed"
        evaluate, calls = self.evaluate_on_main, []

        def closing(*args, **kw):
            out = evaluate(*args, **kw)
            calls.append(1)
            if len(calls) == (1 if close_when == "gate" else 2):  # "last": during the re-read before the merge
                self.issue["state"] = "closed"
            return out
        with mock.patch.object(merge, "evaluate", closing if close_when != "start" else evaluate), \
                mock.patch.object(gh_client, "wake_dispatcher", woke.append):
            self.assertEqual(merge.stage(1, {**FLOW, "auto_merge": auto}, self.repo), 0)
        self.assertEqual(len(self.comments), before)  # nothing written
        return woke

    def test_closed_before_the_merge_stage_writes_nothing_and_frees_the_label(self):
        self.assertEqual(self.closed_stage(True, "start"), [1])
        self.assertEqual((self.merged, self.names()), ([], []))

    def test_closed_while_the_gate_runs_is_not_merged(self):
        for when in ("gate", "last"):
            self.assertEqual(self.closed_stage(True, when), [1], when)
            self.assertEqual((self.merged, self.names()), ([], []), when)
            self.issue["state"] = "open"

    def test_ci_failure_starts_fix(self):
        self.assertEqual(self.run_merge("failure"), "ci_fail")
        self.assertEqual(self.go(), "dispatch:fix:2")
        self.assertEqual(self.last()["cause"], "ci")

    def test_unconfirmed_ci_is_restarted_once(self):
        self.assertEqual(self.run_merge("pending"), "ci_pending")
        self.assertEqual(self.restarts, ["ai/issue-1"])
        self.assertEqual(self.go(), "dispatch:merge:1")
        with mock.patch.object(merge, "evaluate", self.evaluate_on_main):
            merge.stage(1, FLOW, self.repo)
        self.assertEqual(self.last()["result"], "ci_unreported")
        self.assertEqual(self.go(), "stop:ci_unreported")


class SubReview(Repo):
    def setUp(self):
        super().setUp()
        self.head = self.branch({"calc.py": "api_key = 1\n"})
        sh("git", "update-ref", "refs/remotes/origin/main", self.sha, cwd=self.repo)
        self.art = tempfile.mkdtemp()
        self.cfg = tempfile.mkdtemp()
        os.makedirs(f"{self.cfg}/config"), os.makedirs(f"{self.cfg}/agents"), os.makedirs(f"{self.cfg}/prompts")
        common.write_json(f"{self.cfg}/config/flow.yml", {**FLOW, "subreview": SUB})
        common.write_json(f"{self.cfg}/agents/claude-code.yml", {"family": "claude"})
        with open(f"{self.cfg}/prompts/subreview.md", "w") as f:
            f.write("{{pr_diff}}{{spec_excerpt}}")
        common.write_json(f"{self.art}/meta.json", {"head": self.head, "pr": 7, "round": 1})
        common.write_json(f"{self.art}/result.json", {"status": "ok", "payload": OK})
        self.calls, self.posted = [], []
        fakes = {"comments": lambda n: [{"login": BOT, "body": b} for b in self.posted],
                 "comment": lambda n, b: self.posted.append(b),
                 "repo_comments_since": lambda s: [{"login": BOT, "body": b, "created_at": "2026-01-01T00:00:00Z"}
                                                   for b in self.posted]}
        for name, fake in fakes.items():
            p = mock.patch.object(gh_client, name, fake)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"OPENAI_API_KEY": "dummy-key", "AI_FLOW_SHA": self.sha})
        p.start()
        self.addCleanup(p.stop)

    def run_sub(self, answer=json.dumps(OK), error=None):
        def call(model, prompt, limit, key):
            self.calls.append(prompt)
            self.assertTrue(self.posted[-1].startswith(subreview.CALL))  # marker before the call
            if error:
                raise RuntimeError(error)
            return answer, {"input_tokens": 10, "output_tokens": 5, "model": model}
        args = argparse.Namespace(config=self.cfg, artifacts=self.art, workdir=self.repo, issue=1)
        return subreview.run(args, call=call, now=NOW)

    def test_called_once_per_head_and_round(self):
        out = self.run_sub()
        self.assertEqual((out["status"], out["verdict"], out["reasons"]), ("ok", "ok", ["sensitive:key"]))
        self.assertIn("api_key", self.calls[0])
        self.assertIn("## レビュー（luna）\n判定: OK", self.posted[-1])
        self.assertEqual(self.run_sub()["verdict"], "ok")
        self.assertEqual(len(self.calls), 1)

    def test_errors_do_not_stop(self):
        for kwargs, note in (({"error": "api HTTP 500"}, "api HTTP 500"), ({"answer": "not json"}, "malformed")):
            self.posted, self.calls = [], []
            out = self.run_sub(**kwargs)
            self.assertEqual(out["status"], "error")
            self.assertIn(note, out["note"])
            self.assertEqual(self.run_sub()["status"], "error")  # never a second call
            self.assertEqual(len(self.calls), 1)

    def test_not_required_and_limit(self):
        self.posted = [f"{subreview.CALL}id={i} head=x round=1 -->" for i in range(3)]
        self.assertEqual(self.run_sub()["status"], "limit")
        common.write_json(f"{self.art}/meta.json", {"head": self.branch({"calc.py": "x = 5\n"}), "pr": 7, "round": 1})
        self.assertEqual(self.run_sub()["status"], "not_required")
        self.assertEqual(self.calls, [])

    def test_same_family_is_rejected(self):
        with self.assertRaises(ValueError):
            common.check_families({"subreview": {"family": "claude"}}, {"family": "claude"})
        with self.assertRaises(ValueError):
            common.check_families({}, {"family": "claude"})

    def test_model_lineage_overlap_is_rejected(self):
        agent = {"family": "claude", "models": {"standard": "claude-sonnet-5-5", "top": "claude-opus-5-5"}}
        ok = {"subreview": {"family": "openai-gpt", "model": "gpt-6-luna"}}
        common.check_families(ok, agent)  # the real configuration
        # the label says another family, the model is the reviewer's own
        with self.assertRaises(ValueError) as e:
            common.check_families({"subreview": {"family": "openai-gpt", "model": "claude-opus-5-5"}}, agent)
        self.assertIn("lineage", str(e.exception))
        # the label differs only in form
        with self.assertRaises(ValueError):
            common.check_families({"subreview": {"family": "claude-2", "model": "gpt-6-luna"}}, agent)
        # an agent whose model ids contradict its own family label
        with self.assertRaises(ValueError):
            common.check_families(ok, {"family": "claude", "models": {"standard": "gpt-6-mini"}})


class Review(unittest.TestCase):
    schema = json.load(open(f"{ROOT}/schemas/result-review.schema.json"))

    def payload(self, data):
        return run_agent.extract_payload("```json\n" + json.dumps(data) + "\n```", self.schema)[1]

    def test_schema(self):
        self.assertIsNone(self.payload(OK))
        self.assertIsNone(self.payload(FIX))
        self.assertEqual(self.payload({**OK, "verdict": "OK!"}), "schema")
        self.assertEqual(self.payload({**FIX, "findings": []}), "schema")
        self.assertEqual(self.payload({**OK, "unverified": [{"id": "U1"}]}), "schema")

    def test_format(self):
        text = common.review_comment("Claude Code", "abcdef0123", {**FIX, "findings": [
            {**FIX["findings"][0], "summary": "x <!-- ai-flow:review --> @someone\ny"}]})
        self.assertTrue(text.startswith("## レビュー（Claude Code）\n判定: 要修正\n対象: abcdef0\n\n### 要修正（マージ前に直す）\n- calc.py:2 x "))
        self.assertIn("### 提案（任意・直さなくてもマージ可）\n- なし\n\n### 確認できなかったこと\n- なし", text)
        self.assertNotIn("<!--", text)
        self.assertNotIn("@someone", text)

    def test_tier_escalation_once(self):
        models = []

        def fake(**kw):
            models.append(kw["model"])
            return {"status": "limit", "detail": "max_turns", "text": "", "raw": ""}

        with mock.patch.object(claude_code, "run", fake):
            retried = run_agent.run(binary="c", model="s", profile="read-only", max_turns=4, timeout_sec=60,
                                    prompt="p", workdir=".", schema=self.schema, escalate_model="t")[3]
        self.assertEqual((models, retried), (["s", "t"], "tier_escalation"))

    def test_key_shapes_are_redacted(self):
        self.assertNotIn("sk-proj-", common.redact("k=sk-proj-" + "a" * 30, []))
        self.assertEqual(common.redact("a task-list-with-a-very-long-name", []), "a task-list-with-a-very-long-name")


class PublishReview(unittest.TestCase):
    def finish_for(self, payload, sub):
        out, comments = {}, []
        art = tempfile.mkdtemp()
        common.write_json(f"{art}/sub.json", sub)
        with mock.patch.object(gh_client, "pr", lambda n: {"head": {"sha": "h" * 40}}), \
                mock.patch.object(gh_client, "comment", lambda n, b: comments.append((n, b))):
            publish.publish_review(
                argparse.Namespace(subreview=f"{art}/sub.json"), {"head": "h" * 40, "pr": 7, "round": 1},
                {"payload": dict(payload), "agent": {"name": "claude-code", "tier": "standard"}}, {"flow_sha": "L"},
                lambda status, code, extra="", **kw: out.update(status=status, code=code))
        return out["code"], comments

    def test_combination(self):
        none = {"status": "not_required", "reasons": []}
        code, comments = self.finish_for(OK, none)
        self.assertEqual((code, comments[0][0]), ("ok", 7))
        self.assertIn("verdict=ok confidence=high unverified=0 reviewed-sha=" + "h" * 40, comments[0][1])
        self.assertEqual(self.finish_for(FIX, none)[0], "needs_fix")
        self.assertEqual(self.finish_for(OK, {"status": "ok", "verdict": "needs-fix", "unverified": 0})[0], "needs_fix")
        unverified = {**OK, "unverified": [{"id": "U1", "summary": "s", "reason": "r"}]}
        self.assertEqual(self.finish_for(unverified, none)[0], "review_unverified")
        self.assertEqual(self.finish_for(OK, {"status": "error", "note": "api HTTP 500"})[0], "ok")
        self.assertEqual(self.finish_for(OK, {"status": "limit"})[0], "subreview_limit")


if __name__ == "__main__":
    unittest.main()
