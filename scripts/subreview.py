"""Sub-review (design 6), a step of the publish job of the review stage. The only place that calls the OpenAI API;
the job holds no Claude token. Writes subreview.json for publish.py.

A marker is posted on the PR before the call, so a crash or a re-run never calls twice for the same head and round.
An API error or a malformed answer does not stop the review stage: it is recorded and the stage goes on without the
sub-review (the merge gate will still miss the sub-review's OK and not pass)."""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import common  # noqa: E402
import gates  # noqa: E402
import gh_client  # noqa: E402
import run_agent  # noqa: E402

API = "https://api.openai.com/v1/chat/completions"
CALL = "<!-- ai-flow:subreview-call "


def call_api(model, prompt, max_output_tokens, key):
    """Returns (text, usage). Error messages carry only the status and code, never the response body."""
    request = urllib.request.Request(API, method="POST", data=json.dumps({
        "model": model, "messages": [{"role": "user", "content": prompt}],
        "max_completion_tokens": max_output_tokens, "response_format": {"type": "json_object"}}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            data = json.load(response)
    except urllib.error.HTTPError as e:
        try:
            code = json.load(e).get("error", {}).get("code")
        except (ValueError, AttributeError):
            code = None
        raise RuntimeError(f"api HTTP {e.code} {code or ''}".strip()) from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise RuntimeError(f"api {type(e).__name__}") from None
    usage = data.get("usage") or {}
    choices = data.get("choices") or [{}]
    return (choices[0].get("message") or {}).get("content") or "", {
        "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
        "model": data.get("model")}


def parse(text, schema):
    block = re.findall(r"```(?:json)?\s*\n(.*?)\n```", text, re.S)
    payload, problem = run_agent.extract_payload(f"```json\n{block[-1] if block else text.strip()}\n```", schema)
    return payload


def month_calls(now):
    since = now.strftime("%Y-%m-01T00:00:00Z")
    return sum(1 for c in gh_client.repo_comments_since(since)
               if c["login"] == gh_client.BOT and c["body"].startswith(CALL) and c["created_at"] >= since)


def run(args, call=call_api, now=None):
    """Returns {"status": not_required|ok|error|limit|input_too_large, ...}."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    flow = common.load_config(f"{args.config}/config/flow.yml")
    meta = json.load(open(f"{args.artifacts}/meta.json"))
    result = json.load(open(f"{args.artifacts}/result.json"))
    if result["status"] != "ok":
        return {"status": "not_required", "reasons": [], "note": "the review itself did not finish"}
    head, pr, round_ = meta["head"], int(meta["pr"]), int(meta["round"])
    diff = gates.pr_diff(args.workdir, "origin/main", head)
    reasons = gates.subreview_reasons(gates.classify(diff, flow), forced=meta.get("forced_subreview", False),
                                      confidence_low=result["payload"]["confidence"] == "low")
    if not reasons:
        return {"status": "not_required", "reasons": []}
    config = flow["subreview"]
    common.check_families(flow, common.load_config(f"{args.config}/agents/claude-code.yml"))
    out = {"reasons": reasons, "model": config["model"]}
    comments = gh_client.comments(pr)
    if any(c["login"] == gh_client.BOT and c["body"].startswith(CALL) and f" head={head} round={round_} " in c["body"]
           for c in comments):
        done = [m for m in common.parse_review_markers(comments, gh_client.BOT)
                if m.get("role") == "subreview" and m.get("reviewed-sha") == head and m.get("round") == str(round_)]
        if done:
            return {**out, "status": "ok", "posted": True, "verdict": done[-1]["verdict"],
                    "unverified": int(done[-1]["unverified"])}
        return {**out, "status": "error", "note": "already called for this head and round, no result recorded"}

    issue = gh_client.issue(args.issue)
    failures, info = gates.issue_gate(issue, flow, args.workdir, gh_client.repo().split("/")[0], "origin/main")
    if failures:
        return {**out, "status": "error", "note": "issue gate: " + "; ".join(failures)}
    values = {"issue_body": common.normalize_body(issue["body"]), "spec_path": info["spec_path"],
              "spec_sha": info["spec_sha"], "spec_excerpt": "\n\n".join(info["excerpts"]), "pr_diff": diff["text"]}
    template = open(f"{args.config}/{config['prompt']}", encoding="utf-8").read()
    prompt = re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template)
    prompt = common.redact(prompt, common.secret_values())
    if len(prompt.encode()) > config["max_input_bytes"]:
        return {**out, "status": "input_too_large"}
    if month_calls(now) >= config["monthly_call_limit"]:
        return {**out, "status": "limit"}
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return {**out, "status": "error", "note": "OPENAI_API_KEY is empty"}
    gh_client.comment(pr, f"{CALL}id={os.environ.get('GITHUB_RUN_ID', 'local')}-1 head={head} round={round_} -->\n"
                          f"サブレビュー（{config['model']}）を呼び出します。発動理由：{', '.join(reasons)}")
    try:
        text, usage = call(config["model"], prompt, config["max_output_tokens"], key)
    except RuntimeError as e:
        return {**out, "status": "error", "note": common.redact(str(e), [key])[:300]}
    out["usage"] = usage
    schema = json.load(open(f"{ROOT}/schemas/result-review.schema.json"))
    payload = parse(common.redact(text, [key]), schema)
    if payload is None:
        return {**out, "status": "error", "note": "malformed answer"}
    if any(f["severity"] == "must-fix" for f in payload["findings"]):
        payload["verdict"] = "needs-fix"
    marker = (f"<!-- ai-flow:review role=subreview agent=gpt model={config['model']} round={round_} "
              f"verdict={payload['verdict']} unverified={len(payload['unverified'])} reviewed-sha={head} "
              f"flow-sha={os.environ.get('AI_FLOW_SHA', '')} input-tokens={usage['input_tokens']} "
              f"output-tokens={usage['output_tokens']} -->")
    gh_client.comment(pr, f"{marker}\n{common.review_comment(config['model'], head, payload)}")
    return {**out, "status": "ok", "posted": True, "verdict": payload["verdict"],
            "unverified": len(payload["unverified"])}


def main(argv=None):
    p = argparse.ArgumentParser()
    for name in ("config", "artifacts", "workdir", "out"):
        p.add_argument(f"--{name}", required=True)
    p.add_argument("--issue", required=True, type=int)
    args = p.parse_args(argv)
    outcome = run(args)
    common.write_json(args.out, outcome)
    print("subreview: " + json.dumps(outcome, ensure_ascii=False))


if __name__ == "__main__":
    main()
