"""Common entry point for an agent call: runs the adapter, extracts the result block, retries once."""
import json
import re
import time

from adapters import claude_code

TYPES = {"string": str, "boolean": bool, "object": dict}


def extract_payload(text, schema):
    """Last fenced json block of the final message, checked against the (flat) role schema."""
    blocks = re.findall(r"```json\s*\n(.*?)\n```", text, re.S)
    if not blocks:
        return None, "no_block"
    try:
        data = json.loads(blocks[-1])
    except ValueError:
        return None, "schema"
    props = schema["properties"]
    if (not isinstance(data, dict) or set(schema["required"]) - set(data) or set(data) - set(props)
            or any(not isinstance(v, TYPES[props[k]["type"]]) for k, v in data.items())
            or any("enum" in props[k] and v not in props[k]["enum"] for k, v in data.items())
            or (data.get("outcome") == "cannot_fix" and not str(data.get("reason", "")).strip())):
        return None, "schema"
    return data, None


def run(*, binary, model, profile, max_turns, timeout_sec, prompt, workdir, schema):
    """Output-invalid gets one retry with half the turns. No tier switching (undecided; V13 is `standard` only)."""
    deadline = time.time() + timeout_sec
    attempts, retried = [], None
    turns = max_turns
    while True:
        r = claude_code.run(binary=binary, model=model, profile=profile, max_turns=turns,
                            timeout_sec=max(1, deadline - time.time()), prompt=prompt, workdir=workdir)
        payload = None
        if r["status"] == "ok":
            payload, problem = extract_payload(r["text"], schema)
            if problem:
                r["status"], r["detail"] = "output_invalid", problem
        attempts.append(r)
        if r["status"] == "output_invalid" and retried is None:
            retried, turns = "output_invalid", max(1, max_turns // 2)
            continue
        return r, payload, attempts, retried
