"""Unit tests for arr_tools.py (no network). Run from anywhere:
  nix shell nixpkgs#python3 -c python3 -B hosts/mediabox/arr-tools/test_arr_tools.py
"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arr_tools as a  # noqa: E402

DIR = "/srv/media/Transmission/complete/radarr/"


def record(mid=94, message="Unable to parse file", state="importPending"):
    return {"movieId": mid, "title": "unfaithful.mkv", "downloadId": "AB", "trackedDownloadState": state,
            "quality": {"quality": {"name": "HDTV-720p"}}, "languages": [{"id": 1}],
            "statusMessages": [{"title": "unfaithful.mkv", "messages": [message]}]}


class Radarr:
    def __init__(self, records, has_file=False, rejections=("Unknown Movie",), videos=1):
        self.records, self.has_file, self.posted = records, has_file, []
        self.found = [{"path": f"{DIR}{i}.mkv", "rejections": [{"reason": x} for x in rejections]}
                      for i in range(videos)]

    def get(self, path, **params):
        if path == "queue":
            return {"records": self.records}
        return self.found if path == "manualimport" else {"hasFile": self.has_file}

    def post(self, path, body):
        self.posted.append(body)
        return {"id": 1}


class ImportStuck(unittest.TestCase):
    def run_op(self, *args, dry_run=None, **kw):
        radarr = Radarr(*args, **kw)
        return a.op_radarr_import_stuck(radarr, {"dry_run": dry_run}), radarr.posted

    def test_imports_into_the_grabbed_movie(self):
        out, posted = self.run_op([record()])
        f = posted[0]["files"][0]
        self.assertEqual((f["movieId"], f["downloadId"], f["path"]), (94, "AB", DIR + "0.mkv"))
        self.assertEqual(f["quality"]["quality"]["name"], "HDTV-720p")
        self.assertEqual(posted[0]["importMode"], "copy")
        self.assertEqual(out[0]["command"], 1)

    def test_dry_run_posts_nothing(self):
        out, posted = self.run_op([record()], dry_run=True)
        self.assertEqual((posted, out[0]["file"]), ([], DIR + "0.mkv"))

    def test_leaves_other_items_alone(self):
        by_id = "Found matching movie via grab history, but release was matched to movie by ID. Manual Import required."
        for r in (record(message=by_id), record(mid=None), record(state="downloading"), record(state="importBlocked")):
            self.assertEqual(self.run_op([r]), ([], []))

    def test_skips(self):
        for kw in ({"has_file": True}, {"videos": 2}, {"videos": 0}, {"rejections": ["Unknown Movie", "Sample"]}):
            out, posted = self.run_op([record()], **kw)
            self.assertEqual(posted, [])
            self.assertIn("skipped", out[0])

    def test_one_import_per_movie(self):
        self.assertEqual(len(self.run_op([record(), record()])[1]), 1)


class ManualImport(unittest.TestCase):
    def posted_id(self, output):
        radarr = Radarr([{"downloadId": "AB", "outputPath": output}])
        a.op_radarr_manual_import(radarr, {"movie": 85, "folder": DIR, "files": [DIR + "0.mkv"]})
        return radarr.posted[0]["files"][0]["downloadId"]

    def test_names_the_download_the_file_came_from(self):
        self.assertEqual(self.posted_id(DIR + "0.mkv"), "AB")
        self.assertEqual(self.posted_id(DIR), "AB")

    def test_no_download_for_other_files(self):
        for output in (DIR + "0", DIR + "1.mkv", "", None, "/srv/media/Transmission/complete"):
            self.assertIsNone(self.posted_id(output))


class Transmission:
    def __init__(self, torrent, host):
        self.torrent, self.host, self.removed = torrent, host, []

    def rpc(self, method, arguments):
        if method == "torrent-remove":
            self.removed += arguments["ids"]
        if arguments.get("fields") == ["trackers"]:
            return {"torrents": [{"trackers": [{"announce": f"http://{self.host}/ann?pk=SECRET"}]}]}
        return {"torrents": [self.torrent]}


class History:
    def __init__(self, indexer):
        self.indexer = indexer

    def get(self, path, **params):
        return {"records": [{"eventType": "grabbed", "data": {"indexer": self.indexer}}] if self.indexer else []}


class Retire(unittest.TestCase):
    def retire(self, indexer=None, host="bt4.t-ru.org", linked=True, percent=1, dry_run=None, drop=None, extra=()):
        with tempfile.TemporaryDirectory() as root:
            down, lib = root + "/Transmission/repack", root + "/Media"
            os.makedirs(down)
            os.makedirs(lib)
            open(down + "/film.mkv", "w").close()
            if linked:
                os.link(down + "/film.mkv", lib + "/Film.mkv")
            open(down + "/unused.mkv", "w").close()
            files = [{"name": n} for n in ("film.mkv", *extra)]
            tr = Transmission({"id": 7, "name": "film.mkv", "downloadDir": down, "files": files,
                               "hashString": "A" * 40, "doneDate": time.time() - 60, "percentDone": percent}, host)
            seeding = a.Seeding(tr, History(indexer), History(None))
            with mock.patch.multiple(a, TRANSMISSION_ROOT=root + "/Transmission", LIBRARY=lib,
                                     COMPLETE=root + "/Transmission/complete"):
                try:
                    return a.op_transmission_retire(seeding, {"id": 7, "dry_run": dry_run, "drop_unused": drop}), tr.removed
                except a.OpError as e:
                    return str(e), tr.removed

    def test_rutracker_goes_at_once(self):
        for kw in ({"indexer": "RuTracker.org (Prowlarr)", "host": "x.org"}, {}):  # by history, by tracker host
            out, removed = self.retire(**kw)
            self.assertEqual((out["videoFiles"], removed), (1, [7]))
            self.assertNotIn("SECRET", str(out))

    def test_dry_run_removes_nothing(self):
        self.assertEqual(self.retire(dry_run=True)[1], [])

    def test_drop_unused(self):
        extra = ("unused.mkv", "never-downloaded.mkv")
        self.assertEqual(self.retire(extra=extra)[1], [])  # refused without the option
        out, removed = self.retire(extra=extra, drop=True)
        self.assertEqual((out["videoFiles"], out["unusedVideos"], removed), (1, ["unused.mkv"], [7]))
        self.assertEqual(self.retire(extra=extra, drop=True, linked=False)[1], [])  # library uses none
        self.assertIn("RuTracker torrents only", self.retire_baravik_drop())

    def retire_baravik_drop(self):
        with mock.patch.object(a, "BARAVIK_DAYS", 0), mock.patch.object(a, "in_root", return_value=True):
            return self.retire(indexer="Baravik (Prowlarr)", drop=True)[0]

    def test_refuses(self):
        for kw, why in (({"linked": False}, "not the library copy"), ({"percent": 0.9}, "not finished"),
                        ({"host": "opentrackr.org"}, "neither"), ({"host": "not-t-ru.org"}, "neither"),
                        ({"indexer": "anibel"}, "neither"), ({"indexer": "Baravik (Prowlarr)"}, "not under")):
            out, removed = self.retire(**kw)
            self.assertEqual(removed, [])
            self.assertIn(why, out)


class AddExtra(unittest.TestCase):
    def test_copies_once_and_only_known_kinds(self):
        with tempfile.TemporaryDirectory() as root:
            down, movie = root + "/Transmission", root + "/Media/Film (2012)"
            os.makedirs(down)
            os.makedirs(movie)
            with open(down + "/t.mkv", "w") as f:
                f.write("video")
            m = mock.Mock()
            m.radarr.get.return_value = {"path": movie}
            args = {"movie": 1, "file": down + "/t.mkv", "kind": "Trailers"}
            with mock.patch.multiple(a, TRANSMISSION_ROOT=down, LIBRARY=root + "/Media", op_plex_scan=mock.Mock()):
                out = a.op_library_add_extra(m, args)
                with open(movie + "/Trailers/t.mkv") as f:
                    self.assertEqual(f.read(), "video")
                self.assertEqual(out["extra"], movie + "/Trailers/t.mkv")
                self.assertEqual(os.listdir(movie + "/Trailers"), ["t.mkv"])  # no temp file left
                for bad in (args, {**args, "kind": "../x"}, {**args, "file": movie + "/Trailers/t.mkv"}):
                    with self.assertRaises(a.OpError):
                        a.op_library_add_extra(m, bad)


class Langrepack(unittest.TestCase):
    def test_may_call_exactly_what_it_calls(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "../langrepack/langrepack.py"), encoding="utf-8") as f:
            called = {op for op in a.re.findall(r'"([a-z]+\.[a-z.-]+)"', f.read()) if op in a.OPS}
        self.assertEqual(a.USER_OPS["langrepack"], called)

    def call(self, op, allowed):
        ours, theirs = a.socket.socketpair()
        with ours, theirs:
            ours.sendall(a.json.dumps({"op": op}).encode() + b"\n")
            with mock.patch.dict(a.OPS, {op: ("x", lambda x, args: "ran")}), mock.patch.object(a, "log"):
                a.Handler(theirs, None, mock.Mock(allowed={os.getuid(): allowed}))
            return a.json.loads(ours.recv(65536))

    def test_other_ops_are_refused(self):
        ops = a.USER_OPS["langrepack"]
        self.assertEqual(self.call("radarr.delete-movie", ops), {"ok": False, "error": "op not allowed for this user"})
        self.assertTrue(self.call("library.swap", ops)["ok"])
        self.assertTrue(self.call("radarr.delete-movie", a.OPS)["ok"])

    def test_move_waits_for_active_jobs_in_the_folder(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            cur, jobs = f"{d}/Kids/X (2001)", f"{d}/jobs"
            for p in (cur, f"{d}/Regular", jobs):
                os.makedirs(p)
            arr = mock.Mock()
            arr.name = "radarr"
            arr.get = lambda path, **kw: {"rootfolder": [{"path": f"{d}/Kids"}, {"path": f"{d}/Regular"}], "queue": {}}.get(path, {"path": cur})
            arr.request = lambda *args, **kw: os.rename(cur, f"{d}/Regular/X (2001)")
            mover = a.Mover(arr, None, None, a.threading.Lock())

            def move(state, path):
                with open(f"{jobs}/x.json", "w") as f:
                    a.json.dump({"state": state, "path": path}, f)
                return a.op_radarr_move(mover, {"id": 1, "root": f"{d}/Regular"})
            with mock.patch.multiple(a, LIBRARY=d, JOBS=jobs, op_plex_scan=mock.DEFAULT, log=mock.DEFAULT), mock.patch.object(a.time, "sleep"):
                for state in ("donor_download", "base_download", "ready", "retag", "merging", "verified", "swapped"):
                    with self.assertRaisesRegex(a.OpError, f"langrepack job x is {state}"):
                        move(state, f"{cur}/x.mkv")
                self.assertTrue(move("ready", f"{d}/Kids/X (2001) II/x.mkv")["moved"])  # a folder that only starts the same


if __name__ == "__main__":
    unittest.main()
