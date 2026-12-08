"""Small shared helpers: config, redaction, markers, Issue/SPEC parsing."""
import hashlib
import json
import os
import re

TOKEN_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN")
TOKEN_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}")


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
