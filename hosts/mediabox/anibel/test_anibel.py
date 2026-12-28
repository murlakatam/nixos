"""Unit tests for anibel.py (a local HTTP server, no anibel.net, no ffmpeg). Run from anywhere:
  nix shell nixpkgs#python3 -c python3 -B hosts/mediabox/anibel/test_anibel.py
"""
import http.server
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import anibel  # noqa: E402

BODY = bytes(range(256)) * 40


class Server(http.server.BaseHTTPRequestHandler):
    """Announces all of BODY, sends at most `limit` bytes of it per request, then closes."""
    limit = 4000

    def do_GET(self):
        start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(BODY) - start))
        self.end_headers()
        self.wfile.write(BODY[start:start + self.limit])

    def log_message(self, *a):
        pass


class GetBytes(unittest.TestCase):
    def fetch(self, retries):
        srv = http.server.HTTPServer(("127.0.0.1", 0), Server)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        dest = os.path.join(d.name, "f")
        with mock.patch.object(anibel, "RETRIES", retries), mock.patch.object(anibel.time, "sleep"):
            try:
                anibel.get_bytes(f"http://127.0.0.1:{srv.server_port}/f", dest)
            finally:
                self.dest = dest
        return dest

    def test_short_reads_are_resumed(self):
        with open(self.fetch(3), "rb") as f:
            self.assertEqual(f.read(), BODY)

    def test_still_short_after_the_retries(self):
        with self.assertRaises(anibel.ApiChanged):
            self.fetch(2)
        self.assertFalse(os.path.exists(self.dest))


class Interrupted(BaseException):
    """The worker is killed: no except clause runs."""


class Rerun(unittest.TestCase):
    def rerun_after(self, first, check_between):
        """Run a request whose check ends in `first`, then again with a good check: the file must be checked again."""
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "x")
            req = {"slug": "x", "episodes": "1", "out": out, "audioOnly": False}
            meta = {"kind": "series", "slug": "x", "episodes": [{"episode": 1, "dub": True, "sub": False,
                                                                "sources": [{"type": "dub", "host": "hls", "duration": 1400}]}]}

            def fetch(src, work, dest, *a):
                open(os.path.join(work, "part"), "w").close()
                open(dest, "w").close()
            check = mock.Mock(side_effect=[first, 1400.0])
            with mock.patch.multiple(anibel, STAGING=d, WORK=os.path.join(d, ".work"), show=lambda *a: meta, free_ok=mock.DEFAULT,
                                     out_dir=lambda *a: out, fetch_hls=fetch, check_output=check):
                check_between(lambda: anibel.run_request(req, mock.Mock()), lambda: (len(os.listdir(out)), len(os.listdir(os.path.join(d, ".work")))))
                files, failed = anibel.run_request(req, mock.Mock())
                self.assertEqual(os.listdir(os.path.join(d, ".work")), [])
                anibel.run_request(req, mock.Mock())  # checked now: "already there"
            self.assertEqual((len(files), failed, check.call_count), (1, [], 2))

    def test_failed_check(self):
        def between(run, left):
            self.assertEqual(run(), ([], [1]))
            self.assertEqual(left(), (0, 0))
        self.rerun_after(RuntimeError("cut short"), between)

    def test_killed_before_the_check_ended(self):
        def between(run, left):
            self.assertRaises(Interrupted, run)
            self.assertEqual(left(), (1, 1))
        self.rerun_after(Interrupted(), between)


class Drive(unittest.TestCase):
    def test_size_mismatch_says_the_sizes(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "drive.mkv"), "wb") as f:
                f.write(b"12345")
            with self.assertRaisesRegex(RuntimeError, "size 5 != 9"):
                anibel.drive_raw({"id": "x", "size": 9}, d, "ep 1", mock.Mock())
            self.assertEqual(os.listdir(d), [])


if __name__ == "__main__":
    unittest.main()
