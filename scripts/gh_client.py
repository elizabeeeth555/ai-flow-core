"""Thin wrapper around `gh`. Every GitHub operation of the flow goes through here."""
import json
import os
import subprocess
import urllib.parse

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


# ---------------------------------------------------------------- used by the dispatcher

def _lines(path, jq):
    out = _gh(["api", "--paginate", path, "--jq", f"{jq} | @json"])
    return [json.loads(line) for line in out.splitlines() if line]


def comments(number):
    """Every comment, oldest first, with its author (callers decide whom to trust)."""
    return _lines(f"repos/{repo()}/issues/{int(number)}/comments?per_page=100",
                  ".[] | {id, body, created_at, login: .user.login}")


def edit_comment(comment_id, body):
    _gh(["api", "-X", "PATCH", f"repos/{repo()}/issues/comments/{int(comment_id)}", "--input", "-"],
        stdin=json.dumps({"body": body}))


def add_label(number, label):
    _gh(["api", "-X", "POST", f"repos/{repo()}/issues/{int(number)}/labels", "-f", f"labels[]={label}"])


def remove_label(number, label):
    try:
        _gh(["api", "-X", "DELETE", f"repos/{repo()}/issues/{int(number)}/labels/{urllib.parse.quote(label)}"])
    except GhError as e:
        if "404" not in str(e):
            raise


def open_issues_with(label):
    return _lines(f"repos/{repo()}/issues?state=open&per_page=100&labels={urllib.parse.quote(label)}",
                  ".[] | .number")


def dispatch_stage(workflow, stage, issue):
    """Stages always run the definition on main."""
    _gh(["workflow", "run", workflow, "-R", repo(), "--ref", "main",
         "-f", f"stage={stage}", "-f", f"issue={int(issue)}"])


def workflow_runs(workflow, query="per_page=50"):
    return json.loads(_gh(["api", f"repos/{repo()}/actions/workflows/{workflow}/runs?{query}"]))["workflow_runs"]


def statuses(sha):
    """Status history of a commit, newest first."""
    return json.loads(_gh(["api", f"repos/{repo()}/commits/{sha}/statuses?per_page=100"]))


def pr(number):
    return json.loads(_gh(["api", f"repos/{repo()}/pulls/{int(number)}"]))


def file_at(path, ref):
    return _gh(["api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{repo()}/contents/{path}?ref={ref}"])


def close_issue(number):
    _gh(["api", "-X", "PATCH", f"repos/{repo()}/issues/{int(number)}", "-f", "state=closed"])


def repo_comments_since(iso):
    """Issue and PR comments of the whole repository updated since `iso`."""
    return _lines(f"repos/{repo()}/issues/comments?per_page=100&since={iso}",
                  ".[] | {body, created_at, login: .user.login}")


def merge_pr(number, head_sha):
    _gh(["pr", "merge", str(int(number)), "-R", repo(), "--squash", "--match-head-commit", head_sha])
