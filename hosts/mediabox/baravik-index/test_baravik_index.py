"""Tests for baravik_index.py's topic naming, against a fake ai-ask socket. Run from anywhere:
  nix shell --impure --expr 'with import (builtins.getFlake "nixpkgs") {}; python3.withPackages (p: [p.beautifulsoup4])' \
    -c python3 -B hosts/mediabox/baravik-index/test_baravik_index.py
"""
import contextlib
import io
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import baravik_index as b  # noqa: E402


def item(topic, **kw):
    return {"topic": topic, "kind": "movie", "year": 1984, "season": None, "title_en": f"Film {topic}", "title_orig": "",
            "title_ru": "", "title_be": "", "alt": [], **kw}


class AiAsk(socketserver.StreamRequestHandler):
    def handle(self):
        self.server.seen.append(json.loads(self.rfile.read()))
        self.wfile.write(self.server.reply)


class Enrich(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.srv = socketserver.UnixStreamServer(f"{d.name}/sock", AiAsk)
        self.srv.seen = []
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = mock.patch.multiple(b, DB=f"{d.name}/db", AI_SOCKET=f"{d.name}/sock")
        p.start()
        self.addCleanup(p.stop)
        self.db = b.connect()
        self.addCleanup(self.db.close)
        for tid in (1, 2):
            self.db.execute("INSERT INTO topics (id, forum, title, lastpost, fetched_lastpost, listed_at, body) "
                            "VALUES (?, 8, ?, 'x', 'x', 'x', 'post')", (tid, f"Фільм {tid}"))
        self.db.commit()

    def enrich(self, reply):
        """Run enrich against one canned reply -> (its log, {topic: title_en})."""
        self.srv.reply = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            b.cmd_enrich(SimpleNamespace(max_calls=5))
        return out.getvalue(), dict(self.db.execute("SELECT topic, title_en FROM titles"))

    def test_names_topics(self):
        _, names = self.enrich({"json": {"items": [item(1), item(2), item(99)]}})
        self.assertEqual(names, {1: "Film 1", 2: "Film 2"})  # 99 was not asked for
        (request,) = self.srv.seen
        self.assertEqual(request["schema"], b.ENRICH_SCHEMA)
        self.assertIn("Фільм 1", request["prompt"])

    def test_bad_items_are_dropped_and_retried(self):
        no_alt = item(2)
        del no_alt["alt"]
        for bad in (no_alt, item(2, kind="x"), item(2, year="1984"), item(2, season=True), item(2, alt=[1]), item([2]), None, "x"):
            _, names = self.enrich({"json": {"items": [item(1), bad]}})
            self.assertEqual(names, {1: "Film 1"}, bad)
        self.assertEqual(self.enrich({"json": {"items": [item(2)]}})[1], {1: "Film 1", 2: "Film 2"})

    def test_hostile_values_are_cleaned(self):
        evil = item(1, title_en="A\x1b[31m\x00\ud800B" + "c" * 999, year=10 ** 30, season=-1, alt=["n"] * 99)
        _, names = self.enrich({"json": {"items": [evil]}})
        self.assertTrue(names[1].startswith("A [31m B"))
        self.assertEqual(len(names[1]), 300)
        self.assertEqual(self.db.execute("SELECT year, season, json_array_length(alt) FROM titles").fetchone(), (None, None, 20))

    def test_failures_never_raise_or_log_the_reply(self):
        for reply in (b"", b"LEAK", {"error": "claude: x / 401"}, {"json": None}, {"json": ["LEAK"]}, {"json": {"items": "LEAK"}}):
            log, names = self.enrich(reply)
            self.assertEqual(names, {})
            self.assertIn("1 calls failed", log)
            self.assertNotIn("LEAK", log)
        with mock.patch.object(b, "AI_SOCKET", "/nonexistent"):
            self.assertIn("1 calls failed", self.enrich(b"")[0])


if __name__ == "__main__":
    unittest.main()
