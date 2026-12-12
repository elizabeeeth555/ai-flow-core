"""Agent job. Subcommands, one per workflow step:
  prepare  render the prompt (GitHub read token, no agent token)
  agent    run the agent, make the patch, redact the logs (agent token, no GitHub token)
  test     run the tests on a copy of the tree as an unprivileged user (no tokens at all)
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402
import run_agent  # noqa: E402
from adapters import claude_code  # noqa: E402

GIT_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]


def git(args, cwd, env=None, binary=False):
    p = subprocess.run(["git", *GIT_SAFE, *args], cwd=cwd, capture_output=True,
                       env={**os.environ, **(env or {})})
    if p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {p.stderr.decode(errors='replace')[:500]}")
    return p.stdout if binary else p.stdout.decode(errors="replace")


def output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    for k, v in values.items():
        print(f"{k}={v}")
        if path:
            with open(path, "a") as f:
                f.write(f"{k}={v}\n")


def git_state(gitdir):
    """Digest of what a session must not touch: HEAD, refs, config, hooks."""
    h = hashlib.sha256()
    for top in ("HEAD", "config", "packed-refs", "refs", "hooks"):
        path = os.path.join(gitdir, top)
        files = [path] if os.path.isfile(path) else sorted(
            os.path.join(d, n) for d, _, names in os.walk(path) for n in names)
        for f in files:
            h.update(os.path.relpath(f, gitdir).encode() + b"\0" + open(f, "rb").read() + b"\0")
    return h.hexdigest()


def flow_sha():
    """The commit of main fixed by the lock (set by the workflow)."""
    return os.environ.get("AI_FLOW_SHA") or os.environ.get("GITHUB_SHA")


def result_skeleton(args, flow, **extra):
    return {"interface_version": 1, "run_id": f"issue-{args.issue}-{args.stage}-{os.environ.get('GITHUB_RUN_ID', 'local')}",
            "role": args.stage, "status": None, "detail": None,
            "inputs": {"flow_sha": flow_sha(), "central_sha": flow["central"]["sha"]}, **extra}


# ---------------------------------------------------------------- prepare

def review_findings(pr, head):
    """Review comments of the pipeline that asked for a fix. head=None: the newest round, whatever its head."""
    found = [m for m in common.parse_review_markers(gh_client.comments(pr), gh_client.BOT)
             if m.get("verdict") == "needs-fix" and (head is None or m.get("reviewed-sha") == head)]
    if head is None and found:
        found = [m for m in found if m["reviewed-sha"] == found[-1]["reviewed-sha"]]
    return "\n\n".join(common.strip_post_tag(m["_body"]).split("\n", 1)[1] for m in found)


def prepare(args):
    flow = common.load_config(f"{args.config}/config/flow.yml")
    role = common.load_config(f"{args.config}/roles/{args.stage}.yml")
    agent = common.load_config(f"{args.config}/agents/claude-code.yml")
    out = os.path.join(args.run_dir, "out")
    os.makedirs(out, exist_ok=True)
    base_sha = git(["rev-parse", "HEAD"], args.workdir).strip()
    branch = common.branch_name(args.issue)
    comments = gh_client.comments(args.issue)
    bot_bodies = [c["body"] for c in comments if c["login"] == gh_client.BOT]
    markers = common.parse_markers(bot_bodies)

    def finished(bodies):
        return [m for m in common.parse_markers(bodies) if m.get("name") in ("implement", "fix")
                and m.get("status") == "done" and m.get("head")]
    done = finished(bot_bodies)
    # flow:resume writes a round-reset (dispatcher.py); an implement finished before it was reopened for a rebuild,
    # so only the stages after the latest reset count for the "implement already done" check.
    reset = max((i for i, b in enumerate(bot_bodies) if b.startswith("<!-- ai-flow:round-reset")), default=-1)
    done_since_reset = finished(bot_bodies[reset + 1:])
    # The dispatcher numbers the round when it starts a stage; a stage it did not start does not run.
    started = markers[-1] if markers else {}
    if (started.get("name"), started.get("status")) != (args.stage, "started"):
        started = {}
    meta = {"stage": args.stage, "issue": args.issue, "base_sha": base_sha, "branch": branch,
            "round": int(started["round"]) if started.get("round") else None,
            "config_sha": started.get("config-sha")}
    result = result_skeleton(args, flow)

    def stop(status, detail):
        result.update(status=status, detail=detail)
        common.write_json(f"{out}/result.json", result)
        common.write_json(f"{out}/meta.json", meta)
        output(proceed="false", base_sha=base_sha, round=meta["round"])

    if meta["round"] is None:
        return stop("error", "precondition: the dispatcher has not started this stage")
    issue = gh_client.issue(args.issue)
    if issue["state"] != "open":  # cancelled (design 7.2): publish writes nothing and frees the queue
        return stop("issue_closed", "the issue is closed")
    locks = common.parse_locks(comments)
    if len(locks) != 1 or locks[0][0] != gh_client.BOT:
        return stop("error", "precondition: the issue needs exactly one lock written by the workflow")
    lock = locks[0][1]
    expires = flow.get("token_expires_on")
    if expires:
        left = (datetime.date.fromisoformat(expires) - datetime.date.today()).days
        if left < flow["token_min_days_left"]:
            return stop("token_expiring", f"{left} days left")
    body = common.normalize_body(issue["body"])
    meta["title"] = issue["title"]
    meta["issue_sha256"] = common.sha256(body)
    if meta["issue_sha256"] != lock.get("issue-sha256"):
        return stop("hash_mismatch", "the issue body changed after the lock")
    failures, info = gates.issue_gate(issue, flow, args.config_repo, os.environ["GITHUB_REPOSITORY"].split("/")[0])
    failures += gates.lock_mismatches(lock, info) if not failures else []
    if failures:
        return stop("error", "precondition: " + "; ".join(failures))
    ids, spec_path, spec_sha = info["ids"], info["spec_path"], info["spec_sha"]
    allowed, excerpts = info["allowed"], info["excerpts"]
    meta.update(allowed=allowed, spec_sha=spec_sha)
    if args.stage == "implement" and done_since_reset:
        return stop("error", "precondition: implement already done for this issue")
    if args.stage in ("fix", "review") and not done:
        return stop("error", f"precondition: {args.stage} without a finished implement stage")

    values = {
        "issue_body": body, "issue_sha256": meta["issue_sha256"], "spec_path": spec_path, "spec_sha": spec_sha,
        "spec_excerpt": "\n\n".join(excerpts), "work_scope": "\n".join(f"- {p}" for p in allowed),
        "forbidden_paths": "\n".join(f"- {p}" for p in flow["forbidden_paths"]),
        "status_area": f"{spec_path} の各仕様IDの節にある <!-- impl-status:start --> と <!-- impl-status:end --> の間",
    }
    tier = role["model_tier"]
    if args.stage == "review":
        if done[-1].get("head") != base_sha or not done[-1].get("pr"):
            return stop("error", "precondition: the branch head is not the commit the stage pushed")
        pr = int(done[-1]["pr"])
        diff = gates.pr_diff(args.workdir, "origin/main", base_sha)
        previous = review_findings(pr, None)
        values.update(
            pr_diff=diff["text"], changed_files="\n".join(f"- {p}" for _, p in diff["changes"]),
            previous_findings=previous or "なし（初回のレビュー）")
        tier = started.get("tier") or tier
        meta.update(head=base_sha, pr=pr, rereview=bool(previous),
                    forced_subreview=started.get("subreview") == "required")

    if args.stage == "fix":
        log, source = None, None
        cause = started.get("cause")
        if cause == "review":
            log, source = review_findings(int(done[-1]["pr"]), base_sha), "review"
            if not log:
                return stop("error", "precondition: no review asking for a fix on the branch head")
        elif cause != "ci" and done[-1].get("test") == "fail":
            for body_ in reversed(gh_client.bot_comments(args.issue)):
                if body_.startswith("<!-- ai-flow:test-log"):
                    log, source = common.strip_post_tag(body_).split("\n", 1)[1], "test"
                    break
        if log is None and source != "review":
            log = gh_client.failed_ci_log(flow["ci"]["workflow"], base_sha)
            source = "ci"
        if log is None:
            return stop("error", "precondition: no failed test or CI log for the branch head")
        merge_base = git(["merge-base", "HEAD", flow_sha() or "origin/main"], args.workdir).strip()
        files = git(["diff", "--name-only", "--no-renames", merge_base, "HEAD"], args.workdir).split()
        values.update(failure_log=common.clip(log, flow["failure_log_max_bytes"]), failure_source=source,
                      target_files="\n".join(f"- {p}" for p in files),
                      previous_diff=git(["diff", "--no-renames", merge_base, "HEAD"], args.workdir))
        meta["cause"] = source

    template = open(f"{args.config}/{role['prompt']}", encoding="utf-8").read()
    # single pass, so that text inside an inserted value is never expanded again
    prompt = re.sub(r"\{\{(\w+)\}\}", lambda m: str(values[m.group(1)]), template)
    size = len(prompt.encode())
    if size > flow["prompt_max_bytes"][args.stage]:
        return stop("input_too_large", f"{size} bytes")
    open(f"{out}/prompt.md", "w", encoding="utf-8").write(prompt)
    higher = agent["models"].get("top") if args.stage == "review" and tier != "top" else None
    common.write_json(f"{args.run_dir}/task.json", {
        "interface_version": 1, "run_id": result["run_id"], "role": args.stage, "model_tier": tier,
        "model": agent["models"][tier], "escalate_model": higher, "cli_version": agent["cli_version"], "family": agent["family"],
        "profile": role["profile"], "limits": role["limits"], "result_schema": role["result_schema"],
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()})
    shutil.copytree(os.path.join(args.workdir, ".git"), os.path.join(args.run_dir, "pristine.git"), symlinks=True)
    common.write_json(f"{out}/meta.json", meta)
    output(proceed="true", base_sha=base_sha, round=meta["round"])


# ---------------------------------------------------------------- agent

def make_patch(run_dir, workdir):
    """Uses the copy of .git taken before the session, so nothing the session wrote into .git is executed."""
    env = {"GIT_DIR": os.path.abspath(f"{run_dir}/pristine.git"), "GIT_WORK_TREE": os.path.abspath(workdir)}
    git(["add", "-A"], workdir, env)
    return git(["diff", "--cached", "--binary", "--no-renames", "HEAD"], workdir, env, binary=True)


def agent(args):
    out = os.path.join(args.run_dir, "out")
    task = json.load(open(f"{args.run_dir}/task.json"))
    flow = common.load_config(f"{args.config}/config/flow.yml")
    schema = json.load(open(f"{ROOT}/schemas/{task['result_schema']}.schema.json"))
    secrets = common.secret_values()
    binary = args.claude or claude_code.which()
    before = git_state(f"{args.workdir}/.git")
    r, payload, attempts, retried = run_agent.run(
        binary=binary, model=task["model"], profile=task["profile"], max_turns=task["limits"]["max_turns"],
        timeout_sec=task["limits"]["timeout_sec"], prompt=open(f"{out}/prompt.md", encoding="utf-8").read(),
        workdir=args.workdir, schema=schema, escalate_model=task.get("escalate_model"))
    status, detail, patch = r["status"], r["detail"], b""
    version = claude_code.cli_version(binary)
    tier, model = task["model_tier"], task["model"]
    if retried == "tier_escalation":
        tier, model = "top", task["escalate_model"]
    if git_state(f"{args.workdir}/.git") != before:
        status, detail = "head_moved", None
    elif task["role"] == "review":
        if make_patch(args.run_dir, args.workdir):  # the reviewer must leave the tree as it was
            status, detail = "error", "review_changed_the_tree"
    elif status == "ok" and payload["outcome"] == "cannot_fix":
        status, detail = "cannot_fix", None  # nothing is applied or tested; the dispatcher stops the issue
    elif status == "ok":
        patch = make_patch(args.run_dir, args.workdir)
        if any(s.encode() in patch for s in secrets) or common.TOKEN_SHAPE.search(patch.decode(errors="replace")):
            status, detail, patch = "error", "secret_in_patch", b""
        elif not patch:
            status = "empty_diff"
    open(f"{out}/patch.diff", "wb").write(patch)
    raw = "\n\n".join(f"=== attempt {i + 1} ===\n{a['raw']}" for i, a in enumerate(attempts))
    open(f"{out}/raw.log", "w", encoding="utf-8").write(common.redact(raw, secrets))

    def total(key):
        values = [a["metrics"][key] for a in attempts if a["metrics"][key] is not None]
        return round(sum(values), 1) if values else None

    keys = ("turns", "duration_sec", "input_tokens", "cache_creation_tokens", "cache_read_tokens", "output_tokens")
    result = result_skeleton(args, flow)
    result.update(
        status=status, detail=detail, payload=payload, logs={"raw": "raw.log"},
        agent={"name": "claude-code", "cli_version": version, "family": task["family"], "tier": tier,
               "model": model, "models_used": sorted({m for a in attempts for m in a["metrics"]["models"]})},
        metrics={**{k: total(k) for k in keys}, "retried": retried, "initial_tier": task["model_tier"],
                 "attempts": len(attempts)})
    result["inputs"]["prompt_sha256"] = task["prompt_sha256"]
    # every string that leaves this step goes through redaction
    open(f"{out}/result.json", "w", encoding="utf-8").write(
        common.redact(json.dumps(result, ensure_ascii=False, indent=2), secrets))
    prompt = open(f"{out}/prompt.md", encoding="utf-8").read()
    open(f"{out}/prompt.md", "w", encoding="utf-8").write(common.redact(prompt, secrets))
    print(f"agent status={status} detail={detail}")
    output(status=status, patch_sha256=hashlib.sha256(patch).hexdigest())


# ---------------------------------------------------------------- test

def test(args):
    """AI-written code runs here. As another user it cannot reach the runner process, which holds the job's secrets."""
    flow = common.load_config(f"{args.config}/config/flow.yml")
    os.makedirs(args.test_out, exist_ok=True)
    copy = tempfile.mkdtemp(prefix="ai-test-")
    shutil.copytree(args.workdir, copy, dirs_exist_ok=True, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    clean = ["env", "-i", "PATH=/usr/bin:/bin", f"HOME={copy}", "LANG=C.UTF-8"]
    command = [*clean, *flow["test"]["command"]]
    user = args.test_user
    if user:
        if subprocess.run(["id", user], capture_output=True).returncode != 0:
            subprocess.run(["sudo", "useradd", "--no-create-home", "--shell", "/usr/sbin/nologin", user], check=True)
        subprocess.run(["sudo", "chown", "-R", f"{user}:", copy], check=True)
        command = ["sudo", "-u", user, *command]
        if args.isolate_network == "true":
            command = ["sudo", "unshare", "--net", "--", "sh", "-c", 'ip link set lo up && exec "$@"', "sh", *command]
    elif args.isolate_network == "true":
        raise SystemExit("network isolation needs --test-user")
    log_path = f"{args.test_out}/test.log"
    with open(log_path, "wb") as log:
        try:
            code = subprocess.run(command, cwd=copy, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=flow["test"]["timeout_sec"]).returncode
        except subprocess.TimeoutExpired:
            code = 124
    if user:
        subprocess.run(["sudo", "pkill", "-KILL", "-u", user])
    text = open(log_path, "rb").read(2_000_000).decode(errors="replace")
    open(log_path, "w", encoding="utf-8").write(common.redact(text, common.secret_values()))
    common.write_json(f"{args.test_out}/test.json", {"exit_code": code, "passed": code == 0,
                                                     "network_isolated": args.isolate_network == "true"})
    print(f"tests exit={code}")


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["prepare", "agent", "test"])
    p.add_argument("--stage", choices=["implement", "fix", "review"])
    p.add_argument("--issue", type=int)
    p.add_argument("--config", required=True, help=".ai-flow directory taken from main, outside the work tree")
    p.add_argument("--config-repo", help="checkout of main with full history (to read the pinned SPEC)")
    p.add_argument("--workdir", required=True)
    p.add_argument("--run-dir")
    p.add_argument("--claude")
    p.add_argument("--test-out")
    p.add_argument("--test-user", default="")
    p.add_argument("--isolate-network", default="false", choices=["true", "false"])
    args = p.parse_args(argv)
    {"prepare": prepare, "agent": agent, "test": test}[args.command](args)


if __name__ == "__main__":
    main()
