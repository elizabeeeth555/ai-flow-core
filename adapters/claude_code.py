"""Claude Code adapter. CLI flags and output field names live only in this file."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

FORBIDDEN_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX")
PASS_ENV = ("PATH", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "LANG")
TOOLS = {"edit-only": "Read,Edit,Write,Glob,Grep", "read-only": "Read,Glob,Grep"}
SYSTEM = ("You cannot run commands or access the network. Work only inside the current directory. "
          "End your final message with the fenced json result block that the task asks for.")


def command(binary, model, profile, max_turns):
    # No --allowedTools on purpose: with acceptEdits alone, reads and writes outside the work tree are refused.
    return [binary, "-p", "--output-format", "json", "--model", model, "--max-turns", str(max_turns),
            "--tools", TOOLS[profile], "--disallowedTools", "Bash,WebFetch,WebSearch",
            "--permission-mode", "acceptEdits", "--setting-sources", "user", "--strict-mcp-config",
            "--no-session-persistence", "--append-system-prompt", SYSTEM]


def run(*, binary, model, profile, max_turns, timeout_sec, prompt, workdir):
    """One fresh session in a throw-away home. Returns a normalized dict plus the raw output."""
    present = [k for k in FORBIDDEN_ENV if os.environ.get(k)]
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if present or not token:
        why = "forbidden env: " + ",".join(present) if present else "CLAUDE_CODE_OAUTH_TOKEN is empty"
        return _result("error", "precondition", raw=why)
    home = tempfile.mkdtemp(prefix="agent-home-")
    env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
    env.update(HOME=home, CLAUDE_CODE_OAUTH_TOKEN=token)
    started = time.time()
    try:
        p = subprocess.run(command(binary, model, profile, max_turns), input=prompt, cwd=workdir, env=env,
                           capture_output=True, text=True, errors="replace", timeout=timeout_sec)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return _result("limit", "timeout", raw=out, duration=time.time() - started)
    except OSError as e:
        return _result("error", "cli_not_started", raw=str(e))
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return normalize(p.returncode, p.stdout, p.stderr, time.time() - started)


def _result(status, detail, raw, duration=0.0, data=None, text=""):
    data = data or {}
    usage = data.get("usage") or {}
    return {"status": status, "detail": detail, "raw": raw, "text": text,
            "metrics": {"turns": data.get("num_turns"), "duration_sec": round(duration, 1),
                        "input_tokens": usage.get("input_tokens"),
                        "cache_creation_tokens": usage.get("cache_creation_input_tokens"),
                        "cache_read_tokens": usage.get("cache_read_input_tokens"),
                        "output_tokens": usage.get("output_tokens"),
                        "models": sorted((data.get("modelUsage") or {}).keys())}}


def normalize(returncode, stdout, stderr, duration):
    """Check is_error first: an auth failure still reports subtype=success. Unknown means error."""
    raw = f"exit={returncode}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
    try:
        data = json.loads(stdout)
        assert isinstance(data, dict)
    except (ValueError, AssertionError):
        return _result("error", "unparsable_output", raw, duration)
    text = str(data.get("result") or "")
    make = lambda status, detail: _result(status, detail, raw, duration, data, text)
    if data.get("is_error") is False and returncode == 0:
        return make("ok", None)
    if data.get("subtype") == "error_max_turns":
        return make("limit", "max_turns")
    api = data.get("api_error_status")
    # Quota wording is not verified yet (V9); refine once a real one has been observed.
    if api == 429 or re.search(r"usage limit|hit your (session |weekly )?limit", text, re.I):
        return make("quota", None)
    if api in (401, 403) or re.search(r"invalid bearer token|not logged in|authentication", text, re.I):
        return make("error", "auth")
    return make("error", "agent_error")


def cli_version(binary):
    try:
        return subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60).stdout.split()[0]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return None


def which(name="claude"):
    return shutil.which(name) or name
