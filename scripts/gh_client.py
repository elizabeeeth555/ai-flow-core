"""Thin wrapper around `gh`. Every GitHub operation of the flow goes through here."""
import json
import os
import subprocess

BOT = "github-actions[bot]"


class GhError(RuntimeError):
    pass


def _gh(args, stdin=None):
    p = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True)
    if p.returncode != 0:
        raise GhError(f"gh {' '.join(args[:3])} failed: {p.stderr.strip()[:500]}")
    return p.stdout


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def issue(number):
    return json.loads(_gh(["api", f"repos/{repo()}/issues/{int(number)}"]))


def bot_comments(number):
    """Bodies of the comments posted by the workflow token, oldest first."""
    out = _gh(["api", "--paginate", f"repos/{repo()}/issues/{int(number)}/comments?per_page=100",
               "--jq", f'.[] | select(.user.login == "{BOT}") | .body | @json'])
    return [json.loads(line) for line in out.splitlines() if line]


def comment(number, body):
    _gh(["api", "-X", "POST", f"repos/{repo()}/issues/{int(number)}/comments", "--input", "-"],
        stdin=json.dumps({"body": body}))


def find_pr(branch):
    owner = repo().split("/")[0]
    found = json.loads(_gh(["api", f"repos/{repo()}/pulls?state=open&head={owner}:{branch}"]))
    return found[0]["number"] if found else None


def create_pr(branch, title, body, label="ai-generated"):
    url = _gh(["pr", "create", "-R", repo(), "--base", "main", "--head", branch,
               "--title", title, "--body-file", "-"], stdin=body).strip()
    number = int(url.rsplit("/", 1)[1])
    _gh(["label", "create", label, "-R", repo(), "--force"])
    _gh(["api", "-X", "POST", f"repos/{repo()}/issues/{number}/labels", "-f", f"labels[]={label}"])
    return number


def dispatch(workflow, ref):
    _gh(["workflow", "run", workflow, "-R", repo(), "--ref", ref])


def failed_ci_log(workflow, sha):
    """Log of the newest failed CI run for exactly this commit, or None."""
    runs = json.loads(_gh(["api", f"repos/{repo()}/actions/workflows/{workflow}/runs?head_sha={sha}&per_page=20"]))
    for r in runs["workflow_runs"]:
        if r["status"] == "completed" and r["conclusion"] != "success":
            return _gh(["run", "view", str(r["id"]), "-R", repo(), "--log-failed"])
    return None
