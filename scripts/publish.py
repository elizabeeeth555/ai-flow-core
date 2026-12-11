"""Publish job: verify the patch, apply it, open/update the PR, report test results, start CI, write the marker.
Never executes anything from the work tree."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402

GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=github-actions[bot]",
       "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]


def git(args, cwd):
    p = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {p.stderr[:500]}")
    return p.stdout


def push_branch(branch, cwd):
    """Push HEAD to the flow's own work branch, overwriting a stale one left by a PR closed unmerged (resume).
    Only `ai/issue-<n>` can be pushed this way; the lease pins the remote value we looked at, so a branch that
    moved in between is not overwritten."""
    if not re.fullmatch(r"ai/issue-[0-9]+", branch):
        raise RuntimeError(f"refusing to force-push {branch!r}")
    ref = f"refs/heads/{branch}"
    line = git(["ls-remote", "origin", ref], cwd).strip()
    remote = line.split()[0] if line else ""  # empty: the branch must not exist yet
    git(["push", f"--force-with-lease={ref}:{remote}", "origin", f"HEAD:{ref}"], cwd)


def read_text(path, limit=None):
    if not os.path.exists(path):
        return ""
    text = open(path, encoding="utf-8", errors="replace").read()
    return text if limit is None else common.clip(text, limit)


def run_url():
    return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{gh_client.repo()}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '0')}"


def publish_review(args, meta, result, base, finish):
    """Post the review in REVIEW_FORMAT, combine it with the sub-review and write the stage marker."""
    head, pr, round_ = meta["head"], int(meta["pr"]), meta["round"]
    if gh_client.pr(pr)["head"]["sha"] != head:
        return finish("failed", "head_moved", "the PR head moved during the review")
    sub = json.load(open(args.subreview))
    payload = result["payload"]
    if any(f["severity"] == "must-fix" for f in payload["findings"]):
        payload["verdict"] = "needs-fix"  # contradictions go to the stricter side
    agent = result.get("agent") or {}
    marker = (f"<!-- ai-flow:review role=review agent={agent.get('name')} tier={agent.get('tier')} round={round_} "
              f"verdict={payload['verdict']} confidence={payload['confidence']} unverified={len(payload['unverified'])} "
              f"reviewed-sha={head} flow-sha={base['flow_sha']} -->")
    gh_client.comment(pr, f"{marker}\n" + common.review_comment("Claude Code", head, payload, meta.get("rereview")))

    verdicts = [(payload["verdict"], len(payload["unverified"]))]
    if sub["status"] == "ok":
        verdicts.append((sub["verdict"], sub["unverified"]))
    note = {"not_required": "サブレビュー：発動条件に当たらない",
            "ok": f"サブレビュー（{sub.get('model')}）：{sub.get('verdict')}",
            "error": f"サブレビューなしで進めました（{common.one_line(sub.get('note', ''))}）",
            "limit": "サブレビュー：月の呼び出し回数上限", "input_too_large": "サブレビュー：入力が上限超過"}[sub["status"]]
    extra = (f"PR #{pr} / レビュー：{payload['verdict']}（tier {agent.get('tier')}）/ {note}"
             + (f" / 発動理由：{', '.join(sub['reasons'])}" if sub.get("reasons") else ""))
    fields = {"head": head, "pr": pr, "subreview_status": sub["status"]}
    if sub["status"] in ("limit", "input_too_large"):
        code = "subreview_limit" if sub["status"] == "limit" else "input_too_large"
        return finish("failed", code, extra, **fields)
    if any(v == "needs-fix" for v, _ in verdicts):
        return finish("done", "needs_fix", extra, **fields)
    if any(n for _, n in verdicts):
        return finish("failed", "review_unverified", extra, **fields)
    return finish("done", "ok", extra, **fields)


def publish(args):
    flow = common.load_config(f"{args.config}/config/flow.yml")
    meta = json.load(open(f"{args.artifacts}/meta.json"))
    result = json.load(open(f"{args.artifacts}/result.json"))
    issue, stage, branch = int(meta["issue"]), meta["stage"], f"ai/issue-{int(meta['issue'])}"
    if (stage, issue) != (args.stage, args.issue):
        raise RuntimeError("artifact does not belong to this run")
    base = {"name": stage, "round": meta["round"], "tier": (result.get("agent") or {}).get("tier"),
            "run_id": os.environ.get("GITHUB_RUN_ID"), "flow_sha": os.environ.get("AI_FLOW_SHA") or os.environ.get("GITHUB_SHA"),
            "central_sha": flow["central"]["sha"], "issue_sha256": meta.get("issue_sha256"), "cause": meta.get("cause"),
            "config_sha": meta.get("config_sha")}
    record = "<details><summary>result.json</summary>\n\n" + common.fenced(
        json.dumps({k: result.get(k) for k in ("status", "detail", "agent", "metrics", "inputs", "payload")},
                   ensure_ascii=False, indent=1)) + "\n</details>"

    def finish(status, code, extra="", wake=True, **fields):
        gh_client.comment(issue, f"{common.marker(**base, status=status, result=code, **fields)}\n"
                                 f"**{stage}** round {meta['round']}: `{code}` ([run]({run_url()}))\n\n{extra}\n\n{record}")
        print(f"stage result={code}")
        if wake:  # the marker is written; the dispatcher decides the next step (design 3: stages only write and wake)
            gh_client.wake_after_marker(issue)
        return 0 if status == "done" else 1

    if gh_client.issue(issue)["state"] != "open":  # cancelled (design 7.2): write nothing, free the queue
        gh_client.release_closed(issue)
        print("issue closed: nothing written")
        return 0
    if result["status"] == "cannot_fix":
        why = (result.get("payload") or {}).get("reason", "")
        return finish("done", "cannot_fix", "直せないという報告です。変更は反映していません。\n\n"
                      + common.fenced(common.clip(why, 4000)))
    if result["status"] != "ok":
        tail = read_text(f"{args.artifacts}/raw.log")[-3000:]
        return finish("failed", result["status"], f"detail: `{common.defang(str(result.get('detail')))}`\n\n"
                      + (common.fenced(tail) if tail else ""))
    if stage == "review":
        return publish_review(args, meta, result, base, finish)
    patch = open(f"{args.artifacts}/patch.diff", "rb").read()
    if hashlib.sha256(patch).hexdigest() != args.patch_sha256:
        return finish("failed", "error", "patch hash mismatch")
    if git(["rev-parse", "HEAD"], args.workdir).strip() != args.base_sha:
        return finish("failed", "error", "checkout is not the commit the agent worked on")
    git(["apply", "--index", "--binary", os.path.abspath(f"{args.artifacts}/patch.diff")], args.workdir)
    fields = git(["diff", "--cached", "--name-status", "--no-renames", "-z"], args.workdir).split("\0")
    changes = list(zip(fields[0::2], fields[1::2]))
    if not changes:
        return finish("failed", "empty_diff")

    def old(path):
        return git(["show", f"HEAD:{path}"], args.workdir)

    def new(path):
        return git(["show", f":{path}"], args.workdir)

    violations, notes = gates.scope(changes, meta["allowed"], flow["forbidden_paths"], flow["spec_paths"], old, new)
    if violations:
        code = "forbidden_path" if any(v.startswith("forbidden") for v in violations) else "scope"
        return finish("failed", code, common.fenced("\n".join(violations)))

    git(["commit", "-m", f"ai-flow: {stage} for #{issue} (round {meta['round']})"], args.workdir)
    push_branch(branch, args.workdir)
    head = git(["rev-parse", "HEAD"], args.workdir).strip()
    pr = gh_client.find_pr(branch)
    if pr is None:
        summary = (result.get("payload") or {}).get("summary", "")
        pr = gh_client.create_pr(branch, f"ai-flow: {meta['title']}", f"Refs #{issue}\n\n{common.fenced(summary)}\n\n"
                                 f"issue-sha256: `{meta['issue_sha256']}`\nspec-sha: `{meta['spec_sha']}`\n")

    tests = json.loads(read_text(f"{args.tests}/test.json") or "null")
    passed = bool(tests and tests["passed"])
    extra = f"PR #{pr} / tests: {'pass' if passed else 'fail' if tests else 'not recorded'}"
    if notes:
        extra += "\n\n" + common.fenced("\n".join(notes))
    if tests and not passed:
        log = common.clip(read_text(f"{args.tests}/test.log"), flow["failure_log_max_bytes"])
        gh_client.comment(issue, f"<!-- ai-flow:test-log head={head} exit={tests['exit_code']} -->\n{common.fenced(log)}")
    try:
        gh_client.dispatch(flow["ci"]["workflow"], branch)
    except gh_client.GhError as e:
        return finish("failed", "dispatch_failed", common.fenced(str(e)), head=head)
    # CI was dispatched: the end of the CI wakes the dispatcher, so this stage does not.
    if not tests:
        return finish("failed", "workflow_failed", extra, wake=False, head=head)
    return finish("done", "ok" if passed else "test_fail", extra, wake=False, head=head, pr=pr,
                  test="pass" if passed else "fail")


def main(argv=None):
    p = argparse.ArgumentParser()
    for name in ("config", "artifacts", "tests", "workdir", "base-sha", "patch-sha256", "subreview"):
        p.add_argument(f"--{name}", default="")
    p.add_argument("--stage", required=True, choices=["implement", "fix", "review"])
    p.add_argument("--issue", required=True, type=int)
    return publish(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
