"""The only component that decides state transitions. Reads the Issue's labels and markers (plus the PR and CI
state) and does one of: start the next stage, update labels/markers, or stop at needs-human with a reason code.
Every run re-reads GitHub, so running it again is safe. Anything it cannot judge is `error`."""
import argparse
import datetime
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402

STATE_LABELS = ("flow:queued", "flow:running", "flow:done", "needs-human")
STAGE_WORKFLOW = "ai-flow-stage.yml"
STATUS_HEAD = "<!-- ai-flow:status -->"
# Result codes a stage may end with that always stop the issue (design 3 #11, #12, #27, #28).
STOP_RESULTS = ("scope", "forbidden_path", "head_moved", "empty_diff", "input_too_large", "limit", "quota", "error",
                "output_invalid", "hash_mismatch", "token_expiring", "workflow_failed", "dispatch_failed",
                "subreview_limit")
STAGES = ("implement", "fix", "review", "merge")
# Sandbox-only stand-ins for the agent CLI (scripts/stub_agent.py). The name comes from the entry workflow's own
# `agent_stub` input, is checked against this list, and is then kept in the stage markers (written by the bot only).
STUB_MODES = ("scope", "forbidden", "fail-loop", "bad-output", "max-turns", "max-turns-both", "review-needs-fix")


