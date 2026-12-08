"""Publish job: verify the patch, apply it, open/update the PR, report test results, start CI, write the marker.
Never executes anything from the work tree."""
import argparse
import hashlib
import json
import os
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


def read_text(path, limit=None):
    if not os.path.exists(path):
        return ""
    text = open(path, encoding="utf-8", errors="replace").read()
    return text if limit is None else common.clip(text, limit)


def run_url():
    return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{gh_client.repo()}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '0')}"


def publish(args):
    flow = common.load_config(f"{args.config}/config/flow.yml")
    meta = json.load(open(f"{args.artifacts}/meta.json"))
    result = json.load(open(f"{args.artifacts}/result.json"))
    issue, stage, branch = int(meta["issue"]), meta["stage"], f"ai/issue-{int(meta['issue'])}"
    if (stage, issue) != (args.stage, args.issue):
        raise RuntimeError("artifact does not belong to this run")
    base = {"name": stage, "round": meta["round"], "tier": (result.get("agent") or {}).get("tier"),
            "run_id": os.environ.get("GITHUB_RUN_ID"), "flow_sha": os.environ.get("AI_FLOW_SHA") or os.environ.get("GITHUB_SHA"),
            "central_sha": flow["central"]["sha"], "issue_sha256": meta.get("issue_sha256"), "cause": meta.get("cause")}
    record = "<details><summary>result.json</summary>\n\n" + common.fenced(
        json.dumps({k: result.get(k) for k in ("status", "detail", "agent", "metrics", "inputs", "payload")},
                   ensure_ascii=False, indent=1)) + "\n</details>"

    def finish(status, code, extra="", **fields):
        gh_client.comment(issue, f"{common.marker(**base, status=status, result=code, **fields)}\n"
                                 f"**{stage}** round {meta['round']}: `{code}` ([run]({run_url()}))\n\n{extra}\n\n{record}")
        print(f"stage result={code}")
        return 0 if status == "done" else 1

    if gh_client.issue(issue)["state"] != "open":
        return finish("failed", "issue_closed")
    if result["status"] == "cannot_fix":
        why = (result.get("payload") or {}).get("reason", "")
        return finish("done", "cannot_fix", "直せないという報告です。変更は反映していません。\n\n"
                      + common.fenced(common.clip(why, 4000)))
    if result["status"] != "ok":
        tail = read_text(f"{args.artifacts}/raw.log")[-3000:]
        return finish("failed", result["status"], f"detail: `{common.defang(str(result.get('detail')))}`\n\n"
                      + (common.fenced(tail) if tail else ""))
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
    git(["push", "origin", f"HEAD:refs/heads/{branch}"], args.workdir)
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
    if not tests:
        return finish("failed", "workflow_failed", extra, head=head)
    return finish("done", "ok" if passed else "test_fail", extra, head=head, pr=pr, test="pass" if passed else "fail")


def main(argv=None):
    p = argparse.ArgumentParser()
    for name in ("config", "artifacts", "tests", "workdir", "base-sha", "patch-sha256"):
        p.add_argument(f"--{name}", default="")
    p.add_argument("--stage", required=True, choices=["implement", "fix"])
    p.add_argument("--issue", required=True, type=int)
    return publish(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
