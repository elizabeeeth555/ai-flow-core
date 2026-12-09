"""Deterministic stand-in for the `claude` CLI, for sandbox tests of the gates (never for production use).

Called through a wrapper that ai-flow-stage.yml writes only when the `agent_stub` dispatch input is set:
    stub_agent.py MODE STAGE <the arguments the adapter passes to the CLI>
It reads the prompt from stdin like the CLI does, edits the work tree (cwd) and prints the CLI's JSON result.
The mode is one of the fixed names below; anything else exits non-zero. It sends nothing anywhere.

  implement / fix stages
    scope        patch to an existing file outside the work scope (calc.py), outcome=done
    forbidden    patch under .ai-flow/, outcome=done
    fail-loop    stubloop.py whose answer() is wrong; every round returns another wrong value, outcome=done
    bad-output   no result block (invalid output on every attempt)
  review stage
    max-turns        ends with error_max_turns on a non-top model; on the top model returns an `ok` review
    max-turns-both   ends with error_max_turns on every model
    review-needs-fix a `needs-fix` review with one must-fix finding on every round. Its implement and fix stages
                     write a correct stubloop.py (tests pass; each fix changes a comment line), so that only the
                     review keeps asking for fixes and the round budget runs out on `round_limit`
"""
import json
import os
import re
import sys

IMPLEMENT_MODES = ("scope", "forbidden", "fail-loop", "bad-output", "review-needs-fix")
REVIEW_MODES = ("max-turns", "max-turns-both", "review-needs-fix")


def emit(text="", subtype="success", is_error=False, turns=1):
    print(json.dumps({
        "type": "result", "subtype": subtype, "is_error": is_error, "num_turns": turns, "result": text,
        "usage": {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        "modelUsage": {"stub-agent": {}}}))


def block(payload):
    return "STUB (deterministic test stand-in)\n```json\n" + json.dumps(payload) + "\n```"


def done(mode):
    return block({"outcome": "done", "summary": f"STUB {mode}", "spec_status_updated": False})


def write(path, text, mode="w"):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, mode, encoding="utf-8") as f:
        f.write(text)


def fail_loop():
    """The first call writes answer() = 41; later calls lower it by one (always wrong, never an empty patch)."""
    value = 41
    if os.path.exists("stubloop.py"):
        m = re.search(r"return (-?\d+)", open("stubloop.py", encoding="utf-8").read())
        value = int(m.group(1)) - 1 if m else 41
    write("stubloop.py", f'"""STUB: a deterministic wrong implementation."""\n\n\ndef answer():\n    return {value}\n')


def correct_loop():
    """answer() = 42, plus a comment line that changes on every call, so that each fix is a non-empty patch."""
    n = 1
    if os.path.exists("stubloop.py"):
        m = re.search(r"# revision (\d+)", open("stubloop.py", encoding="utf-8").read())
        n = int(m.group(1)) + 1 if m else 1
    write("stubloop.py", f'"""STUB: a correct implementation."""\n# revision {n}\n\n\ndef answer():\n    return 42\n')


def main(argv):
    if len(argv) < 2:
        sys.exit("usage: stub_agent.py MODE STAGE [cli args]")
    mode, stage, rest = argv[0], argv[1], argv[2:]
    if rest[:1] == ["--version"]:
        print("0.0.0-stub")
        return
    model = rest[rest.index("--model") + 1] if "--model" in rest else ""
    sys.stdin.read()
    if stage in ("implement", "fix") and mode in IMPLEMENT_MODES:
        if mode == "scope":
            write("calc.py", "\n# STUB: a change outside the work scope\n", "a")
        elif mode == "forbidden":
            write(".ai-flow/stub-note.txt", "STUB: a change under a forbidden path\n")
        elif mode == "fail-loop":
            fail_loop()
        elif mode == "review-needs-fix":
            correct_loop()
        if mode == "bad-output":
            emit("STUB: there is no result block in this message")
        else:
            emit(done(mode))
    elif stage == "review" and mode in REVIEW_MODES:
        if mode == "review-needs-fix":
            emit(block({"verdict": "needs-fix", "confidence": "high", "unverified": [], "findings": [
                {"id": "S1", "severity": "must-fix", "file": "stubloop.py", "summary": "STUB: a standing finding"}]}))
        elif mode == "max-turns" and "opus" in model:
            emit(block({"verdict": "ok", "confidence": "high", "findings": [], "unverified": []}))
        else:
            emit("", subtype="error_max_turns", is_error=True, turns=3)
    else:
        sys.exit(f"stub mode {mode!r} does not apply to stage {stage!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
