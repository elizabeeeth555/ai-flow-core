"""Mechanical checks: `issue` (Issue gate), `scope` (work scope, forbidden paths, SPEC status area),
and the shared CI-result judgement."""
import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402

START, END = "<!-- impl-status:start -->", "<!-- impl-status:end -->"
_BLOCK = re.compile(rf"^{re.escape(START)}$(.*?)^{re.escape(END)}$", re.M | re.S)


def status_only_change(old, new):
    """True only if every difference between the two SPEC texts lies inside a status block."""
    if old is None or new is None:
        return False
    counts = {(t.count(START), t.count(END), len(_BLOCK.findall(t))) for t in (old, new)}
    if len(counts) != 1:
        return False
    starts, ends, blocks = counts.pop()
    if not (starts == ends == blocks and blocks > 0):
        return False
    return _BLOCK.sub(START + "\n" + END, old) == _BLOCK.sub(START + "\n" + END, new)


def scope(changes, allowed, forbidden, spec_paths, read_old, read_new):
    """changes: [(status, path)]. Returns (violations, notes).

    SPEC files are judged only by the status-area function: a change outside the area does not
    stop the stage here, it is reported so that it gets the strict treatment later.
    """
    violations, notes = [], []
    for status, path in changes:
        if any(fnmatch.fnmatch(path, pat) for pat in forbidden):
            violations.append(f"forbidden path: {path}")
        elif any(fnmatch.fnmatch(path, pat) for pat in spec_paths):
            if status != "M" or not status_only_change(read_old(path), read_new(path)):
                notes.append(f"spec_outside_status: {path}")
        elif path not in allowed:
            violations.append(f"outside work scope: {path}")
    return violations, notes


# ---------------------------------------------------------------- issue

def _git(repo_dir, *args):
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo_dir,
                          capture_output=True, text=True, errors="replace")


def issue_gate(issue, flow, repo_dir, owner, main_ref="HEAD"):
    """Returns (failures, info). `repo_dir` is a full-history checkout whose `main_ref` is main."""
    failures = []
    body = common.normalize_body(issue.get("body"))
    info = {"issue_sha256": common.sha256(body), "core_sha256": common.core_sha256(body)}
    if issue.get("state") != "open":
        failures.append("issue is not open")
    author = (issue.get("user") or {}).get("login")
    if author not in flow.get("issue_authors", [owner]):
        failures.append(f"author is not allowed: {author}")
    for title in common.REQUIRED_SECTIONS:
        if not common.section(body, title):
            failures.append(f"required section is missing or empty: {title}")
    allowed = common.work_scope(body)
    info["allowed"] = allowed
    if not allowed:
        failures.append("work scope lists no file (use \"- `path`\")")
    for path in allowed:
        parts = path.split("/")
        if path.startswith("/") or ".." in parts or "." in parts:
            failures.append(f"work scope has an unusable path: {path}")
        elif any(fnmatch.fnmatch(path, pat) for pat in flow["forbidden_paths"]):
            failures.append(f"work scope contains a forbidden path: {path}")
    ref = common.spec_reference(body)
    if not ref or not ref[0]:
        failures.append("spec ids and the pinned SPEC reference are not readable")
        return failures, info
    ids, spec_path, spec_sha = ref
    info.update(ids=ids, spec_path=spec_path, spec_sha=spec_sha)
    if spec_path not in flow["spec_paths"]:
        failures.append(f"not a SPEC file of this repository: {spec_path}")
        return failures, info
    full = _git(repo_dir, "rev-parse", "--verify", "--quiet", f"{spec_sha}^{{commit}}")
    if full.returncode != 0 or _git(repo_dir, "merge-base", "--is-ancestor", full.stdout.strip(), main_ref).returncode != 0:
        failures.append(f"pinned commit is not on main: {spec_sha}")
        return failures, info
    info["spec_sha"] = full.stdout.strip()
    spec = _git(repo_dir, "show", f"{info['spec_sha']}:{spec_path}")
    if spec.returncode != 0:
        failures.append(f"SPEC file not found at the pinned commit: {spec_path}")
        return failures, info
    excerpts = {i: common.spec_excerpt(spec.stdout, i) for i in ids}
    failures += [f"spec id not found at the pinned commit: {i}" for i, text in excerpts.items() if not text]
    info["excerpts"] = [text for text in excerpts.values() if text]
    return failures, info


def lock_mismatches(lock, info):
    """Compare a recorded lock with the Issue as it is now."""
    return [f"{name} differs from the lock" for name, key in
            (("issue-sha256", "issue_sha256"), ("core-sha256", "core_sha256"), ("spec-sha", "spec_sha"))
            if lock.get(name) != info.get(key)]


# ---------------------------------------------------------------- CI result (design 4.4.3)

def ci_definition_version(text):
    m = re.search(r"^\s*AI_FLOW_CI_VERSION:\s*(\d+)\s*$", text or "", re.M)
    return int(m.group(1)) if m else None


def ci_result(*, runs, statuses, branch, head_sha, context, definition, required_version, bot):
    """runs: workflow runs of the CI file; statuses: history of head_sha, newest first.
    Returns (verdict, run_id); verdict is success|failure|pending|unconfirmed|version_mismatch.
    The newest-status comparison needed by the merge gate is not done here (no merge stage yet)."""
    mine = [r for r in runs if r["head_sha"] == head_sha and r["head_branch"] == branch
            and r["event"] == "workflow_dispatch" and (r.get("triggering_actor") or {}).get("login") == bot]
    if not mine:
        return "unconfirmed", None
    run = max(mine, key=lambda r: r["id"])
    if ci_definition_version(definition) != required_version:
        return "version_mismatch", run["id"]
    for s in statuses:
        if (s["context"] == context and s["state"] != "pending"
                and (s.get("target_url") or "").endswith(f"/runs/{run['id']}")
                and (s.get("creator") or {}).get("login") == bot):
            return ("success" if s["state"] == "success" else "failure"), run["id"]
    return ("unconfirmed" if run["status"] == "completed" else "pending"), run["id"]


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    one = sub.add_parser("issue", help="run the Issue gate (read only)")
    one.add_argument("--issue", required=True, type=int)
    one.add_argument("--config", required=True)
    one.add_argument("--repo-dir", required=True)
    args = p.parse_args(argv)
    import gh_client
    flow = common.load_config(f"{args.config}/config/flow.yml")
    issue = gh_client.issue(args.issue)
    failures, info = issue_gate(issue, flow, args.repo_dir, gh_client.repo().split("/")[0])
    locks = [f for login, f in common.parse_locks(gh_client.comments(args.issue)) if login == gh_client.BOT]
    if locks:
        failures += lock_mismatches(locks[0], info)
    info.pop("excerpts", None)
    print(json.dumps({"passed": not failures, "failures": failures, "info": info}, ensure_ascii=False, indent=1))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
