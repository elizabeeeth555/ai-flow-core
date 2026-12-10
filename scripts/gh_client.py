"""Thin wrapper around `gh`. Every GitHub operation of the flow goes through here."""
import datetime
import json
import os
import re
import subprocess
import time
import urllib.parse
import uuid

import common

BOT = "github-actions[bot]"
RETRY_DELAYS = (2, 5, 15)
TIMEOUT = 30
# 500/502/503/504 and failures to reach the server. Anything else (4xx included) is never retried.
TRANSIENT = re.compile(r"HTTP 50[0234]\b|non-200 OK status code: 50[0234]\b|"
                       r"error connecting to|connection (?:reset|refused)|dial tcp|i/o timeout|"
                       r"TLS handshake timeout|unexpected EOF|: EOF\b|no such host|network is unreachable|Client\.Timeout")


class GhError(RuntimeError):
    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


def _gh(args, stdin=None, retry=False, timeout=TIMEOUT):
    """One `gh` call. `retry` is for operations that are safe to repeat; the default is a single attempt."""
    delays = RETRY_DELAYS if retry else ()
    for attempt in range(len(delays) + 1):
        try:
            p = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            error = GhError(f"gh {' '.join(args[:3])} timed out after {timeout}s", transient=True)
        else:
            if p.returncode == 0:
                return p.stdout
            error = GhError(f"gh {' '.join(args[:3])} failed: {p.stderr.strip()[:500]}",
                            transient=bool(TRANSIENT.search(p.stderr)))
        if not error.transient or attempt == len(delays):
            raise error
        print(f"retrying in {delays[attempt]}s: {error}")
        time.sleep(delays[attempt])


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def issue(number):
    return json.loads(_gh(["api", f"repos/{repo()}/issues/{int(number)}"], retry=True))


def bot_comments(number):
    """Bodies of the comments posted by the workflow token, oldest first."""
    out = _gh(["api", "--paginate", f"repos/{repo()}/issues/{int(number)}/comments?per_page=100",
               "--jq", f'.[] | select(.user.login == "{BOT}") | .body | @json'], retry=True)
    return [json.loads(line) for line in out.splitlines() if line]


def tagged(body):
    return f"{body}\n\n<!-- ai-flow:post id={uuid.uuid4().hex} -->"


def comment(number, body):
    """Post once. A transient failure may still have created the comment, so look for it before posting again."""
    if not common.POST_TAG.search(body):
        body = tagged(body)
    tag = common.POST_TAG.search(body).group(0).strip()
    for delay in (*RETRY_DELAYS, None):
        try:
            _gh(["api", "-X", "POST", f"repos/{repo()}/issues/{int(number)}/comments", "--input", "-"],
                stdin=json.dumps({"body": body}))
            return
        except GhError as e:
            if not e.transient:
                raise
            time.sleep(delay or RETRY_DELAYS[-1])
            if any(tag in b for b in bot_comments(number)):
                return
            if delay is None:
                raise


def find_pr(branch):
    owner = repo().split("/")[0]
    found = json.loads(_gh(["api", f"repos/{repo()}/pulls?state=open&head={owner}:{branch}"], retry=True))
    return found[0]["number"] if found else None


def create_pr(branch, title, body, label="ai-generated"):
    try:
        url = _gh(["pr", "create", "-R", repo(), "--base", "main", "--head", branch,
                   "--title", title, "--body-file", "-"], stdin=body).strip()
        number = int(url.rsplit("/", 1)[1])
    except GhError as e:  # never create twice: read back instead
        number = find_pr(branch) if e.transient else None
        if number is None:
            raise
    _gh(["label", "create", label, "-R", repo(), "--force"], retry=True)
    add_label(number, label)
    return number


def _dispatch(workflow, args, matches):
    """workflow_dispatch is never sent twice. After a transient failure, look whether the run exists anyway."""
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        _gh(["workflow", "run", workflow, "-R", repo(), *args])
    except GhError as e:
        if not e.transient:
            raise
        for delay in RETRY_DELAYS:
            time.sleep(delay)
            if any(r["event"] == "workflow_dispatch" and r["created_at"] >= since and matches(r)
                   for r in workflow_runs(workflow, "event=workflow_dispatch&per_page=20")):
                return
        raise


def dispatch(workflow, ref):
    _dispatch(workflow, ["--ref", ref], lambda r: r["head_branch"] == ref)


def failed_ci_log(workflow, sha):
    """Log of the newest failed CI run for exactly this commit, or None."""
    runs = json.loads(_gh(["api", f"repos/{repo()}/actions/workflows/{workflow}/runs?head_sha={sha}&per_page=20"], retry=True))
    for r in runs["workflow_runs"]:
        if r["status"] == "completed" and r["conclusion"] != "success":
            return _gh(["run", "view", str(r["id"]), "-R", repo(), "--log-failed"], retry=True, timeout=120)
    return None


