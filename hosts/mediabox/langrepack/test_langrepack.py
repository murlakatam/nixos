"""Unit tests for langrepack.py (no media, no arr-tools). Run from anywhere:
  nix shell --impure --expr 'with import <nixpkgs> {}; python3.withPackages (p: [p.numpy])' -c python3 -B hosts/mediabox/langrepack/test_langrepack.py
"""
import argparse
import errno
import json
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


class Queue(unittest.TestCase):
    """Job files in a temporary queue; arr-tools is a dict op -> (result, error)."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.replies, self.calls = {}, []

        def arr(op, *args, timeout=None):
            self.calls.append(op)
            return self.replies[op]
        p = mock.patch.multiple(lr, JOBS=d.name, OUT_DIR=os.path.join(d.name, "out"), arr=arr)
        p.start()
        self.addCleanup(p.stop)

    def add(self, jid, state, **kw):
        lr.save({"id": jid, "title": jid, "path": f"/x/{jid}.mkv", **kw}, state)

    def job(self, jid):
        with open(lr.job_path(jid)) as f:
            return json.load(f)

    def test_a_job_file_must_be_named_after_its_id(self):
        self.add("good", "ready")
        for name, text in (("other", '{"id": "good"}'), ("--clear", '{"id": "--clear"}'), ("..", '{"id": ".."}'), ("", '{"id": ""}'),
                           ("a\nb", '{"id": "a\\nb"}'), ("list", "[]"), ("cut", "{")):
            with open(lr.job_path(name), "w") as f:
                f.write(text)
        os.mkdir(os.path.join(lr.JOBS, "donors"))
        with open(lr.job_path("donors/X.S01"), "w") as f:
            f.write('{"id": "../../x"}')
        with mock.patch.object(lr.sys, "stderr"):
            self.assertEqual([j["id"] for j in lr.load_jobs()], ["good"])
            self.assertEqual(lr.load_jobs(["--clear"]) + lr.load_season_donors(), [])

    def test_enqueued_ids_never_start_with_a_dash_or_dot(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(lr, "probe", lambda path: media(audio=("bel",))), \
                mock.patch("builtins.print"):
            film, show = os.path.join(d, "-.Film (2001)", "-.Film.2001.mkv"), os.path.join(d, "...Show (2012)")
            for f in (film, os.path.join(show, "S01E02.mkv")):
                os.mkdir(os.path.dirname(f))
                open(f, "w").close()
            args = {"title": None, "year": None, "alt": None, "lang": None}
            self.assertEqual(lr.cmd_enqueue(argparse.Namespace(file=film, **args)), 0)
            self.assertEqual(lr.cmd_enqueue_series(argparse.Namespace(dir=show, force_lang=False, track_langs=None, **args)), 0)
        self.assertEqual([j["id"] for j in lr.load_jobs()], ["Film.2001", "Show.S01E002"])

    def test_save_does_not_follow_symlinks(self):
        """A sandboxed agent owns jobs/ and out/ too: planted symlinks must not lead a save into eugene's home."""
        self.add("film", "review", candidates=[1])
        with tempfile.TemporaryDirectory() as home:
            os.mkdir(os.path.join(home, "samples"))
            rc = os.path.join(home, "rc")
            open(rc, "w").close()
            os.symlink(rc, lr.job_path("film") + ".tmp")
            self.add("film", "review", candidates=[1])
            self.assertEqual(os.path.getsize(rc), 0)
            os.mkdir(lr.OUT_DIR)
            os.symlink(home, os.path.join(lr.OUT_DIR, "film"))
            self.assertRaises(ValueError, self.add, "film", "ready", candidates=[1])
            self.assertRaises(ValueError, lr.out_folder, "film")
            os.symlink(rc, os.path.join(lr.JOBS, ".lock"))
            self.assertRaises(OSError, lr.lock_fd, ".lock")
            os.symlink(home, os.path.join(lr.JOBS, "link"))
            with mock.patch.object(lr, "JOBS", os.path.join(lr.JOBS, "link")):
                self.assertRaises(ValueError, self.add, "settings", "ready")
            self.assertEqual(sorted(os.listdir(home)), ["rc", "samples"])

    def test_an_output_outside_its_folder_is_left_alone(self):
        with tempfile.NamedTemporaryFile() as f:
            for state in ("merging", "verified"):
                self.add("film", state, out=f.name, base_stat={"ino": 1, "mtime": 1})
                lr.resume_orphans(True)
                self.assertTrue(os.path.exists(f.name))
                self.assertEqual((self.job("film")["state"], self.calls), ("review", []))

    def drop_season(self):
        with mock.patch("builtins.print"):
            return lr.cmd_drop_season(argparse.Namespace(key="X.S01", why="wrong show"))

    def season(self):
        pack = {"torrent": 7, "name": "pack", "title": "pack"}
        self.add("donors/X.S01", "ready", donor=pack)
        for ep, state in ((1, "ready"), (2, "review"), (3, "done")):
            self.add(f"X.S01E00{ep}", state, episode=ep, donor_key="X.S01", donor=pack)
        self.replies = {"transmission.list": ([{"id": 7, "name": "pack"}], None), "transmission.remove": ({}, None)}
        return pack

    def test_drop_season_with_unfinished_episodes(self):
        self.season()
        self.assertEqual(self.drop_season(), 0)
        self.assertIn("transmission.remove", self.calls)
        self.assertEqual([self.job(f"X.S01E00{e}")["state"] for e in (1, 2, 3)], ["need_rus", "need_rus", "done"])
        self.assertIsNone(self.job("X.S01E001")["donor"])

    def test_drop_season_keeps_a_pack_others_use(self):
        self.add("film", "ready", donor=self.season())
        self.assertEqual(self.drop_season(), 2)
        self.assertEqual(self.calls, [])

    def next_base(self, err):
        self.add("film", "bel_found", bel_hits=[{"title": "r", "handle": "h", "score": 1}])
        self.replies = {"transmission.add": (None, err)}
        lr.next_base(self.job("film"))
        return self.job("film")["state"]

    def test_expired_handle_waits_for_a_new_search(self):
        self.assertEqual(self.next_base("unknown or expired release handle (handles live 24 h and are lost on a restart; search again)"),
                         "rus_only")

    def test_other_add_errors_are_retried(self):
        self.assertEqual(self.next_base("timeout"), "bel_found")

    def test_a_crashing_job_does_not_stop_the_run(self):
        self.add("a", "donor_download", donor={})
        self.add("b", "donor_download", donor={})
        seen = []

        def check(j, slot="donor"):
            seen.append(j["id"])
            j["donor"]["half"] = "made"
            raise KeyError("torrent")
        with mock.patch.object(lr, "check_download", check), mock.patch("builtins.print"), mock.patch.object(lr, "CRASHED", []):
            lr.step_jobs(None)
            lr.step_jobs(None)
            self.assertEqual(lr.CRASHED, ["a", "b"] * 2)
        self.assertEqual(seen, ["a", "b"] * 2)
        self.assertEqual([h["note"] for h in self.job("a")["history"]], ["", "crash: KeyError: 'torrent'"])  # noted once
        self.assertEqual((self.job("a")["state"], self.job("a")["donor"]), ("donor_download", {}))

    def test_a_failed_save_stops_the_run(self):
        """A full disk is no job's fault: nothing more may be started whose result could not be saved."""
        self.add("a", "donor_download", donor={})
        self.add("b", "donor_download", donor={})
        seen = []

        def check(j, slot="donor"):
            seen.append(j["id"])
            lr.save(j, "ready")
        for code in (errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES):
            with mock.patch.object(lr, "check_download", check), mock.patch.object(lr.os, "replace", side_effect=OSError(code, "x")):
                self.assertRaises(OSError, lr.step_jobs, None)
        self.assertEqual(seen, ["a"] * 4)
        self.assertEqual(self.job("a")["state"], "donor_download")

    def test_tick_fails_after_a_crash(self):
        self.add("a", "swapped", donor={"torrent": 1})
        self.replies = {"library.purge-replaced": ({}, None)}
        for find, rc in ((mock.Mock(side_effect=KeyError("x")), 1), (lambda d: (None, None), 0)):
            with mock.patch.object(lr, "find_torrent", find), mock.patch.object(lr, "CRASHED", []), mock.patch("builtins.print"), \
                    mock.patch.object(lr, "OVERRIDE", os.path.join(lr.JOBS, ".override")):
                self.assertEqual(lr.cmd_tick(argparse.Namespace(window="daytime")), rc)
        self.assertEqual(self.job("a")["state"], "done")


if __name__ == "__main__":
    unittest.main()
