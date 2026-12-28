"""Unit tests for deploy_bot.py (no Telegram, no root). Run from anywhere:
  nix shell nixpkgs#python3 -c python3 -B hosts/mediabox/deploy/test_deploy_bot.py
"""
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deploy_bot as b  # noqa: E402

A = "a" * 40
P = "b" * 40
TS = "2026-12-09T16:30:14+11:00"


class Messages(unittest.TestCase):
    def test_clean_summary(self):
        self.assertEqual(b.clean_summary("  two\nlines\x07\tok "), "two lines ok")
        self.assertEqual(b.clean_summary(None), "")
        long = b.clean_summary("x" * 1000)
        self.assertEqual(len(long), b.SUMMARY_MAX)
        self.assertTrue(long.endswith("…"))

    def test_request_with_summary(self):
        m = b.request_message(A, "feat: <x> & y", P, ["feat: <x> & y", "fix: z"], "adds <b>bold</b> thing")
        self.assertIn("🛎", m)
        self.assertIn("<code>aaaaaaa</code>", m)
        self.assertIn("feat: &lt;x&gt; &amp; y", m)
        self.assertIn("<b>Agent:</b> adds &lt;b&gt;bold&lt;/b&gt; thing", m)
        self.assertIn("2 commits since running <code>bbbbbbb</code>", m)
        self.assertIn(f'{b.GITHUB}compare/{P[:12]}...{A[:12]}', m)
        self.assertIn("• fix: z", m)  # a summary never hides the other commits
        self.assertNotIn("+", m.replace("+11", ""))  # no diffstat

    def test_long_subjects_hide_nothing(self):
        for ch in "x&":
            commits = [ch * 5000] * 9 + ["the last one", "over the limit"]
            m = b.request_message(A, commits[0], P, commits, ch * b.SUMMARY_MAX)
            self.assertLess(len(m), 4000)  # send() cuts there
            for part in ("• the last one", "• … 1 more", "compare</a>"):
                self.assertIn(part, m)
            self.assertNotRegex(m, r"&(?!amp;)")  # no half entity: Telegram would refuse the message

    def test_request_without_summary(self):
        commits = [f"c{i}" for i in range(12)]
        m = b.request_message(A, "c0", P, commits, "")
        self.assertIn("• c1", m)
        self.assertIn("• … 2 more", m)
        self.assertNotIn("• c11", m)
        self.assertIn("12 commits since", m)

    def test_request_not_ancestor_and_redeploy(self):
        self.assertIn("running bbbbbbb is not an ancestor", b.request_message(A, "s", P, None, ""))
        self.assertIn("running revision unknown", b.request_message(A, "s", None, None, ""))
        self.assertIn("re-deploy", b.request_message(A, "s", A, None, ""))

    def test_state_message(self):
        r = {"state": "failed", "text": "health check failed: <x>", "recovery": "rolled back; still running bbbbbbb"}
        self.assertEqual(b.state_message(A, r),
                         "❌ <b>Deploy failed</b> <code>aaaaaaa</code>\nhealth check failed: &lt;x&gt;\n"
                         "🔙 rolled back; still running bbbbbbb")
        for st, emoji in [("deployed", "✅"), ("denied", "🚫"), ("expired", "⌛"), ("superseded", "↪️"), ("building", "👍")]:
            self.assertTrue(b.state_message(A, {"state": st, "text": "t"}).startswith(emoji))
        self.assertEqual(b.state_line(A, r), "aaaaaaa: failed: health check failed: <x>; rolled back; still running bbbbbbb")


