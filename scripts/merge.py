"""Merge stage. Judges the merge gate and writes the stage marker; labels and the next stage are the dispatcher's.
With auto_merge=false a GO is only reported. Nothing from the PR is executed (git is used to read the diff)."""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402


def read_pr(number, sleep=time.sleep):
    """`mergeable` is computed lazily by GitHub; ask again while it is unknown."""
    for attempt in range(6):
        pr = gh_client.pr(number)
        if pr.get("mergeable") is not None or pr["state"] != "open" or attempt == 5:
            return pr
        sleep(5)


def read_state(issue_number):
    comments = gh_client.comments(issue_number)
    markers = common.parse_markers([c["body"] for c in comments if c["login"] == gh_client.BOT])
    locks = common.parse_locks(comments)
    if len(locks) != 1 or locks[0][0] != gh_client.BOT:
        raise RuntimeError("the issue needs exactly one lock written by the workflow")
    done = [m for m in markers if m.get("name") in ("implement", "fix") and m.get("status") == "done" and m.get("pr")]
    if not done:
        raise RuntimeError("no finished implement stage with a PR")
    return markers, locks[0][1], int(done[-1]["pr"])


def evaluate(issue_number, flow, repo_dir, ci_run=None, main_ref="origin/main"):
    """Returns (result, checks, facts). Read only."""
    markers, lock, number = read_state(issue_number)
    pr = read_pr(number)
    head, branch = pr["head"]["sha"], common.branch_name(issue_number)
    issue = gh_client.issue(issue_number)
    failures, info = gates.issue_gate(issue, flow, repo_dir, gh_client.repo().split("/")[0], main_ref)
    failures += gates.lock_mismatches(lock, info) if not failures else []
    if failures or pr["head"]["ref"] != branch:
        note = "; ".join(failures) or f"unexpected PR branch {pr['head']['ref']}"
        return "gate_ng", [("元 Issue と lock", False, note)], {"pr": number, "head": head}
    ci_config = flow["ci"]
    ci = gates.ci_result(
        runs=gh_client.workflow_runs(ci_config["workflow"], f"head_sha={head}&per_page=50"),
        statuses=gh_client.statuses(head), branch=branch, head_sha=head, context=ci_config["context"],
        definition=gh_client.file_at(f".github/workflows/{ci_config['workflow']}", head),
        required_version=ci_config["version"], bot=gh_client.BOT, expected_run=ci_run, require_latest=True)
    forced = any(m.get("name") == "review" and m.get("subreview") == "required" for m in markers)
    result, checks = gates.merge_decision(
        flow=flow, diff=gates.pr_diff(repo_dir, main_ref, head), pr=pr, lock_sha=lock["flow-sha"],
        allowed=info["allowed"], reviews=common.parse_review_markers(gh_client.comments(number), gh_client.BOT),
        forced_subreview=forced, ci=ci, bot=gh_client.BOT)
    return result, checks, {"pr": number, "head": head, "base": pr["base"]["sha"], "ci_run": ci[1], "ci": ci[0],
                            "lock": lock, "markers": markers}


def table(checks):
    return "\n".join(f"- {'✅' if ok else '❌'} {name}" + (f"：{common.one_line(note)}" if note else "")
                     for name, ok, note in checks)


def cancelled(issue):
    """A closed Issue is a cancellation (design 7.2): the stage writes nothing, merges nothing, and frees the queue."""
    if gh_client.issue(issue)["state"] == "open":
        return False
    gh_client.release_closed(issue)
    print("issue closed: nothing written, nothing merged")
    return True


def stage(issue, flow, repo_dir):
    if cancelled(issue):
        return 0
    markers, lock, _ = read_state(issue)
    started = markers[-1] if markers else {}
    if (started.get("name"), started.get("status")) != ("merge", "started"):
        raise RuntimeError("the dispatcher has not started this stage")
    result, checks, facts = evaluate(issue, flow, repo_dir, started.get("ci-run"))
    if cancelled(issue):  # closed while the gate ran (the gate itself would say NO-GO)
        return 0
    restart = None
    if result == "ci_unconfirmed":  # restart CI once per head, then give up (design 3 #16)
        if any(m.get("name") == "merge" and m.get("ci-restart") and m.get("head") == facts["head"] for m in markers):
            result = "ci_unreported"
        else:
            gh_client.dispatch(flow["ci"]["workflow"], common.branch_name(issue))
            result, restart = "ci_pending", 1
    auto = common.auto_merge(flow)
    if result == "go" and auto:  # re-read right before merging (design 4.3, decision D)
        again, checks, now = evaluate(issue, flow, repo_dir, facts["ci_run"])
        if cancelled(issue):  # the last look before the merge (design 4.3)
            return 0
        if (again, now["head"]) != ("go", facts["head"]):
            result = "gate_ng"
        elif now["base"] != facts["base"] and evaluate(issue, flow, repo_dir, facts["ci_run"])[0] != "go":
            result = "gate_ng"
        else:
            gh_client.merge_pr(facts["pr"], facts["head"])
            result = "merged"
    elif result == "go":
        result = "go_pending"
    marker = common.marker(
        name="merge", status="done", result=result, round=started.get("round"), head=facts["head"], pr=facts["pr"],
        ci_run=None if restart else facts.get("ci_run"), ci_restart=restart, run_id=os.environ.get("GITHUB_RUN_ID"),
        flow_sha=lock["flow-sha"], config_sha=started.get("config-sha"), central_sha=flow["central"]["sha"])
    title = {"go_pending": f"GO：マージ条件はすべて満たしています。`auto_merge: false` のためマージしていません。"
                           f"PR #{facts['pr']} を確認してマージしてください。",
             "merged": f"GO：PR #{facts['pr']} をマージしました。",
             "strict": f"重大な変更を含むため自動マージしません。PR #{facts['pr']} を確認してマージしてください。",
             "ci_pending": "CI の結果がまだ確定していません。"}.get(result, f"NO-GO：PR #{facts['pr']}")
    try:
        gh_client.comment(issue, f"{marker}\n**merge** `{result}`\n\n{title}\n\n対象 head `{facts['head'][:7]}`\n\n{table(checks)}")
    except gh_client.GhError as e:
        if result != "merged":
            raise
        # Failing the job would record `workflow_failed` on merged work. The dispatcher reads the PR instead.
        print(f"::warning::PR #{facts['pr']} is merged but the marker was not written: {common.one_line(e)}")
    print(f"stage result={result}")
    if result != "ci_pending":  # ci_pending: the CI restarted above wakes the dispatcher when it ends
        gh_client.wake_after_marker(issue)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--issue", required=True, type=int)
    p.add_argument("--config", required=True)
    p.add_argument("--repo-dir", required=True, help="full-history checkout (origin/main and the PR head)")
    args = p.parse_args(argv)
    flow = common.load_config(f"{args.config}/config/flow.yml")
    return stage(args.issue, flow, args.repo_dir)


if __name__ == "__main__":
    sys.exit(main())
