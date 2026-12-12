"""Small shared helpers: config, redaction, markers, Issue/SPEC parsing."""
import hashlib
import json
import os
import re

TOKEN_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN")
TOKEN_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}|(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}")


BRANCH_RE = re.compile(r"ai/issue-([0-9]+)")


def branch_name(issue):
    """The one work branch of an Issue. Every script derives the name here."""
    return f"ai/issue-{int(issue)}"


def is_work_branch(name):
    """True only for exactly `ai/issue-<n>` (a prefix, suffix or other namespace does not count)."""
    return BRANCH_RE.fullmatch(str(name)) is not None


def pr_merged(pr, *, head=None, author=None, branch=None):
    """Is this PR (GitHub API object) merged, and does it also match every condition that is given?
    head: the PR head sha must be this commit. author: the PR was opened by this login.
    branch: the PR head ref must be this branch. Conditions left out are not checked."""
    if not pr.get("merged"):
        return False
    return ((head is None or pr["head"]["sha"] == head)
            and (author is None or pr["user"]["login"] == author)
            and (branch is None or pr["head"]["ref"] == branch))


def load_config(path):
    """Config files are named *.yml but written as JSON (a YAML subset), so no YAML library is needed."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def secret_values(environ=None):
    environ = os.environ if environ is None else environ
    return [environ[k] for k in TOKEN_ENV if environ.get(k)]


def redact(text, secrets):
    for s in sorted(secrets, key=len, reverse=True):
        text = text.replace(s, f"[REDACTED len={len(s)}]")
    return TOKEN_SHAPE.sub(lambda m: f"[REDACTED len={len(m.group(0))}]", text)


# Hidden last line that identifies one comment post, so that a post can be looked up before posting it again.
POST_TAG = re.compile(r"\n*<!-- ai-flow:post id=[0-9a-f]+ -->\s*\Z")


def strip_post_tag(body):
    return POST_TAG.sub("", body)


def defang(text):
    """Untrusted text posted by the bot must not be able to forge a marker comment."""
    return text.replace("<!--", "<!- -")


def fenced(text):
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{defang(text)}\n{fence}"


def clip(text, limit):
    """Keep the head and the tail within `limit` bytes in total."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    half = limit // 2
    return (raw[:half].decode(errors="ignore") + "\n...(omitted)...\n" + raw[-half:].decode(errors="ignore"))


def marker(**fields):
    body = " ".join(f"{k.replace('_', '-')}={v}" for k, v in fields.items() if v not in (None, ""))
    return f"<!-- ai-flow:stage {body} -->"


def parse_markers(bodies):
    """A marker is only honoured on the first line of a bot comment."""
    found = []
    for body in bodies:
        m = re.match(r"<!-- ai-flow:stage (.*?) -->", body)
        if m:
            found.append(dict(kv.split("=", 1) for kv in m.group(1).split()))
    return found


def parse_locks(comments):
    """comments: [{"login", "body"}]. Returns [(login, fields)] for every comment that opens with a lock marker."""
    found = []
    for c in comments:
        m = re.match(r"<!-- ai-flow:lock (.*?) -->", c["body"])
        if m:
            found.append((c["login"], dict(kv.split("=", 1) for kv in m.group(1).split() if "=" in kv)))
    return found


def lock_marker(flow_sha, issue_sha256, core_sha256, spec_sha):
    return (f"<!-- ai-flow:lock flow-sha={flow_sha} issue-sha256={issue_sha256} "
            f"core-sha256={core_sha256} spec-sha={spec_sha} -->")


def normalize_body(body):
    return (body or "").replace("\r\n", "\n")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


REQUIRED_SECTIONS = ("目的", "作業範囲", "仕様IDと固定参照", "完了条件", "対象外")


def core_sha256(body):
    """Hash of the required sections only, ignoring blank lines and trailing spaces."""
    parts = []
    for title in REQUIRED_SECTIONS:
        lines = (section(body, title) or "").split("\n")
        parts.append(title + "\n" + "\n".join(x.rstrip() for x in lines if x.strip()))
    return sha256("\n\n".join(parts))