class Outcome(unittest.TestCase):
    def out(self, *lines, running=P):
        return b.outcome([f"{TS} {x}" for x in lines], running, lambda s: f"subject of {s[:7]}")

    def test_switched(self):
        self.assertEqual(self.out(f"build {A}", f"test-activate {A}: /nix/store/x-new (previous /nix/store/y)",
                                  f"ok {A}: switched to /nix/store/x-new", running=A),
                         (A, "deployed", "mediabox now runs aaaaaaa: subject of aaaaaaa", ""))

    def test_already_running(self):
        self.assertEqual(self.out(f"ok {A}: already running /nix/store/x")[2],
                         "mediabox already runs aaaaaaa: subject of aaaaaaa")

    def test_health_check_rollback(self):
        sha, st, text, rec = self.out(
            f"test-activate {A}: /nix/store/x-new (previous /nix/store/y-old)",
            "rollback: activating /nix/store/y-old (health check failed: sshd not reachable on 192.168.1.5:22)")
        self.assertEqual((sha, st), (A, "failed"))
        self.assertEqual(text, "health check failed: sshd not reachable on 192.168.1.5:22")
        self.assertEqual(rec, "rolled back; still running bbbbbbb")

    def test_rollback_itself_failed(self):
        sha, st, text, rec = self.out(
            f"test-activate {A}: /nix/store/x",
            "rollback: activating /nix/store/y (unit stopped mid-deploy (result: timeout))",
            "rollback: switch-to-configuration test failed")
        self.assertEqual(text, "unit stopped mid-deploy (result: timeout)")
        self.assertIn("rollback FAILED", rec)

    def test_refused(self):
        sha, st, text, rec = self.out(f"refused {A}: origin/main is {P}")
        self.assertEqual((sha, st, text), (A, "failed", "refused: origin/main is bbbbbbb"))
        self.assertEqual(rec, "nothing changed; still running bbbbbbb")

    def test_not_final(self):
        self.assertIsNone(self.out(f"build {A}"))
        self.assertIsNone(self.out(f"test-activate {A}: /nix/store/x"))
        self.assertIsNone(b.outcome([], P, str))

    def test_no_store_paths(self):
        for res in [self.out(f"ok {A}: switched to /nix/store/x"),
                    self.out(f"test-activate {A}: /nix/store/x", "rollback: activating /nix/store/y (current-system is not /nix/store/x)")]:
            self.assertNotIn("/nix/store", " ".join(res))


