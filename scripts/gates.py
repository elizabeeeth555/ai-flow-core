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


# ---------------------------------------------------------------- PR diff: tier, sub-review, strict paths

SENSITIVE = {
    "auth": r"auth(?!or)|login|passw|認証",
    "key": r"api[_-]?key|secret|token|credential|private[_-]?key|APIキー|秘密鍵",
    "billing": r"payment|billing|invoice|課金|決済",
    "pii": r"e-?mail|phone|personal[_-]?(data|info)|個人情報|メールアドレス|住所|電話番号",
}
TIER_SENSITIVE = ("auth", "key", "billing")  # personal data triggers the sub-review, not the top tier (design 5.12)
STRICT_ALWAYS = (".github/workflows/*", ".claude/*", ".ai-flow/*")  # configuration can add, never remove


def _match(path, patterns):
    return any(fnmatch.fnmatch(path, p) for p in patterns)


def pr_diff(repo_dir, base_ref, head):
    """What the PR changes, from git (merge base of `base_ref` and `head`). Renames count as delete + add."""
    def out(*args):
        p = _git(repo_dir, *args)
        if p.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {p.stderr[:300]}")
        return p.stdout

    base = out("merge-base", base_ref, head).strip()
    fields = out("diff", "--name-status", "--no-renames", "-z", base, head).split("\0")
    lines = {}
    for row in out("diff", "--numstat", "--no-renames", "-z", base, head).split("\0"):
        if row:
            added, deleted, path = row.split("\t", 2)
            lines[path] = sum(int(x) for x in (added, deleted) if x.isdigit())

    def reader(ref):
        def read(path):
            p = _git(repo_dir, "show", f"{ref}:{path}")
            return p.stdout if p.returncode == 0 else None
        return read

    return {"base": base, "head": head, "changes": list(zip(fields[0::2], fields[1::2])), "lines": lines,
            "text": out("diff", "--no-renames", base, head), "old": reader(base), "new": reader(head)}


def spec_changes(diff, flow):
    """SPEC files changed outside their status area."""
    return [path for status, path in diff["changes"] if _match(path, flow["spec_paths"])
            and not (status == "M" and status_only_change(diff["old"](path), diff["new"](path)))]


def classify(diff, flow):
    paths = [path for _, path in diff["changes"]]
    counted = [p for p in paths if not _match(p, flow.get("count_exclude", []))]
    touched = "\n".join(paths + [x[1:] for x in diff["text"].split("\n")
                                 if x[:1] in "+-" and not x.startswith(("+++ ", "--- "))])
    patterns = flow.get("sensitive_patterns", SENSITIVE)
    limits = flow.get("review_thresholds", {})
    total = sum(diff["lines"].get(p, 0) for p in counted)
    return {"files": len(counted), "lines": total,
            "large": len(counted) >= limits.get("files", 5) or total > limits.get("lines", 300),
            "spec": spec_changes(diff, flow),
            "design": [p for p in paths if _match(p, flow.get("design_paths", []))],
            "sensitive": sorted(name for name, rx in patterns.items() if re.search(rx, touched, re.I))}


def review_tier(info):
    top = info["spec"] or info["large"] or set(info["sensitive"]) & set(TIER_SENSITIVE)
    return "top" if top else "standard"


def subreview_reasons(info, *, confidence_low=False, forced=False):
    """Empty list means no sub-review."""
    reasons = []
    if info["spec"] or info["design"]:
        reasons.append("spec")
    if info["large"]:
        reasons.append("size")
    if info["sensitive"]:
        reasons.append("sensitive:" + "+".join(info["sensitive"]))
    if forced:
        reasons.append("dispatcher")
    if confidence_low:
        reasons.append("confidence_low")
    return reasons


def strict_files(diff, flow):
    patterns = [*STRICT_ALWAYS, *flow.get("strict_paths", [])]
    return sorted({path for _, path in diff["changes"] if _match(path, patterns)} | set(spec_changes(diff, flow)))


# ---------------------------------------------------------------- merge gate (design 4.3)