class Dispatcher:
    def __init__(self, number, config_dir, repo_dir, now=None):
        self.number = number
        self.repo_dir = repo_dir
        self.flow = common.load_config(f"{config_dir}/config/flow.yml")  # main
        self.config_dir = config_dir
        self.now = now or datetime.datetime.now(datetime.timezone.utc)
        self.writable = False  # may an unexpected failure be recorded as `error` on this Issue?
        self.stopping = None  # the stop that has been decided, once there is one
        self.stub = None

    # ------------------------------------------------------------ reading

    def load(self):
        self.writable = False
        self.issue = gh_client.issue(self.number)
        self.labels = {x["name"] for x in self.issue.get("labels", [])}
        self.comments = gh_client.comments(self.number)
        mine = [c for c in self.comments if c["login"] == gh_client.BOT]
        self.markers = []
        for c in mine:
            for m in common.parse_markers([c["body"]]):
                self.markers.append({**m, "_at": c["created_at"]})
        reset = max((i for i, c in enumerate(self.comments)
                     if c["login"] == gh_client.BOT and c["body"].startswith("<!-- ai-flow:round-reset")), default=-1)
        since = [c["body"] for c in self.comments[reset + 1:] if c["login"] == gh_client.BOT]
        started = [m for m in common.parse_markers(since) if m.get("status") == "started"]
        self.rounds = sum(1 for m in started if m.get("name") in ("implement", "fix"))
        if started and started[0].get("name") == "review":  # resumed straight into review (7.5): that review is round 1
            self.rounds += 1
        engaged = (self.labels & {"flow:queued", "flow:running", "flow:start", "flow:resume"}
                   or self.markers or common.parse_locks(self.comments))
        self.writable = bool(engaged and self.issue["state"] == "open" and "pull_request" not in self.issue
                             and not self.labels & {"needs-human", "flow:done"})

    def config_sha(self, lock):
        """The commit whose .ai-flow/ the stages use: the lock's flow-sha. Locks taken before the review stage
        existed have no roles/review.yml there and use main instead (ai-flow-stage.yml applies the same rule)."""
        found = gates._git(self.repo_dir, "cat-file", "-e", f"{lock['flow-sha']}:.ai-flow/roles/review.yml")
        if found.returncode == 0:
            return lock["flow-sha"]
        return gates._git(self.repo_dir, "rev-parse", "HEAD").stdout.strip()

    def locked_flow(self, lock):
        """flow.yml as of config_sha."""
        p = gates._git(self.repo_dir, "show", f"{self.config_sha(lock)}:.ai-flow/config/flow.yml")
        if p.returncode != 0:
            raise RuntimeError("cannot read flow.yml at the locked commit")
        return json.loads(p.stdout)

    # ------------------------------------------------------------ writing

    def set_state(self, label, drop=()):
        """Replace the state label in one call, on labels read just before (people may have added some)."""
        current = {x["name"] for x in gh_client.issue(self.number).get("labels", [])}
        wanted = (current - set(STATE_LABELS) - set(drop)) | {label}
        if wanted != current:
            gh_client.set_labels(self.number, sorted(wanted))
        self.labels = wanted

    def drop(self, label):
        if label in self.labels:
            gh_client.remove_label(self.number, label)
            self.labels.discard(label)

    def status(self, text):
        """One status comment, overwritten on every change (no notification). Display only: failing to write it
        is a warning, never a reason to stop."""
        run = os.environ.get("GITHUB_RUN_ID")
        link = f"\n\n[dispatcher run](https://github.com/{gh_client.repo()}/actions/runs/{run})" if run else ""
        body = f"{STATUS_HEAD}\n**ai-flow 状態**：{text}{link}"
        old = next((c for c in self.comments if c["login"] == gh_client.BOT and c["body"].startswith(STATUS_HEAD)), None)
        shown = lambda b: common.strip_post_tag(b).split("\n\n[dispatcher")[0]
        try:
            if old is None:
                gh_client.comment(self.number, body)
            elif shown(old["body"]) != shown(body):
                gh_client.edit_comment(old["id"], body)
        except gh_client.GhError as e:
            print(f"::warning::status comment not updated: {common.one_line(e)}")
        print(f"status: {text}")

    def stop(self, reason, details=""):
        """needs-human. The decision is held first, so that a failure on the way cannot replace its reason."""
        self.stopping = {"reason": reason, "details": details, "tag": gh_client.tagged(""), "posted": False}
        self.finish_stop()
        return f"stop:{reason}"

    def finish_stop(self, failure=""):
        """Stop comment (the record of the reason), then labels, then status. Safe to run again after a failure.
        A new comment is posted so that GitHub notifies."""
        held = self.stopping
        reason = held["reason"]
        if not held["posted"] and failure:  # the failed attempt may have created the comment
            held["posted"] = any(held["tag"].strip() in b for b in gh_client.bot_comments(self.number))
        if not held["posted"]:
            details = "\n".join(x for x in (held["details"], failure) if x)
            extra = f"\n\n{common.fenced(details)}" if details else ""
            gh_client.comment(self.number, f"<!-- ai-flow:stop reason={reason} -->\n"
                                           f"**停止** `reason={reason}`。内容を確認してください。{extra}{held['tag']}")
            held["posted"] = True
        self.set_state("needs-human", drop=("flow:start",))
        note = f"\n\n停止処理の途中でエラーがありました：{common.one_line(failure)}" if failure else ""
        self.status(f"停止 `reason={reason}`{note}")

    # ------------------------------------------------------------ deciding

    def run(self):
        self.load()
        if "pull_request" in self.issue:
            return "ignore"
        if self.issue["state"] != "open":  # 31
            for label in (*STATE_LABELS, "flow:start", "flow:resume"):
                if label != "flow:done":
                    self.drop(label)
            return "closed"
        state = [x for x in STATE_LABELS if x in self.labels]
        locks = common.parse_locks(self.comments)
        engaged = state or locks or self.markers or self.labels & {"flow:start", "flow:resume"}
        if not engaged:
            print("not part of the flow")
            return "ignore"
        if "flow:resume" in self.labels:  # design 7.5
            return self.resume(locks)
        if len(state) > 1:  # 30
            return self.stop("inconsistent", f"state labels: {', '.join(state)}")
        if len(locks) > 1 or any(login != gh_client.BOT for login, _ in locks):
            return self.stop("inconsistent", "lock markers: more than one, or written by someone else")
        lock = locks[0][1] if locks else None
        state = state[0] if state else None
        if "flow:start" in self.labels:
            if lock:  # 3
                self.drop("flow:start")
                gh_client.comment(self.number, "開始済みです（lock あり）。再開は `flow:resume` を使います。")
                return "duplicate_start"
            if state is None:
                return self.accept()
            self.drop("flow:start")
            gh_client.comment(self.number, f"`{state}` の Issue には `flow:start` を使えません。")
            return "start_ignored"
        if state == "needs-human" and lock:  # a person may have merged the PR by hand (design 3 #23)
            merged = self.merged_by_hand()
            if merged:
                return self.after_merge({**merged, "result": "merged"}, lock, None)
        if state in ("needs-human", "flow:done"):
            print(f"{state}: nothing to do")
            return "idle"
        if state == "flow:queued" and not lock:
            return self.start()
        if state == "flow:queued" and lock:  # put back by a resume
            return self.restart(lock)
        if state == "flow:running" and lock:
            return self.advance(lock)
        return self.stop("inconsistent", f"state={state} lock={'yes' if lock else 'no'}")

    def gate(self):
        return gates.issue_gate(self.issue, self.flow, self.repo_dir, gh_client.repo().split("/")[0])

    def accept(self):  # 1, 2
        failures, _ = self.gate()
        if failures:
            return self.stop("issue_gate", "\n".join(failures))
        self.set_state("flow:queued", drop=("flow:start",))
        self.status("キュー投入")
        self.load()
        return self.start()

    def preflight(self):  # 4-6: the checks before any stage starts. (result, info); a result means: do not start
        # a closed Issue that still has `flow:running` counts: its agent job is not stopped by the close (design 3)
        others = [n for n in gh_client.issues_with("flow:running", "all") if n != self.number]
        if others:
            self.status(f"実行待ち（#{others[0]} が実行中）")
            return "queued", None
        failures, info = self.gate()  # run again right before the lock
        if failures:
            return self.stop("issue_gate", "\n".join(failures)), None
        try:
            common.auto_merge(self.flow)
            if self.flow.get("subreview"):
                common.check_families(self.flow, common.load_config(f"{self.config_dir}/agents/claude-code.yml"))
        except ValueError as e:
            return self.stop("config_invalid", str(e)), None
        expires = self.flow.get("token_expires_on")
        if expires and (datetime.date.fromisoformat(expires) - self.now.date()).days < self.flow["token_min_days_left"]:
            return self.stop("token_expiring", f"expires on {expires}"), None
        return None, info

    def start(self):  # 4-7
        result, info = self.preflight()
        if result:
            return result
        head = gates._git(self.repo_dir, "rev-parse", "HEAD").stdout.strip()
        lock = common.lock_marker(head, info["issue_sha256"], info["core_sha256"], info["spec_sha"])
        gh_client.comment(self.number, f"{lock}\n開始時点を固定しました（flow-sha `{head[:7]}`）。")
        self.set_state("flow:running")
        wanted = os.environ.get("AI_FLOW_STUB", "").strip()
        self.stub = wanted if wanted in STUB_MODES else None  # fixed at the first stage, inherited afterwards
        return self.launch("implement", 1, {"flow-sha": head}, self.flow)

    # ------------------------------------------------------------ resume (design 7.5)

    def resume(self, locks):
        if self.stage_running():  # 1
            self.drop("flow:resume")
            gh_client.comment(self.number, "段の実行が進行中のため、再開は何もしていません。`flow:resume` を外しました。")
            return "resume_busy"
        if len(locks) > 1 or any(login != gh_client.BOT for login, _ in locks):
            self.drop("flow:resume")
            return self.stop("inconsistent", "lock markers: more than one, or written by someone else")
        lock = locks[0][1] if locks else None
        current = {x["name"] for x in gh_client.issue(self.number).get("labels", [])}  # 2
        wanted = {x for x in current if not x.startswith("flow:") and x != "needs-human"}
        if wanted != current:
            gh_client.set_labels(self.number, sorted(wanted))
        self.labels = wanted
        self.writable = True  # open, an Issue, and the stop labels are gone: an unexpected failure is `error` again
        if lock is None:  # 3: stopped before the lock (issue_gate etc.): same gate as a new Issue
            failures, _ = self.gate()
            if failures:
                return self.stop("issue_gate", "\n".join(failures))
        else:  # 4: the lock is kept as it is; a change in the required sections is only recorded
            failures, info = self.gate()
            if failures:
                return self.stop("issue_gate", "\n".join(failures))
            # always follow the current values (an edit of the supplement section changes only issue-sha256),
            # so that run_stage / advance do not stop on them; flow-sha and spec-sha stay
            old_core = lock.get("core-sha256", "")
            core_changed = old_core != info["core_sha256"]
            if core_changed or lock.get("issue-sha256") != info["issue_sha256"]:
                lock = self.follow_lock(lock, info)
            if core_changed:
                gh_client.comment(self.number, "再開時に必須の節（目的・作業範囲・仕様IDと固定参照・完了条件・対象外）の変更を検出しました。"
                                               f"lock の core-sha256 `{old_core[:12]}` → 現在 `{info['core_sha256'][:12]}`。"
                                               "lock の issue-sha256 / core-sha256 を現在の値に更新して続行します（flow-sha は変えません）。")
        last = self.comments[-1]["id"] if self.comments else 0  # 5
        gh_client.comment(self.number, f"<!-- ai-flow:round-reset at={last} -->\nラウンドをリセットしました（再開）。")
        self.set_state("flow:queued")
        self.load()
        if lock is None:
            return self.start()
        return self.restart(lock)

    def follow_lock(self, lock, info):
        """Rewrite the bot's lock comment (its first line) with the current issue-sha256 and core-sha256."""
        new = {**lock, "issue-sha256": info["issue_sha256"], "core-sha256": info["core_sha256"]}
        for c in self.comments:
            if c["login"] == gh_client.BOT and common.parse_locks([c]):
                first, _, rest = c["body"].partition("\n")
                marker = common.lock_marker(new["flow-sha"], new["issue-sha256"], new["core-sha256"], new["spec-sha"])
                gh_client.edit_comment(c["id"], marker + ("\n" + rest if rest else ""))
                return new
        raise RuntimeError("lock comment not found")

    def restart(self, lock):  # 6: the stage a resume goes back to
        merged = self.merged_by_hand()  # the PR is already merged (a person, or a merge whose record was lost): done,
        if merged:  # not a re-implementation. Needs no turn in the queue, so it comes before the preflight
            return self.after_merge({**merged, "result": "merged"}, lock, None)
        result, _ = self.preflight()
        if result:
            return result
        flow = self.locked_flow(lock)
        self.stub = next((m["stub"] for m in self.markers if m.get("stub") in STUB_MODES), None)
        last = next((m for m in reversed(self.markers) if m.get("name") in ("implement", "fix")
                     and m.get("status") == "done" and m.get("pr") and m.get("head")), None)
        pr = None
        if last:
            writable, self.writable = self.writable, False  # reading only
            pr = gh_client.pr(last["pr"])
            self.writable = writable
        self.set_state("flow:running")
        if pr and pr["state"] == "open" and pr["user"]["login"] == gh_client.BOT:  # an open implementation PR: review
            return self.review(last, lock, flow, max(self.rounds, 1))
        return self.launch("implement", self.rounds + 1, lock, flow)

    def launch(self, stage, round_, lock, flow, **extra):
        """Write the `started` marker (which assigns the round), then dispatch the stage on main."""
        if stage != "merge":  # the merge stage runs no agent
            role = common.load_config(f"{self.config_dir}/roles/{stage}.yml")
            extra.setdefault("tier", role["model_tier"])
        config = self.config_sha(lock)
        if config != lock["flow-sha"]:
            extra["config_sha"] = config
        if self.stub:
            extra["stub"] = self.stub
        marker = common.marker(name=stage, status="started", round=round_, flow_sha=lock["flow-sha"],
                               central_sha=flow["central"]["sha"], **extra)
        note = f"（tier {extra['tier']}）" if stage == "review" else ""
        gh_client.comment(self.number, f"{marker}\n**{stage}** round {round_} を開始します{note}。")
        try:
            gh_client.dispatch_stage(STAGE_WORKFLOW, stage, self.number, self.stub)
        except gh_client.GhError as e:
            return self.stop("dispatch_failed", str(e))
        self.status(f"`{stage}` round {round_} を実行中")
        return f"dispatch:{stage}:{round_}"

    def stage_running(self):
        titles = {f"ai-flow-stage {s} #{self.number}" for s in STAGES}
        return any(r["status"] != "completed" and r["display_title"] in titles
                   for r in gh_client.workflow_runs(STAGE_WORKFLOW))

    def advance(self, lock):
        if common.sha256(common.normalize_body(self.issue["body"])) != lock.get("issue-sha256"):
            return self.stop("hash_mismatch", "the issue body changed after the lock")
        if not self.markers:
            return self.stop("inconsistent", "running without any stage marker")
        last = self.markers[-1]
        self.stub = next((m["stub"] for m in self.markers if m.get("stub") in STUB_MODES), None)
        name, status, result = last.get("name"), last.get("status"), last.get("result")
        if name not in STAGES:
            return self.stop("error", f"unknown stage: {name}")
        if name == "merge" and (status == "started" or result == "workflow_failed") and not self.stage_running():
            merged = self.merged_without_marker(lock)
            if merged:
                return self.after_merge(merged, lock, None)
        if status == "started":
            if self.stage_running():
                self.status(f"`{name}` を実行中")
                return "wait"
            at = datetime.datetime.fromisoformat(last["_at"].replace("Z", "+00:00"))
            if self.now - at >= datetime.timedelta(hours=self.flow.get("stall_hours", 3)):  # 29
                return self.stop("stalled", f"no run for `{name}` since {last['_at']}")
            return "wait"
        if result == "cannot_fix" and status == "done":
            return self.stop("cannot_fix", "the agent reported that it cannot fix this; see the stage comment")
        if result == "review_unverified" and status == "failed":
            return self.stop("error", "detail=review_unverified: the review said OK but left things unverified; "
                                      "see the review comment on the PR")
        if result in STOP_RESULTS and status == "failed":
            return self.stop(result)
        if status != "done":
            return self.stop("error", f"cannot judge: stage={name} status={status} result={result}")
        flow = self.locked_flow(lock)
        if name in ("implement", "fix") and result == "test_fail":  # 9, 10
            return self.fix("test", "test_fail", f"tests still fail in round {self.rounds}", lock, flow)
        if name in ("implement", "fix") and result == "ok":
            return self.review(last, lock, flow)
        if name == "review" and result == "needs_fix":  # 14, 15
            return self.fix("review", "round_limit", self.open_findings(last), lock, flow)
        if name == "review" and result == "ok":  # 13
            return self.merge(last, lock, flow)
        if name == "merge":
            return self.after_merge(last, lock, flow)
        return self.stop("error", f"cannot judge: stage={name} status={status} result={result}")

    def merged_without_marker(self, lock):
        """The merge stage may merge and then fail to record it. The PR itself says whether it was merged."""
        started = next((m for m in reversed(self.markers)
                        if m.get("name") == "merge" and m.get("status") == "started"), None)
        if not started or not started.get("pr") or not common.auto_merge(self.locked_flow(lock)):
            return None
        writable, self.writable = self.writable, False  # unknown whether merged: do not record a failure
        pr = gh_client.pr(started["pr"])
        self.writable = writable
        if pr.get("merged") and pr["head"]["sha"] == started.get("head"):
            return {**started, "status": "done", "result": "merged"}
        return None

    def merged_by_hand(self):
        """The PR of this Issue's last finished implement/fix stage, if it is ours and has been merged. Read only:
        a stopped Issue is not ours to record a failure on."""
        last = next((m for m in reversed(self.markers) if m.get("name") in ("implement", "fix")
                     and m.get("status") == "done" and m.get("pr")), None)
        if not last:
            return None
        pr = gh_client.pr(last["pr"])
        if pr.get("merged") and pr["user"]["login"] == gh_client.BOT and pr["head"]["ref"] == f"ai/issue-{self.number}":
            return last
        return None

    def fix(self, cause, reason, details, lock, flow, **extra):
        """A fix stage, unless the round budget (implement + fixes, failed ones included) is used up."""
        if self.rounds >= flow.get("max_rounds", 3):
            return self.stop(reason, details)
        if self.rounds < 1:
            return self.stop("inconsistent", "a finished stage without a started marker")
        return self.launch("fix", self.rounds + 1, lock, flow, cause=cause, **extra)

    def open_findings(self, last):
        """Comments of the last review round, so that the stop comment shows what is still open."""
        found = common.parse_review_markers(gh_client.comments(last["pr"]), gh_client.BOT)
        return "\n\n".join(common.strip_post_tag(m["_body"]).split("\n", 1)[1] for m in found if m.get("reviewed-sha") == last.get("head"))

    def pipeline_pr(self, last):
        """(pr, failure). The PR must be ours and still at the commit the last stage saw."""
        if not last.get("pr") or not last.get("head"):
            return None, self.stop("inconsistent", "stage marker without PR or head")
        pr = gh_client.pr(last["pr"])
        if pr["state"] != "open" or pr["user"]["login"] != gh_client.BOT or pr["head"]["ref"] != f"ai/issue-{self.number}":
            return None, self.stop("inconsistent", f"PR #{last['pr']} is not an open pipeline PR for this issue")
        if pr["head"]["sha"] != last["head"]:
            return None, self.stop("head_moved", "the PR head is not the commit the last stage saw")
        return pr, None

    def ci(self, head, flow):
        ci = flow["ci"]
        return gates.ci_result(
            runs=gh_client.workflow_runs(ci["workflow"], f"head_sha={head}&per_page=50"),
            statuses=gh_client.statuses(head), branch=f"ai/issue-{self.number}", head_sha=head, context=ci["context"],
            definition=gh_client.file_at(f".github/workflows/{ci['workflow']}", head),
            required_version=ci["version"], bot=gh_client.BOT)

    def review(self, last, lock, flow, round_=None):  # 8
        pr, failure = self.pipeline_pr(last)
        if failure:
            return failure
        info = gates.classify(gates.pr_diff(self.repo_dir, "HEAD", last["head"]), flow)
        extra = {"tier": gates.review_tier(info), "head": last["head"], "pr": last["pr"],
                 "files": info["files"], "lines": info["lines"],
                 "sensitive": "+".join(info["sensitive"]) or "none", "spec_change": "yes" if info["spec"] else "no"}
        if (flow.get("subreview") or {}).get("force"):
            extra["subreview"] = "required"
        return self.launch("review", round_ or self.rounds, lock, flow, **extra)

    def merge(self, last, lock, flow):
        pr, failure = self.pipeline_pr(last)
        if failure:
            return failure
        _, run_id = self.ci(last["head"], flow)
        return self.launch("merge", self.rounds, lock, flow, head=last["head"], pr=last["pr"], ci_run=run_id)

    def after_merge(self, last, lock, flow):
        result, number = last.get("result"), last.get("pr")
        if result == "merged":
            self.writable = False  # the work is done: a failure from here on fails the run, it is not `needs-human`
            gh_client.close_issue(self.number)
            self.set_state("flow:done")
            self.status(f"完了：PR #{number} をマージ")
            return "done"
        if result == "go_pending":
            return self.stop("go_pending", f"GO。PR #{number} を確認してマージしてください")
        if result == "strict":
            return self.stop("strict", f"重大な変更を含みます。PR #{number} を確認してマージしてください")
        if result in ("gate_ng", "conflict", "yaml_mismatch", "ci_unreported"):
            return self.stop(result, "マージ段のコメントに不合格の条件があります")
        if result not in ("ci_pending", "ci_fail"):
            return self.stop("error", f"cannot judge: stage=merge result={result}")
        pr, failure = self.pipeline_pr(last)
        if failure:
            return failure
        verdict, run_id = self.ci(last["head"], flow)
        if result == "ci_fail" or verdict == "failure":  # 18, 19
            return self.fix("ci", "ci_fail", f"CI fails in round {self.rounds}", lock, flow, ci_run=run_id)
        if verdict == "version_mismatch":
            return self.stop("yaml_mismatch", f"CI definition at {last['head']} is not version {flow['ci']['version']}")
        if verdict == "pending":
            self.status(f"CI の完了待ち（CI run {run_id}）")
            return "wait"
        return self.launch("merge", self.rounds, lock, flow, head=last["head"], pr=number, ci_run=run_id)