class WithState(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        d = self.d.name
        b.STATES, b.REPORTED, b.DEPLOY_LOG = f"{d}/states.json", f"{d}/last-reported", f"{d}/deploy.log"
        b.states, b.OWNER = {}, 1
        self.sent = []
        self.orig = b.send, b.running_rev, b.subject
        b.send = lambda text, **kw: self.sent.append(text) or {"message_id": len(self.sent)}
        b.running_rev = lambda: P
        b.subject = lambda s: "subj"

    def tearDown(self):
        b.send, b.running_rev, b.subject = self.orig
        self.d.cleanup()

    def test_report_result_once_and_persisted(self):
        with open(b.DEPLOY_LOG, "w") as f:
            f.write(f"{TS} test-activate {A}: /nix/store/x\n{TS} rollback: activating /nix/store/y (health check failed: gateway 1.2.3.4 unreachable)\n")
        self.assertTrue(b.report_result())
        self.assertIsNone(b.report_result())  # not twice
        self.assertEqual(len(self.sent), 1)
        self.assertIn("❌", self.sent[0])
        self.assertIn("🔙 rolled back; still running bbbbbbb", self.sent[0])
        b.states = {}
        b.load_states()  # as after a restart
        self.assertEqual(b.status(A), f"failed\taaaaaaa: failed: health check failed: gateway 1.2.3.4 unreachable; rolled back; still running {P[:7]}")

    def test_send_failure_retries(self):
        with open(b.DEPLOY_LOG, "w") as f:
            f.write(f"{TS} ok {A}: switched to /nix/store/x\n")
        b.send = lambda text, **kw: None
        self.assertIsNone(b.report_result())
        b.send = lambda text, **kw: self.sent.append(text) or {"message_id": 1}
        self.assertTrue(b.report_result())
        self.assertEqual(self.sent, ["✅ <b>Deployed</b> <code>aaaaaaa</code>\nmediabox now runs aaaaaaa: subj"])

    def ask_again(self, unit="inactive"):
        run = mock.Mock(return_value=mock.Mock(stdout=unit + "\n"))
        with mock.patch.multiple(b, fetch_head=lambda: A, describe=lambda *a: "msg", tg=lambda *a, **kw: None, pending=None), \
                mock.patch.object(b.subprocess, "run", run):
            reply = b.request("")
            if b.pending:
                b.pending["expires"] = 0
                b.expire_pending()
        return reply, b.get_state(A)["state"]

    def test_expired_request_for_a_deployed_commit(self):
        b.record(A, "deployed", "mediabox now runs it")
        self.assertEqual(self.ask_again()[1], "deployed")
        self.assertEqual(b.get_state(A)["text"], "mediabox now runs it")

    def test_expired_request_for_a_new_commit(self):
        b.record(A, "failed", "x")
        self.assertEqual(self.ask_again()[1], "expired")

    def test_request_while_building(self):
        b.record(A, "building", "b")
        self.assertEqual(self.ask_again("activating"), (f"already building {A}", "building"))
        self.assertEqual(self.sent, [])
        self.assertTrue(self.ask_again("failed")[0].startswith("requested"))  # stale: its unit ended unseen

    def test_status_unknown_and_overview(self):
        self.assertEqual(b.status(A), f"unknown\tno record of {A[:12]}")
        b.record(A, "requested", "subj")
        self.assertEqual(b.status(""), "pending: none\nlast: aaaaaaa: requested: subj")

    def test_handle_over_socket(self):
        b.ALLOWED_UIDS = {os.getuid()}
        b.record(A, "building", "building…")
        s, c = socket.socketpair()
        c.sendall(f"status {A}\n".encode())
        b.handle(s)
        with c, c.makefile() as f:
            self.assertEqual(f.read(), "building\taaaaaaa: building: building…\n")
        b.ALLOWED_UIDS = set()
        s, c = socket.socketpair()
        c.sendall(f"status {A}\n".encode())
        b.handle(s)
        with c, c.makefile() as f:
            self.assertEqual(f.read(), "not allowed\n")


class Watcher(unittest.TestCase):
    """watch() against a fake bot socket that answers `status <sha>` from a script."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        os.environ["XDG_RUNTIME_DIR"] = self.d.name
        self.orig = b.SOCK, b.notify
        b.SOCK = f"{self.d.name}/sock"
        self.notes = []
        b.notify = lambda term, text: self.notes.append((term, text))

    def tearDown(self):
        b.SOCK, b.notify = self.orig
        self.d.cleanup()

    def serve(self, script):
        """script: replies in order; None closes without replying (bot restarting)."""
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(b.SOCK)
        srv.listen(8)
        self.asked = []

        def loop():
            for reply in script:
                conn, _ = srv.accept()
                with conn:
                    self.asked.append(conn.makefile().readline().strip())
                    if reply is not None:
                        conn.sendall((reply + "\n").encode())
            srv.close()
        threading.Thread(target=loop, daemon=True).start()

    def test_state_changes_until_final(self):
        self.serve(["requested\taaaaaaa: requested: s",
                    "building\taaaaaaa: building: b",
                    None,  # bot restarted mid-deploy
                    "building\taaaaaaa: building: b",
                    "deployed\taaaaaaa: deployed: mediabox now runs aaaaaaa: s"])
        b.watch(A, "t9", interval=0, limit=30)
        self.assertEqual(self.notes, [("t9", "[deploy] aaaaaaa: building: b"),
                                      ("t9", "[deploy] aaaaaaa: deployed: mediabox now runs aaaaaaa: s")])
        self.assertEqual(set(self.asked), {f"status {A}"})

    def test_denied_is_final(self):
        self.serve(["denied\taaaaaaa: denied: nothing changed"])
        b.watch(A, "t9", interval=0, limit=30)
        self.assertEqual(self.notes, [("t9", "[deploy] aaaaaaa: denied: nothing changed")])

    def test_gives_up_after_limit(self):
        self.serve(["requested\taaaaaaa: requested: s"] * 50)
        b.watch(A, "t9", interval=0.05, limit=0.3)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("stopped watching", self.notes[0][1])
        self.assertIn("last state requested", self.notes[0][1])

    def test_one_watcher_per_terminal_and_sha(self):
        import fcntl
        path = f"{self.d.name}/mediabox-deploy-watch-{A[:12]}-t9"
        with open(path, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            b.watch(A, "t9", interval=0, limit=30)  # returns at once, asks nothing
        self.assertEqual(self.notes, [])

    def test_request_watches_own_terminal(self):
        b.SOCK = f"{self.d.name}/sock"
        cases = [({"HC_TERMINAL_ID": "t1", "OPENCODE_REPORT_FROM": "t2"}, "t1"),
                 ({"OPENCODE_REPORT_FROM": "t2"}, "t2"),  # inside the opencode sandbox
                 ({"OPENCODE_REPORT_FROM": ""}, None)]
        self.serve([f"requested {A}; waiting"] * len(cases))
        for env, term in cases:
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(b.shutil, "which", return_value="hc"), \
                    mock.patch.object(b.subprocess, "Popen") as popen, mock.patch("builtins.print"):
                b.client_request("")
            self.assertEqual(popen.call_args[0][0][-1] if popen.called else None, term)


if __name__ == "__main__":
    unittest.main(verbosity=1)