def auto_merge(flow):
    """Absent means false. Anything but a JSON boolean is a configuration error."""
    value = flow.get("auto_merge", False)
    if not isinstance(value, bool):
        raise ValueError("auto_merge must be true or false")
    return value


def section(body, title):
    m = re.search(rf"^## {re.escape(title)}\s*$(.*?)(?=^## |\Z)", body, re.M | re.S)
    return m.group(1).strip() if m else None


def work_scope(body):
    text = section(body, "作業範囲") or ""
    return re.findall(r"^- `([^`]+)`", text, re.M)


def spec_reference(body):
    """Return (spec ids, spec path, pinned sha) from the Issue body."""
    text = section(body, "仕様IDと固定参照") or ""
    ids = re.search(r"仕様ID[:：]\s*(.+)", text)
    ref = re.search(r"SPEC[:：]\s*`([^`]+)`\s*@\s*`([0-9a-f]{7,40})`", text)
    if not ids or not ref:
        return None
    return re.findall(r"[A-Z]+-\d+", ids.group(1)), ref.group(1), ref.group(2)


def spec_excerpt(spec, spec_id):
    m = re.search(rf"^## {re.escape(spec_id)}\b.*?(?=^## |\Z)", spec, re.M | re.S)
    return m.group(0).strip() if m else None


def parse_review_markers(comments, bot):
    """Review markers (first line of a bot comment on the PR), oldest first, with the comment body."""
    found = []
    for c in comments:
        m = re.match(r"<!-- ai-flow:review (.*?) -->", c["body"])
        if m and c["login"] == bot:
            found.append({**dict(kv.split("=", 1) for kv in m.group(1).split()), "_body": c["body"]})
    return found


def check_families(flow, agent):
    """The reviewer and the sub-reviewer must be different model families (design 5.11)."""
    sub = flow.get("subreview") or {}
    mine, other = agent.get("family"), sub.get("family")
    if not mine or not other or mine == other:
        raise ValueError(f"review and sub-review families must be set and different: {mine!r} / {other!r}")
    # The declared family is only a label. The model ids say what actually runs: the lineage is the part before
    # the first "-" (claude-opus-5-5 -> claude, gpt-6-luna -> gpt), taken from the families and the models.
    lineage = lambda name: str(name).lower().split("-")[0]
    reviewer = {lineage(mine), *(lineage(m) for m in (agent.get("models") or {}).values())}
    sub_models = [sub["model"]] if sub.get("model") else []
    overlap = reviewer & {lineage(other), *(lineage(m) for m in sub_models)}
    if overlap:
        raise ValueError(f"review and sub-review share a model lineage ({', '.join(sorted(overlap))}): "
                         f"family {mine!r} / {other!r}, sub-review model {sub.get('model')!r}")


def one_line(text):
    """Model-written text inside a comment: one line, no forged markers, no mentions."""
    return defang(" ".join(str(text).split())).replace("@", "@\u200b")


def review_comment(reviewer, head, payload, rereview=False):
    """A review in REVIEW_FORMAT (docs/REVIEW_FORMAT.md of the template)."""
    def items(rows):
        return "\n".join(rows) if rows else "- なし"

    def finding(f):
        where = f"{f['file']}:{f['line']}" if f.get("line") else f["file"]
        return f"- {one_line(where)} {one_line(f['summary'])}"

    must = [finding(f) for f in payload["findings"] if f["severity"] == "must-fix"]
    other = [finding(f) for f in payload["findings"] if f["severity"] != "must-fix"]
    unverified = [f"- {one_line(u['summary'])}（理由：{one_line(u['reason'])}）" for u in payload["unverified"]]
    resolved = ""
    if rereview:
        resolved = "### 解消を確認した指摘\n" + items([f"- {one_line(r)}" for r in payload.get("resolved", [])]) + "\n\n"
    return (f"## レビュー（{reviewer}）\n判定: {'OK' if payload['verdict'] == 'ok' else '要修正'}\n対象: {head[:7]}\n\n"
            f"{resolved}### 要修正（マージ前に直す）\n{items(must)}\n\n"
            f"### 提案（任意・直さなくてもマージ可）\n{items(other)}\n\n"
            f"### 確認できなかったこと\n{items(unverified)}")
