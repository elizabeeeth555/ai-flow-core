"""scripts/metrics.py: the aggregation is a pure function over what was read from GitHub."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import metrics  # noqa: E402


def ev(label, at):
    return {"event": "labeled", "label": label, "at": at}


def issue(n, events, comments=(), sub=()):
    return {"number": n, "events": events, "bot_comments": list(comments), "sub_reviews": list(sub)}


STOP = "<!-- ai-flow:stop reason={} -->\n**停止**"
SUB = ("<!-- ai-flow:review role=subreview agent=gpt model=gpt-x round=1 verdict=ok unverified=0 reviewed-sha=abc "
       "flow-sha=def input-tokens={} output-tokens={} -->")


class Summarize(unittest.TestCase):
    def data(self):
        return [
            issue(1, [ev("flow:start", "2026-12-10T00:00:00Z"), ev("flow:done", "2026-12-10T00:30:00Z")],
                  sub=[SUB.format(1000, 200)]),
            issue(2, [ev("flow:start", "2026-12-10T01:00:00Z"), ev("needs-human", "2026-12-10T01:05:00Z")],
                  [STOP.format("scope")]),
            # resumed after a stop, then done: counts as needs-human reached and as done (duration from the first start)
            issue(3, [ev("flow:start", "2026-12-10T02:00:00Z"), ev("needs-human", "2026-12-10T02:10:00Z"),
                      ev("flow:start", "2026-12-10T03:00:00Z"), ev("flow:done", "2026-12-10T04:00:00Z")],
                  [STOP.format("scope"), STOP.format("limit")], [SUB.format(10, 5), "<!-- ai-flow:review role=subreview -->"]),
            issue(4, []),  # never started: not counted
        ]

    def test_counts_and_rate(self):
        r = metrics.summarize(self.data())
        self.assertEqual((r["started"], r["needs_human"], r["done"]), (3, 2, 2))

    def test_reason_codes(self):
        self.assertEqual(metrics.summarize(self.data())["reasons"], {"scope": 2, "limit": 1})

    def test_durations(self):
        r = metrics.summarize(self.data())
        self.assertEqual((r["median_seconds"], r["max_seconds"]), ((1800 + 7200) / 2, 7200))

    def test_needs_human_label_without_stop_comment(self):
        r = metrics.summarize([issue(5, [ev("flow:start", "2026-12-10T00:00:00Z"), ev("needs-human", "2026-12-10T00:01:00Z")])])
        self.assertEqual((r["needs_human"], r["reasons"]), (1, {"(no stop comment)": 1}))

    def test_subreview_tokens(self):
        s = metrics.summarize(self.data())["subreview"]
        self.assertEqual(s, {"calls": 3, "input_tokens": 1010, "output_tokens": 205, "unknown": 1})

    def test_empty(self):
        r = metrics.summarize([])
        self.assertEqual((r["started"], r["median_seconds"]), (0, None))
        self.assertIn("0/0", metrics.render(r, "o/r", "通算"))

    def test_render(self):
        text = metrics.render(metrics.summarize(self.data()), "o/r", "2026-12")
        for expected in ("2/3 = 67%", "`scope` | 2", "1時間15分", "実額（台帳の値・手記録）", "| #2 | あり | scope |"):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()