def merge_decision(*, flow, diff, pr, lock_sha, allowed, reviews, forced_subreview, ci, bot):
    """reviews: review markers on the PR, oldest first. ci: (verdict, run_id) of the PR head.
    Returns (result, checks); result is go|strict|gate_ng|conflict|ci_pending|ci_unconfirmed|ci_fail|yaml_mismatch.
    Strict is only reported when every other condition holds."""
    head, checks = pr["head"]["sha"], []

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))
        return ok

    latest = {}
    for m in reviews:
        latest[m.get("role")] = m
    review = latest.get("review")
    low = bool(review and review.get("confidence") == "low")
    required = subreview_reasons(classify(diff, flow), confidence_low=low, forced=forced_subreview)
    judged = [("レビュー", review)] + ([("サブレビュー", latest.get("subreview"))] if required else [])

    check("パイプラインが作った open の PR", pr["state"] == "open" and pr["user"]["login"] == bot and diff["head"] == head)
    for name, m in judged:
        check(f"未解消の要修正なし（{name}）", m and m.get("verdict") == "ok" and m.get("unverified") == "0",
              "コメントがない" if not m else f"verdict={m.get('verdict')} unverified={m.get('unverified')}")
        check(f"OK 後の変更なし（{name}）", m and m.get("reviewed-sha") == head)
        check(f"フロー版の一致（{name}）", m and m.get("flow-sha") == lock_sha)
    if not required:
        check("サブレビュー", True, "発動条件に当たらないため不要")
    violations, _ = scope(diff["changes"], allowed, flow["forbidden_paths"], flow["spec_paths"],
                          diff["old"], diff["new"])
    check("作業範囲内", not violations, "; ".join(violations))
    failed = any(not ok for _, ok, _ in checks)
    conflict = pr.get("mergeable") is False
    check("main と競合なし", pr.get("mergeable") is True, "" if pr.get("mergeable") else f"mergeable={pr.get('mergeable')}")
    verdict, run_id = ci
    check("PR HEAD の CI 合格", verdict == "success", f"{verdict} run={run_id}")
    strict = strict_files(diff, flow)
    check("重大な変更パスに触れていない", not strict, ", ".join(strict))
    if failed or pr.get("mergeable") is None:
        return "gate_ng", checks
    if conflict:
        return "conflict", checks
    if verdict != "success":
        return {"pending": "ci_pending", "unconfirmed": "ci_unconfirmed", "failure": "ci_fail",
                "version_mismatch": "yaml_mismatch"}[verdict], checks
    return ("strict" if strict else "go"), checks


# ---------------------------------------------------------------- CI result (design 4.4.3)

def ci_definition_version(text):
    m = re.search(r"^\s*AI_FLOW_CI_VERSION:\s*(\d+)\s*$", text or "", re.M)
    return int(m.group(1)) if m else None


def ci_result(*, runs, statuses, branch, head_sha, context, definition, required_version, bot,
              expected_run=None, require_latest=False):
    """runs: workflow runs of the CI file; statuses: history of head_sha, newest first.
    Returns (verdict, run_id); verdict is success|failure|pending|unconfirmed|version_mismatch.
    The merge gate passes require_latest (the newest status of this context must agree, step 6) and
    expected_run (the run named in the stage marker, step 2)."""
    mine = [r for r in runs if r["head_sha"] == head_sha and r["head_branch"] == branch
            and r["event"] == "workflow_dispatch" and (r.get("triggering_actor") or {}).get("login") == bot]
    if not mine:
        return "unconfirmed", None
    run = max(mine, key=lambda r: r["id"])
    if expected_run and str(run["id"]) != str(expected_run):
        return ("unconfirmed" if run["status"] == "completed" else "pending"), run["id"]
    if ci_definition_version(definition) != required_version:
        return "version_mismatch", run["id"]
    for s in statuses:
        if (s["context"] == context and s["state"] != "pending"
                and (s.get("target_url") or "").endswith(f"/runs/{run['id']}")
                and (s.get("creator") or {}).get("login") == bot):
            verdict = "success" if s["state"] == "success" else "failure"
            if require_latest and verdict == "success":
                newest = next(x for x in statuses if x["context"] == context)
                if newest["state"] != "success":
                    return "unconfirmed", run["id"]
            return verdict, run["id"]
    return ("unconfirmed" if run["status"] == "completed" else "pending"), run["id"]


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (("issue", "run the Issue gate (read only)"), ("merge", "evaluate the merge gate (read only)")):
        one = sub.add_parser(name, help=text)
        one.add_argument("--issue", required=True, type=int)
        one.add_argument("--config", required=True)
        one.add_argument("--repo-dir", required=True, help="full-history checkout of main")
    args = p.parse_args(argv)
    import gh_client
    flow = common.load_config(f"{args.config}/config/flow.yml")
    if args.command == "merge":
        import merge
        result, checks, _ = merge.evaluate(args.issue, flow, args.repo_dir)
        print(json.dumps({"result": result, "checks": checks}, ensure_ascii=False, indent=1))
        return 0 if result == "go" else 1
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
