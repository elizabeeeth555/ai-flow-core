"""Common entry point for an agent call: runs the adapter, extracts the result block, retries once."""
import json
import re
import time

from adapters import claude_code

TYPES = {"string": str, "boolean": bool, "object": dict, "array": list}


def conforms(value, schema):
    """The subset of JSON Schema the role schemas use."""
    if not isinstance(value, TYPES[schema["type"]]):
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if schema["type"] == "array":
        return all(conforms(v, schema["items"]) for v in value)
    if schema["type"] == "object":
        props = schema.get("properties", {})
        if set(schema.get("required", [])) - set(value):
            return False
        if schema.get("additionalProperties") is False and set(value) - set(props):
            return False
        return all(conforms(v, props[k]) for k, v in value.items() if k in props)
    return True


def extract_payload(text, schema):
    """Last fenced json block of the final message, checked against the role schema."""
    blocks = re.findall(r"```json\s*\n(.*?)\n```", text, re.S)
    if not blocks:
        return None, "no_block"
    try:
        data = json.loads(blocks[-1])
    except ValueError:
        return None, "schema"
    if (not conforms(data, schema)
            or (data.get("outcome") == "cannot_fix" and not str(data.get("reason", "")).strip())
            # "needs-fix" without anything to fix cannot be acted on
            or (data.get("verdict") == "needs-fix"
                and not any(f["severity"] == "must-fix" for f in data.get("findings", [])))):
        return None, "schema"
    return data, None


def run(*, binary, model, profile, max_turns, timeout_sec, prompt, workdir, schema, escalate_model=None):
    """One retry per stage, shared by two causes: invalid output (half the turns) and, only when `escalate_model`
    is given (review role, design 5.12), running out of turns (same stage again on the higher tier)."""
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
        if retried is None and r["status"] == "output_invalid":
            retried, turns = "output_invalid", max(1, max_turns // 2)
            continue
        if retried is None and escalate_model and (r["status"], r["detail"]) == ("limit", "max_turns"):
            retried, model = "tier_escalation", escalate_model
            continue
        return r, payload, attempts, retried
