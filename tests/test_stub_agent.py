"""The sandbox stand-in for the agent CLI returns results the real adapter and schemas accept."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "scripts")]
import run_agent  # noqa: E402
from adapters import claude_code  # noqa: E402

STUB = f"{ROOT}/scripts/stub_agent.py"


def call(mode, stage, cwd, model="claude-sonnet-5-5"):
    p = subprocess.run([sys.executable, "-I", STUB, mode, stage, "-p", "--model", model], input="prompt", cwd=cwd,
                       capture_output=True, text=True)
    return p.returncode, claude_code.normalize(p.returncode, p.stdout, p.stderr, 0.1)


def schema(name):
    return json.load(open(f"{ROOT}/schemas/result-{name}.schema.json"))


class Stub(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_version(self):
        p = subprocess.run([sys.executable, "-I", STUB, "scope", "implement", "--version"], capture_output=True, text=True)
        self.assertEqual(p.stdout.split()[0], "0.0.0-stub")

    def test_implement_modes(self):
        for mode, path in (("scope", "calc.py"), ("forbidden", ".ai-flow/stub-note.txt"), ("fail-loop", "stubloop.py")):
            code, r = call(mode, "implement", self.dir)
            self.assertEqual((code, r["status"]), (0, "ok"))
            payload, problem = run_agent.extract_payload(r["text"], schema("implement"))
            self.assertEqual((problem, payload["outcome"]), (None, "done"))
            self.assertTrue(os.path.exists(f"{self.dir}/{path}"), mode)

    def test_fail_loop_gives_a_new_wrong_value_every_round(self):
        values = []
        for _ in range(3):
            call("fail-loop", "fix", self.dir)
            values.append(open(f"{self.dir}/stubloop.py").read().split("return ")[1].strip())
        self.assertEqual(values, ["41", "40", "39"])

    def test_review_needs_fix_loop_is_correct_but_never_an_empty_patch(self):
        seen = set()
        for _ in range(3):
            call("review-needs-fix", "fix", self.dir)
            text = open(f"{self.dir}/stubloop.py").read()
            self.assertIn("return 42", text)
            seen.add(text)
        self.assertEqual(len(seen), 3)

    def test_bad_output_is_invalid_every_time(self):
        _, r = call("bad-output", "implement", self.dir)
        self.assertEqual(run_agent.extract_payload(r["text"], schema("implement")), (None, "no_block"))

    def test_review_modes(self):
        _, r = call("review-needs-fix", "review", self.dir)
        payload, problem = run_agent.extract_payload(r["text"], schema("review"))
        self.assertEqual((problem, payload["verdict"]), (None, "needs-fix"))
        _, r = call("max-turns", "review", self.dir, "claude-sonnet-5-5")
        self.assertEqual((r["status"], r["detail"]), ("limit", "max_turns"))
        _, r = call("max-turns", "review", self.dir, "claude-opus-5-5")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(run_agent.extract_payload(r["text"], schema("review"))[0]["verdict"], "ok")
        _, r = call("max-turns-both", "review", self.dir, "claude-opus-5-5")
        self.assertEqual((r["status"], r["detail"]), ("limit", "max_turns"))

    def test_a_mode_does_not_apply_to_another_stage(self):
        for mode, stage in (("scope", "review"), ("max-turns", "implement"), ("nonsense", "implement")):
            self.assertNotEqual(call(mode, stage, self.dir)[0], 0)
        self.assertEqual(os.listdir(self.dir), [])


if __name__ == "__main__":
    unittest.main()