# ---------------------------------------------------------------- used by the dispatcher

def _lines(path, jq):
    out = _gh(["api", "--paginate", path, "--jq", f"{jq} | @json"], retry=True)
    return [json.loads(line) for line in out.splitlines() if line]


def comments(number):
    """Every comment, oldest first, with its author (callers decide whom to trust)."""
    return _lines(f"repos/{repo()}/issues/{int(number)}/comments?per_page=100",
                  ".[] | {id, body, created_at, login: .user.login}")


def edit_comment(comment_id, body):
    _gh(["api", "-X", "PATCH", f"repos/{repo()}/issues/comments/{int(comment_id)}", "--input", "-"],
        stdin=json.dumps({"body": body}), retry=True)


def add_label(number, label):
    _gh(["api", "-X", "POST", f"repos/{repo()}/issues/{int(number)}/labels", "-f", f"labels[]={label}"], retry=True)


def set_labels(number, labels):
    """Replace all labels in one call."""
    _gh(["api", "-X", "PUT", f"repos/{repo()}/issues/{int(number)}/labels", "--input", "-"],
        stdin=json.dumps({"labels": list(labels)}), retry=True)


def remove_label(number, label):
    try:
        _gh(["api", "-X", "DELETE", f"repos/{repo()}/issues/{int(number)}/labels/{urllib.parse.quote(label)}"], retry=True)
    except GhError as e:
        if "404" not in str(e):
            raise


def issues_with(label, state="open"):
    """Numbers of the Issues (not PRs) that carry `label`. state="all" also finds closed ones."""
    return _lines(f"repos/{repo()}/issues?state={state}&per_page=100&labels={urllib.parse.quote(label)}",
                  ".[] | select(has(\"pull_request\") | not) | .number")


def queued_since(number):
    """When `flow:queued` was last put on the Issue (ISO time, sortable), or "" if no event is found."""
    times = _lines(f"repos/{repo()}/issues/{int(number)}/events?per_page=100",
                   '.[] | select(.event == "labeled" and .label.name == "flow:queued") | .created_at')
    return times[-1] if times else ""


ENTRY_WORKFLOW = "ai-flow-entry.yml"  # the same entry that ci-finish.yml wakes


def wake_dispatcher(number):
    _dispatch(ENTRY_WORKFLOW, ["--ref", "main", "-f", f"issue={int(number)}"], lambda r: True)


def wake_after_marker(number):
    """A stage has written its marker. A failed wake must not fail the stage (the marker is the record; the next
    event or `flow:resume` picks the Issue up), so it is only a warning."""
    try:
        wake_dispatcher(number)
    except GhError as e:
        print(f"::warning::the dispatcher was not woken: {str(e)[:300]}")


def release_closed(number):
    """A stage found its Issue closed (a cancellation, design 7.2). It writes nothing, drops `flow:running`, and
    wakes the dispatcher so that the queue goes on."""
    remove_label(number, "flow:running")
    wake_dispatcher(number)


def dispatch_stage(workflow, stage, issue, stub=None):
    """Stages always run the definition on main. `stub` (sandbox tests only) is an allowlisted name that the
    dispatcher took from its own workflow input; it is never read from an Issue."""
    title = f"ai-flow-stage {stage} #{int(issue)}"
    extra = ["-f", f"agent_stub={stub}"] if stub else []
    _dispatch(workflow, ["--ref", "main", "-f", f"stage={stage}", "-f", f"issue={int(issue)}", *extra],
              lambda r: r["display_title"] == title)


def workflow_runs(workflow, query="per_page=50"):
    return json.loads(_gh(["api", f"repos/{repo()}/actions/workflows/{workflow}/runs?{query}"], retry=True))["workflow_runs"]


def statuses(sha):
    """Status history of a commit, newest first."""
    return json.loads(_gh(["api", f"repos/{repo()}/commits/{sha}/statuses?per_page=100"], retry=True))


def pr(number):
    return json.loads(_gh(["api", f"repos/{repo()}/pulls/{int(number)}"], retry=True))


def file_at(path, ref):
    return _gh(["api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{repo()}/contents/{path}?ref={ref}"], retry=True)


def close_issue(number):
    _gh(["api", "-X", "PATCH", f"repos/{repo()}/issues/{int(number)}", "-f", "state=closed"], retry=True)


def repo_comments_since(iso):
    """Issue and PR comments of the whole repository updated since `iso`."""
    return _lines(f"repos/{repo()}/issues/comments?per_page=100&since={iso}",
                  ".[] | {body, created_at, login: .user.login}")


def merge_pr(number, head_sha):
    try:
        _gh(["pr", "merge", str(int(number)), "-R", repo(), "--squash", "--match-head-commit", head_sha])
    except GhError as e:  # never merge twice: read back instead
        if not e.transient:
            raise
        found = pr(number)
        if not (found.get("merged") and found["head"]["sha"] == head_sha):
            raise
