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
                "output_invalid", "hash_mismatch", "token_expiring", "workflow_failed", "dispatch_failed")


class Dispatcher:
    def __init__(self, number, config_dir, repo_dir, now=None):
        self.number = number
        self.repo_dir = repo_dir
        self.flow = common.load_config(f"{config_dir}/config/flow.yml")  # main
        self.config_dir = config_dir
        self.now = now or datetime.datetime.now(datetime.timezone.utc)

    # ------------------------------------------------------------ reading

    def load(self):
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
        self.rounds = sum(1 for m in common.parse_markers(since)
                          if m.get("status") == "started" and m.get("name") in ("implement", "fix"))

    def locked_flow(self, lock):
        """flow.yml as of the lock's flow-sha."""
        p = gates._git(self.repo_dir, "show", f"{lock['flow-sha']}:.ai-flow/config/flow.yml")
        if p.returncode != 0:
            raise RuntimeError("cannot read flow.yml at the locked commit")
        return json.loads(p.stdout)

    # ------------------------------------------------------------ writing

    def set_state(self, label):
        for old in STATE_LABELS:
            if old != label and old in self.labels:
                gh_client.remove_label(self.number, old)
                self.labels.discard(old)
        if label and label not in self.labels:
            gh_client.add_label(self.number, label)
            self.labels.add(label)

    def drop(self, label):
        if label in self.labels:
            gh_client.remove_label(self.number, label)
            self.labels.discard(label)

    def status(self, text):
        """One status comment, overwritten on every change (no notification)."""
        run = os.environ.get("GITHUB_RUN_ID")
        link = f"\n\n[dispatcher run](https://github.com/{gh_client.repo()}/actions/runs/{run})" if run else ""
        body = f"{STATUS_HEAD}\n**ai-flow 状態**：{text}{link}"
        old = next((c for c in self.comments if c["login"] == gh_client.BOT and c["body"].startswith(STATUS_HEAD)), None)
        if old is None:
            gh_client.comment(self.number, body)
        elif old["body"].split("\n\n[dispatcher")[0] != body.split("\n\n[dispatcher")[0]:
            gh_client.edit_comment(old["id"], body)
        print(f"status: {text}")

    def stop(self, reason, details=""):
        """needs-human. A new comment is posted so that GitHub notifies."""
        self.set_state("needs-human")
        self.drop("flow:start")
        extra = f"\n\n{common.fenced(details)}" if details else ""
        gh_client.comment(self.number, f"<!-- ai-flow:stop reason={reason} -->\n"
                                       f"**停止** `reason={reason}`。内容を確認してください。{extra}")
        self.status(f"停止 `reason={reason}`")
        return f"stop:{reason}"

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
        if "flow:resume" in self.labels:  # resume is phase 2
            self.drop("flow:resume")
            gh_client.comment(self.number, "`flow:resume` はまだ実装されていません（フェーズ2）。状態は変えていません。")
            return "resume_unsupported"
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
        if state in ("needs-human", "flow:done"):
            print(f"{state}: nothing to do")
            return "idle"
        if state == "flow:queued" and not lock:
            return self.start()
        if state == "flow:running" and lock:
            return self.advance(lock)
        return self.stop("inconsistent", f"state={state} lock={'yes' if lock else 'no'}")

    def gate(self):
        return gates.issue_gate(self.issue, self.flow, self.repo_dir, gh_client.repo().split("/")[0])

    def accept(self):  # 1, 2
        failures, _ = self.gate()
        self.drop("flow:start")
        if failures:
            return self.stop("issue_gate", "\n".join(failures))
        self.set_state("flow:queued")
        self.status("キュー投入")
        self.load()
        return self.start()

    def start(self):  # 4-7
        others = [n for n in gh_client.open_issues_with("flow:running") if n != self.number]
        if others:
            self.status(f"実行待ち（#{others[0]} が実行中）")
            return "queued"
        failures, info = self.gate()  # run again right before the lock
        if failures:
            return self.stop("issue_gate", "\n".join(failures))
        try:
            common.auto_merge(self.flow)
        except ValueError as e:
            return self.stop("config_invalid", str(e))
        expires = self.flow.get("token_expires_on")
        if expires and (datetime.date.fromisoformat(expires) - self.now.date()).days < self.flow["token_min_days_left"]:
            return self.stop("token_expiring", f"expires on {expires}")
        head = gates._git(self.repo_dir, "rev-parse", "HEAD").stdout.strip()
        lock = common.lock_marker(head, info["issue_sha256"], info["core_sha256"], info["spec_sha"])
        gh_client.comment(self.number, f"{lock}\n開始時点を固定しました（flow-sha `{head[:7]}`）。")
        self.set_state("flow:running")
        return self.launch("implement", 1, {"flow-sha": head}, self.flow)

    def launch(self, stage, round_, lock, flow):
        """Write the `started` marker (which assigns the round), then dispatch the stage on main."""
        role = common.load_config(f"{self.config_dir}/roles/{stage}.yml")
        marker = common.marker(name=stage, status="started", round=round_, tier=role["model_tier"],
                               flow_sha=lock["flow-sha"], central_sha=flow["central"]["sha"])
        gh_client.comment(self.number, f"{marker}\n**{stage}** round {round_} を開始します。")
        try:
            gh_client.dispatch_stage(STAGE_WORKFLOW, stage, self.number)
        except gh_client.GhError as e:
            return self.stop("dispatch_failed", str(e))
        self.status(f"`{stage}` round {round_} を実行中")
        return f"dispatch:{stage}:{round_}"

    def stage_running(self):
        titles = {f"ai-flow-stage {s} #{self.number}" for s in ("implement", "fix")}
        return any(r["status"] != "completed" and r["display_title"] in titles
                   for r in gh_client.workflow_runs(STAGE_WORKFLOW))

    def advance(self, lock):
        if common.sha256(common.normalize_body(self.issue["body"])) != lock.get("issue-sha256"):
            return self.stop("hash_mismatch", "the issue body changed after the lock")
        if not self.markers:
            return self.stop("inconsistent", "running without any stage marker")
        last = self.markers[-1]
        name, status, result = last.get("name"), last.get("status"), last.get("result")
        if name not in ("implement", "fix"):
            return self.stop("error", f"unknown stage: {name}")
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
        if result in STOP_RESULTS and status == "failed":
            return self.stop(result)
        if status == "done" and result == "test_fail":  # 9, 10
            flow = self.locked_flow(lock)
            if self.rounds >= flow.get("max_rounds", 3):
                return self.stop("test_fail", f"tests still fail in round {self.rounds}")
            if self.rounds < 1:
                return self.stop("inconsistent", "a finished stage without a started marker")
            return self.launch("fix", self.rounds + 1, lock, flow)
        if status == "done" and result == "ok":
            return self.await_review(last, self.locked_flow(lock))
        return self.stop("error", f"cannot judge: stage={name} status={status} result={result}")

    def await_review(self, last, flow):
        """The review stage does not exist yet: read the CI result of the PR head and wait."""
        if not last.get("pr") or not last.get("head"):
            return self.stop("inconsistent", "stage marker without PR or head")
        pr = gh_client.pr(last["pr"])
        branch = f"ai/issue-{self.number}"
        if pr["state"] != "open" or pr["user"]["login"] != gh_client.BOT or pr["head"]["ref"] != branch:
            return self.stop("inconsistent", f"PR #{last['pr']} is not an open pipeline PR for this issue")
        head = pr["head"]["sha"]
        if head != last["head"]:
            return self.stop("head_moved", "the PR head is not the commit the stage pushed")
        ci = flow["ci"]
        verdict, run_id = gates.ci_result(
            runs=gh_client.workflow_runs(ci["workflow"], f"head_sha={head}&per_page=50"),
            statuses=gh_client.statuses(head), branch=branch, head_sha=head, context=ci["context"],
            definition=gh_client.file_at(f".github/workflows/{ci['workflow']}", head),
            required_version=ci["version"], bot=gh_client.BOT)
        if verdict == "version_mismatch":
            return self.stop("yaml_mismatch", f"CI definition at {head} is not version {ci['version']}")
        text = {"success": "CI success", "failure": "CI failure", "pending": "CI 実行中",
                "unconfirmed": "CI 未確定"}[verdict]
        run = f"（CI run {run_id}）" if run_id else ""
        self.status(f"レビュー段待ち：PR #{last['pr']}、head `{head[:7]}`、{text}{run}")
        return f"await_review:{verdict}"


def dispatch(number, config_dir, repo_dir, now=None):
    d = Dispatcher(number, config_dir, repo_dir, now)
    try:
        return d.run()
    except Exception as e:  # cannot judge -> needs-human
        d.labels = getattr(d, "labels", set())
        d.comments = getattr(d, "comments", [])
        d.stop("error", f"dispatcher failed: {type(e).__name__}: {common.redact(str(e), common.secret_values())[:800]}")
        raise


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--issue", required=True, type=int)
    p.add_argument("--config", required=True, help=".ai-flow directory of main")
    p.add_argument("--repo-dir", required=True, help="full-history checkout of main")
    args = p.parse_args(argv)
    print(f"action={dispatch(args.issue, args.config, args.repo_dir)}")


if __name__ == "__main__":
    main()
