"""Unit tests for langrepack.py (no media, no arr-tools). Run from anywhere:
  nix shell --impure --expr 'with import <nixpkgs> {}; python3.withPackages (p: [p.numpy])' -c python3 -B hosts/mediabox/langrepack/test_langrepack.py
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import langrepack as lr  # noqa: E402


def media(duration=5400.0, audio=("rus", "bel"), subs=1):
    streams = [{"index": 0, "type": "video"}]
    streams += [{"index": 1 + i, "type": "audio", "language": x, "default": i == 0, "forced": False} for i, x in enumerate(audio)]
    streams += [{"index": 9 + i, "type": "subtitle", "language": "rus", "default": False, "forced": False} for i in range(subs)]
    return {"path": "x", "duration": duration, "streams": streams}


class Retag(unittest.TestCase):
    def run_retag(self, new):
        """The final state after a retag whose output probes as `new`; None = handed to swap."""
        with tempfile.TemporaryDirectory() as d:
            lib = os.path.join(d, "film.mkv")
            open(lib, "w").close()
            os.chmod(lib, 0o664)
            j = {"id": "film", "path": lib, "state": "retag"}
            with mock.patch.multiple(lr, OUT_DIR=os.path.join(d, "out"), JOBS=os.path.join(d, "jobs"), retag=mock.DEFAULT,
                                     swap=mock.DEFAULT, grp_name=lambda gid: "media",
                                     probe=lambda path: media() if path == lib else new) as m:
                lr.work_one(j)
                self.assertTrue(m["retag"].called)
                return None if m["swap"].called else j["state"]

    def test_good_output_is_swapped(self):
        for new in (media(5399.6), media(5410.0)):
            self.assertIsNone(self.run_retag(new))

    def test_lossy_output_is_not_swapped(self):
        for new in (media(5000.0), media(None), media(audio=("bel",)), media(subs=0)):
            self.assertEqual(self.run_retag(new), "review")


if __name__ == "__main__":
    unittest.main()