def start_next(config_dir, repo_dir, now=None):
    """Design 3 #4: with no `flow:running` Issue (a closed one counts), start the first `flow:queued` one: queue
    time, then Issue number. The same run() as any other start; one that stops (gate etc.) frees the turn for the next."""
    tried = set()
    while not gh_client.issues_with("flow:running", "all"):
        waiting = [n for n in gh_client.issues_with("flow:queued", "open") if n not in tried]
        if not waiting:
            return
        number = min(waiting, key=lambda n: (gh_client.queued_since(n), n))
        tried.add(number)
        try:
            print(f"queue: #{number} -> {dispatch(number, config_dir, repo_dir, now, chain=False)}")
        except Exception as e:  # recorded on that Issue by dispatch(); it does not hold up the others
            print(f"::error::queue: #{number} failed: {common.one_line(e)}")


def dispatch(number, config_dir, repo_dir, now=None, chain=True):
    d = Dispatcher(number, config_dir, repo_dir, now)
    try:
        result = d.run()
    except Exception as e:
        note = f"dispatcher failed: {type(e).__name__}: {common.redact(str(e), common.secret_values())[:800]}"
        try:
            if d.stopping:  # already decided: complete that stop with its own reason
                d.finish_stop(note)
            elif d.writable:  # cannot judge -> needs-human
                d.stop("error", note)
            else:
                print("::error::nothing written: the state was not read, or the Issue is not one to stop")
        except Exception as again:
            print(f"::error::could not complete the stop: {common.one_line(common.redact(str(again), common.secret_values()))}")
        if chain:  # a stop frees the turn, so the queue must not wait for the next wake-up
            try:
                start_next(config_dir, repo_dir, now)
            except Exception as queue:
                print(f"::error::queue not evaluated: {common.one_line(queue)}")
        raise e
    if chain:
        start_next(config_dir, repo_dir, now)
    return result


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--issue", required=True, type=int)
    p.add_argument("--config", required=True, help=".ai-flow directory of main")
    p.add_argument("--repo-dir", required=True, help="full-history checkout of main")
    args = p.parse_args(argv)
    print(f"action={dispatch(args.issue, args.config, args.repo_dir)}")


if __name__ == "__main__":
    main()
