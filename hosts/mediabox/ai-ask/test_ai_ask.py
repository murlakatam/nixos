"""python3 test_ai_ask.py: ai_ask.py as systemd runs it, with a fake claude. The nix build runs it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = f"""#!{sys.executable}
import json, os, sys
a = sys.argv[1:]
with open(os.environ["SEEN"], "w") as f:
    system = open(a[a.index("--system-prompt-file") + 1]).read() if "--system-prompt-file" in a else None
    json.dump([a, sys.stdin.read(), system, os.environ["CLAUDE_CODE_OAUTH_TOKEN"]], f)
print("SECRET-STDERR", file=sys.stderr)
print(os.environ["FAKE_OUT"])
"""


class AiAsk(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = d.name
        with open(f"{self.d}/token", "w") as f:
            f.write("SECRET-TOKEN\n")
        with open(f"{self.d}/claude", "w") as f:
            f.write(FAKE)
        os.chmod(f"{self.d}/claude", 0o755)

    def ask(self, request, out):
        """One request against a canned claude answer -> (reply, journal)."""
        env = {**os.environ, "CREDENTIALS_DIRECTORY": self.d, "AI_ASK_CLAUDE": f"{self.d}/claude", "AI_ASK_MODEL": "some-model",
               "SEEN": f"{self.d}/seen", "FAKE_OUT": out if isinstance(out, str) else json.dumps(out)}
        raw = request if isinstance(request, bytes) else json.dumps(request).encode()
        r = subprocess.run([sys.executable, f"{HERE}/ai_ask.py"], input=raw, capture_output=True, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn(b"SECRET", r.stderr)
        self.assertNotIn(b"SECRET-TOKEN", r.stdout)
        return json.loads(r.stdout), r.stderr.decode()

    def seen(self):
        with open(f"{self.d}/seen") as f:
            return json.load(f)

    def test_text(self):
        reply, journal = self.ask({"system": "SECRET-Sй", "prompt": "SECRET-P"}, {"result": "SECRET-й", "total_cost_usd": 0.5})
        self.assertEqual(reply, {"text": "SECRET-й"})
        self.assertIn("$0.500", journal)
        args, prompt, system, token = self.seen()
        self.assertEqual((prompt, system, token), ("SECRET-P", "SECRET-Sй", "SECRET-TOKEN"))
        self.assertEqual((args[args.index("--model") + 1], args[args.index("--tools") + 1]), ("some-model", ""))
        self.assertIn("--disable-slash-commands", args)
        self.assertNotIn("SECRET", " ".join(args))
        self.assertNotIn("--json-schema", args)

    def test_json(self):
        reply, _ = self.ask({"prompt": "p", "schema": {"type": "object"}}, {"structured_output": {"a": 1}})
        self.assertEqual(reply, {"json": {"a": 1}})
        args, _, system, _ = self.seen()
        self.assertEqual((args[args.index("--json-schema") + 1], system), ('{"type": "object"}', None))

    def test_failures_are_an_error_reply(self):
        ok = {"prompt": "SECRET", "schema": {"type": "object"}}
        for request, out, error in (
            (ok, "SECRET", "claude exit 0, no JSON on stdout (14 bytes on stderr)"),
            (ok, {"is_error": True, "subtype": "x", "api_error_status": 401, "result": "SECRET"}, "claude: x / 401"),
            (ok, {"result": "SECRET"}, "KeyError"),  # no structured output
            (b"SECRET", "", "JSONDecodeError"), (b"", "", "JSONDecodeError"), ([], "", "AttributeError"), ({}, "", "KeyError"),
            (b"x" * 1_000_001, "", "request too large"),
        ):
            reply, journal = self.ask(request, out)
            self.assertEqual(reply, {"error": error})
            self.assertIn(error, journal)


if __name__ == "__main__":
    unittest.main()
