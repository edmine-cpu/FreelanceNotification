import importlib.util
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "claude" / "runner.py"
spec = importlib.util.spec_from_file_location("claude_runner", SOURCE)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

REQUEST = {"model": "claude-opus-5-6", "effort": "medium", "timeout": 5, "system": "правила", "prompt": "проект",
           "schema": {"type": "object"}}
# Stands in for the CLI: reports what it was given.
CLI = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
system = open(args[args.index("--system-prompt-file") + 1], encoding="utf-8").read()
print(json.dumps({"is_error": False, "args": args, "system": system, "env": dict(os.environ),
                  "prompt": sys.stdin.buffer.read().decode()}))
"""


class RunnerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cli = Path(temp.name, "claude")
        self.install(CLI)

    def install(self, text):
        self.cli.write_text(text, encoding="utf-8")
        self.cli.chmod(self.cli.stat().st_mode | stat.S_IXUSR)

    def ask(self, **changes):
        return runner.answer(json.dumps({**REQUEST, **changes}).encode(), self.cli)

    def test_call_has_no_tools_no_key_and_the_given_texts(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "secret", "ANTHROPIC_BASE_URL": "http://evil"}):
            result = self.ask()["result"]
        args = result["args"]
        self.assertEqual((result["system"], result["prompt"]), ("правила", "проект"))
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-6")
        self.assertEqual(json.loads(args[args.index("--json-schema") + 1]), {"type": "object"})
        self.assertIn("--safe-mode", args)
        self.assertFalse([name for name in result["env"] if name.startswith("ANTHROPIC")])

    def test_requests_outside_the_contract_never_start_the_cli(self):
        for changes in ({"model": "--dangerously-skip-permissions"}, {"effort": "max"}, {"timeout": 9999},
                        {"timeout": "x"}, {"system": ""}, {"prompt": 5}, {"schema": "x"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.ask(**changes), {"error": "bad_request"})
        self.assertEqual(runner.answer(b"not json", self.cli), {"error": "bad_request"})
        self.assertEqual(runner.answer(b"[]", self.cli), {"error": "bad_request"})
        self.assertEqual(runner.answer(b" " * (runner.MAX_REQUEST + 1), self.cli), {"error": "bad_request"})

    def test_failures_are_told_apart(self):
        self.install("#!/bin/sh\necho broken\nexit 1\n")
        self.assertEqual(self.ask(), {"error": "no_result"})
        self.install("#!/bin/sh\nexec sleep 5\n")
        self.assertEqual(self.ask(timeout=0.3), {"error": "timeout"})
        self.install('#!/bin/sh\necho \'{"is_error": true, "api_error_status": 429}\'\nexit 1\n')
        self.assertEqual(self.ask()["result"]["api_error_status"], 429)
        self.cli.unlink()
        self.assertEqual(self.ask(), {"error": "no_cli"})


if __name__ == "__main__":
    unittest.main()
