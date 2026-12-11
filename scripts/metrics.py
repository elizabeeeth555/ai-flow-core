"""Observation metrics (design 10.4). Read-only: it reads Issue labels/events, bot comments and PR comments, and
prints a markdown report for the monthly review. It writes nothing to GitHub and decides nothing; the numbers are
not a pass/fail criterion.

    GITHUB_REPOSITORY=owner/repo python3 scripts/metrics.py [--month YYYY-MM] [--out metrics/YYYY-MM.md]

An Issue is "started" when it was ever given `flow:start` (label event). It "reached needs-human" when it was
ever given `needs-human` or a bot stop comment exists. Duration is first `flow:start` -> last `flow:done`.
`--month` keeps the Issues whose first `flow:start` falls in that month (UTC).
"""
import argparse
import collections
import datetime
import re
import statistics
import sys

import common
import gh_client

SUB_TOKENS = re.compile(r"<!-- ai-flow:review role=subreview .*?-->")


def parse_time(text):
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def summarize(issues):
    """issues: [{"number", "events": [{"event", "label", "at"}], "bot_comments": [str], "sub_reviews": [str]}].
    Pure function: everything it needs is in the argument."""
    started = [i for i in issues if any(e["event"] == "labeled" and e["label"] == "flow:start" for e in i["events"])]
    rows, reasons, durations = [], collections.Counter(), []
    stopped = 0
    sub = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "unknown": 0}
    for i in started:
        stops = [m.group(1) for b in i["bot_comments"] if (m := re.match(r"<!-- ai-flow:stop reason=(\S+) -->", b))]
        hit = bool(stops) or any(e["event"] == "labeled" and e["label"] == "needs-human" for e in i["events"])
        stopped += hit
        for r in stops:
            reasons[r] += 1
        if hit and not stops:
            reasons["(no stop comment)"] += 1
        t0 = min(e["at"] for e in i["events"] if e["event"] == "labeled" and e["label"] == "flow:start")
        done = [e["at"] for e in i["events"] if e["event"] == "labeled" and e["label"] == "flow:done"]
        seconds = None
        if done and max(done) >= t0:
            seconds = (parse_time(max(done)) - parse_time(t0)).total_seconds()
            durations.append(seconds)
        rows.append({"number": i["number"], "needs_human": hit, "stops": stops, "seconds": seconds})
        for body in i["sub_reviews"]:
            fields = dict(kv.split("=", 1) for kv in re.sub(r"<!--|-->", "", body).split() if "=" in kv)
            sub["calls"] += 1
            try:
                sub["input_tokens"] += int(fields["input-tokens"])
                sub["output_tokens"] += int(fields["output-tokens"])
            except (KeyError, ValueError):
                sub["unknown"] += 1
    return {"started": len(started), "needs_human": stopped, "reasons": dict(reasons), "done": len(durations),
            "median_seconds": statistics.median(durations) if durations else None,
            "max_seconds": max(durations) if durations else None, "subreview": sub, "rows": rows}


def duration(seconds):
    if seconds is None:
        return "-"
    minutes = round(seconds / 60)
    return f"{minutes // 60}時間{minutes % 60}分" if minutes >= 60 else f"{minutes}分"


def render(result, repo, period):
    n = result["started"]
    rate = f"{result['needs_human']}/{n} = {result['needs_human'] / n:.0%}" if n else "0/0"
    reasons = "\n".join(f"| `{k}` | {v} |" for k, v in sorted(result["reasons"].items(), key=lambda kv: (-kv[1], kv[0])))
    s = result["subreview"]
    rows = "\n".join(f"| #{r['number']} | {'あり' if r['needs_human'] else '-'} | {', '.join(r['stops']) or '-'} | "
                     f"{duration(r['seconds'])} |" for r in sorted(result["rows"], key=lambda r: r["number"]))
    return f"""# 観測指標 {period}（{repo}）

合否基準にはしない。月1回、コスト台帳と一緒に報告する。`scripts/metrics.py` が読み取りだけで作る。

| 指標 | 値 |
|---|---|
| 開始Issue数（`flow:start` が付いたことがある） | {n} |
| needs-human 到達数／率 | {rate} |
| 完了数（`flow:done` に到達） | {result['done']} |
| 所要時間 中央値（flow:start〜flow:done） | {duration(result['median_seconds'])} |
| 所要時間 最大 | {duration(result['max_seconds'])} |

## 理由コード別の停止件数

| reason | 件数 |
|---|---|
{reasons or '| - | 0 |'}

## サブレビュー（コスト台帳との突き合わせ用）

| 項目 | 値 |
|---|---|
| 呼び出し数（結果マーカーのあるもの） | {s['calls']} |
| input tokens 合計 | {s['input_tokens']} |
| output tokens 合計 | {s['output_tokens']} |
| トークン不明の呼び出し | {s['unknown']} |
| 実額（台帳の値・手記録） | |

実額はスクリプトで取れないため、台帳の同月の値を上の欄に手で書く。

## Issueごと

| Issue | needs-human | 停止理由 | 所要時間 |
|---|---|---|---|
{rows or '| - | - | - | - |'}
"""


def fetch(numbers):
    out = []
    for n in numbers:
        events = gh_client._lines(f"repos/{gh_client.repo()}/issues/{n}/events?per_page=100",
                                  '.[] | select(.event == "labeled") | {event, label: .label.name, at: .created_at}')
        bodies = gh_client.bot_comments(n)
        prs = sorted({int(m["pr"]) for m in common.parse_markers(bodies) if m.get("pr", "").isdigit()})
        sub = []
        for pr in prs:
            sub += [m.group(0) for b in gh_client.bot_comments(pr) if (m := SUB_TOKENS.match(b))]
        out.append({"number": n, "events": events, "bot_comments": bodies, "sub_reviews": sub})
    return out


def issue_numbers():
    return gh_client._lines(f"repos/{gh_client.repo()}/issues?state=all&per_page=100",
                            '.[] | select(has("pull_request") | not) | .number')


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--month", help="YYYY-MM (UTC); default: all time")
    p.add_argument("--out")
    args = p.parse_args(argv)
    issues = fetch(issue_numbers())
    if args.month:
        issues = [i for i in issues
                  if (starts := [e["at"] for e in i["events"] if e["event"] == "labeled" and e["label"] == "flow:start"])
                  and min(starts).startswith(args.month)]
    text = render(summarize(issues), gh_client.repo(), args.month or "通算")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
