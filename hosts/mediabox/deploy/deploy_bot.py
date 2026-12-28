"""mediabox-deploy-bot: Telegram approval for mediabox-deploy@<sha> (see ../deploy-bot.nix).

serve                    long-poll Telegram (outbound only) + unix socket for agents (SO_PEERCRED uid gate)
request [--summary TEXT] (agents) ask for a deploy of origin/main's current head (never a chosen sha);
                         TEXT is the agent's short summary of the change, shown to the owner
status [SHA]             (agents) the pending request and the last result, or one sha's state
watch SHA TERMINAL       (started by request) tell an hc terminal about SHA's state changes

One request at a time. The approval message shows the commit, the agent's summary, the commit
subjects, a compare link and one-shot Approve/Deny buttons that only the allow-listed Telegram user
can press and that expire. Approve starts mediabox-deploy@<sha>.service (polkit allows exactly that
unit name for this user); root re-checks that <sha> is still origin/main's head.
Per-sha states: requested, building, deployed, failed, denied, expired, superseded (the last five
are final). They live in $STATE_DIRECTORY/states.json, so they survive the bot restarting itself.
"""
import argparse
import fcntl
import html
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

SOCK = "/run/mediabox-deploy-bot/sock"
REPO_URL = "https://github.com/murlakatam/nixos.git"
GITHUB = "https://github.com/murlakatam/nixos/"
DEPLOY_LOG = "/var/log/mediabox-deploy/deploy.log"
EXPIRE_S = 15 * 60
MAX_SUBJECTS = 10
SUMMARY_MAX = 400
SUBJECT_MAX = 150
KEEP_STATES = 30
FINAL_STATES = {"deployed", "failed", "denied", "expired", "superseded"}
EMOJI = {"building": "👍", "deployed": "✅", "failed": "❌", "denied": "🚫", "expired": "⌛", "superseded": "↪️"}
TITLE = {"building": "Approved", "deployed": "Deployed", "failed": "Deploy failed",
         "denied": "Denied", "expired": "Expired", "superseded": "Superseded"}
SHA = r"[0-9a-f]{40}"

lock = threading.Lock()  # pending
pending = None  # dict(nonce, sha, message_id, expires)
states_lock = threading.Lock()
states = {}  # sha -> dict(state, text, recovery, t)
report_lock = threading.Lock()


def log(msg):
    print(msg, flush=True)


def esc(s):
    return html.escape(s, quote=False)


def esc_cap(s, n):
    """Escaped and at most n characters after escaping (send() cuts the whole message), never half an entity."""
    s = esc(s)
    return s if len(s) <= n else re.sub(r"&[^;]*$", "", s[:n - 1]) + "…"


def short(sha):
    return sha[:7] if sha else "an unknown revision"


def clean_summary(s):
    """The agent's summary is untrusted display text: one line, no control characters, capped."""
    s = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", s or "")).strip()
    return s if len(s) <= SUMMARY_MAX else s[:SUMMARY_MAX - 1] + "…"


def tidy(reason):
    """Log text for people: no store paths, 7-char shas."""
    reason = re.sub(r"/nix/store/\S+", "<store path>", reason)
    return re.sub(r"\b([0-9a-f]{7})[0-9a-f]{33}\b", r"\1", reason)


# --- messages (pure) ---------------------------------------------------------------------------

def request_message(sha, subject, run, commits, summary):
    """commits: subjects of run..sha (newest first), or None if run is unknown or not an ancestor."""
    out = [f"🛎 <b>Deploy request</b> <code>{sha[:7]}</code>", esc_cap(subject, SUBJECT_MAX)]
    if summary:
        out += ["", f"<b>Agent:</b> {esc_cap(summary, SUMMARY_MAX)}"]
    if commits and len(commits) > 1:  # always: a summary must not hide what else is in the deploy
        out += [""] + [f"• {esc_cap(c, SUBJECT_MAX)}" for c in commits[:MAX_SUBJECTS]]
        if len(commits) > MAX_SUBJECTS:
            out.append(f"• … {len(commits) - MAX_SUBJECTS} more")
    out.append("")
    if run == sha:
        out.append("Already the running commit (re-deploy).")
    elif commits is not None:
        n = len(commits)
        out.append(f"{n} commit{'s' * (n != 1)} since running <code>{run[:7]}</code> · "
                   f'<a href="{GITHUB}compare/{run[:12]}...{sha[:12]}">compare</a>')
    else:
        why = f"running {run[:7]} is not an ancestor" if run else "running revision unknown"
        out.append(f'{why} · <a href="{GITHUB}commit/{sha}">commit</a>')
    out.append(f"Expires in {EXPIRE_S // 60} min.")
    return "\n".join(out)


def state_message(sha, r):
    out = [f"{EMOJI[r['state']]} <b>{TITLE[r['state']]}</b> <code>{sha[:7]}</code>", esc(r["text"])]
    if r.get("recovery"):
        out.append("🔙 " + esc(r["recovery"]))
    return "\n".join(out)


def state_line(sha, r):
    """One plain line for agents (status SHA, hc send)."""
    return f"{sha[:7]}: {r['state']}: {r['text']}" + (f"; {r['recovery']}" if r.get("recovery") else "")


def outcome(lines, running, subject):
    """(sha, state, text, recovery) if deploy.log's last line is a final result, else None.

    running: the commit running now (after any rollback); subject(sha): its commit subject."""
    if not lines:
        return None
    body = lines[-1].partition(" ")[2]
    m = re.match(rf"ok ({SHA}): (already running)?", body)
    if m:
        verb = "already runs" if m[2] else "now runs"
        return m[1], "deployed", f"mediabox {verb} {m[1][:7]}: {subject(m[1])}", ""
    m = re.match(r"refused (\S+): (.*)", body)
    if m:
        return m[1], "failed", "refused: " + tidy(m[2]), f"nothing changed; still running {short(running)}"
    if body.startswith("rollback: "):
        sha = next((m[1] for line in reversed(lines)
                    if (m := re.match(rf"\S+ test-activate ({SHA}):", line))), "unknown")
        reasons = [m[1] for line in lines[-2:]
                   if (m := re.match(r"\S+ rollback: activating \S+ \((.*)\)$", line))]
        reason = tidy(reasons[-1]) if reasons else "unknown reason"
        if body == "rollback: switch-to-configuration test failed":
            return sha, "failed", reason, "rollback FAILED too: mediabox needs a look by hand"
        return sha, "failed", reason, f"rolled back; still running {short(running)}"
    return None


# --- state -------------------------------------------------------------------------------------

def load_states():
    global states
    try:
        with open(STATES) as f:
            states = json.load(f)
    except (OSError, ValueError):
        states = {}


def record(sha, state, text, recovery=""):
    with states_lock:
        states[sha] = {"state": state, "text": text, "recovery": recovery, "t": time.time()}
        for old in sorted(states, key=lambda s: states[s]["t"])[:-KEEP_STATES]:
            del states[old]
        tmp = STATES + ".tmp"
        with open(tmp, "w") as f:
            json.dump(states, f)
        os.replace(tmp, STATES)
    log(f"{sha} {state}")
    return states[sha]


def set_state(sha, state, text, recovery=""):
    """Record the state and tell the owner. Returns the Telegram message (None if not sent)."""
    return send(state_message(sha, record(sha, state, text, recovery)))


def get_state(sha):
    with states_lock:
        return states.get(sha)


# --- Telegram, git -----------------------------------------------------------------------------

def git(*args):
    return subprocess.run(["git", "-C", CLONE, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def tg(method, **params):
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"})
    # Never log the URL or exception text: both contain the token.
    try:
        with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 30) as r:
            return json.load(r).get("result")
    except Exception as e:
        log(f"telegram {method} failed: {type(e).__name__}")
        return None


def send(text, **kw):
    return tg("sendMessage", chat_id=OWNER, text=text[:4000], parse_mode="HTML",
              link_preview_options={"is_disabled": True}, **kw)


def running_rev():
    try:
        rev = subprocess.run(["/run/current-system/sw/bin/nixos-version", "--configuration-revision"],
                             capture_output=True, text=True).stdout.strip()
    except OSError:
        rev = ""
    return rev if re.fullmatch(SHA, rev) else None


def subject(sha):
    try:
        return git("log", "-1", "--format=%s", sha)
    except (subprocess.CalledProcessError, OSError):
        return ""


def fetch_head():
    if not os.path.isdir(os.path.join(CLONE, ".git")):
        subprocess.run(["git", "clone", "-q", "--no-checkout", REPO_URL, CLONE],
                       check=True, capture_output=True, text=True)
    git("fetch", "-q", "origin", "main")
    return git("rev-parse", "refs/remotes/origin/main")


def describe(sha, summary):
    run = running_rev()
    commits = None
    if run and run != sha and subprocess.run(["git", "-C", CLONE, "merge-base", "--is-ancestor", run, sha],
                                             stderr=subprocess.DEVNULL).returncode == 0:
        commits = git("log", "--format=%s", f"{run}..{sha}").splitlines()
    return request_message(sha, subject(sha), run, commits, summary)


# --- flow --------------------------------------------------------------------------------------

def deploying(sha):
    """Its unit is still at work. The state alone can be stale: a bot restart loses a failed build's end."""
    if (get_state(sha) or {}).get("state") != "building":
        return False
    return subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", f"mediabox-deploy@{sha}.service"],
                          capture_output=True, text=True).stdout.strip() == "activating"


def end_request(p, state, text):
    """A request that ended without a deploy. A re-deploy request of a live commit leaves that commit deployed."""
    set_state(p["sha"], state, text)
    if p["deployed"]:
        record(p["sha"], "deployed", p["deployed"]["text"])


def request(summary):
    global pending
    sha = fetch_head()
    if deploying(sha):
        return f"already building {sha}"
    with lock:
        if pending and pending["sha"] == sha and pending["expires"] > time.time():
            return f"already waiting for approval of {sha}"
        old, was = pending, get_state(sha)
        nonce = secrets.token_hex(8)
        kb = {"inline_keyboard": [[{"text": "Approve", "callback_data": f"a:{nonce}"},
                                   {"text": "Deny", "callback_data": f"d:{nonce}"}]]}
        msg = send(describe(sha, summary), reply_markup=kb)
        if not msg:
            return "could not send the Telegram message; nothing requested"
        pending = {"nonce": nonce, "sha": sha, "message_id": msg["message_id"],
                   "expires": time.time() + EXPIRE_S, "deployed": was if was and was["state"] == "deployed" else None}
    if old:
        tg("editMessageReplyMarkup", chat_id=OWNER, message_id=old["message_id"])
        end_request(old, "superseded", f"replaced by a request for {sha[:7]}")
    record(sha, "requested", subject(sha))
    return f"requested {sha}; waiting for approval in Telegram ({EXPIRE_S // 60} min)"


def report_result():
    """Report deploy.log's last line to the owner if it is a final result not reported yet.

    Called after each deploy, at startup and every poll round, so a result whose deploy
    thread died (the bot restarted during test activation) still arrives. Returns the line
    if it reported one."""
    with report_lock:
        try:
            with open(DEPLOY_LOG) as f:
                lines = f.read().splitlines()[-50:]
        except OSError:
            return None
        try:
            with open(REPORTED) as f:
                reported = f.read().strip()
        except OSError:
            reported = ""
        if not lines or lines[-1] == reported:
            return None
        res = outcome(lines, running_rev(), subject)
        if not res or not set_state(*res):
            return None
        with open(REPORTED, "w") as f:
            f.write(lines[-1] + "\n")
        log(f"reported {lines[-1]}")
        return lines[-1]


def deploy(sha):
    rc = subprocess.run(["systemctl", "start", f"mediabox-deploy@{sha}.service"]).returncode
    if report_result() or rc == 0 or (get_state(sha) or {}).get("state") in FINAL_STATES:
        return
    # No final line: the unit failed before activating anything (usually the build).
    try:
        with open(DEPLOY_LOG) as f:
            tail = (f.read().splitlines() or [""])[-1]
    except OSError:
        tail = ""
    what = "build failed" if re.match(rf"\S+ build {sha}$", tail) else f"deploy unit exited {rc}"
    set_state(sha, "failed", f"{what} (journalctl -u mediabox-deploy@{sha[:12]}…)",
              f"nothing changed; still running {short(running_rev())}")


def on_callback(cq):
    global pending
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    if cq.get("from", {}).get("id") != OWNER:
        log(f"ignored button from user {cq.get('from', {}).get('id')}")
        return
    kind, _, nonce = cq.get("data", "").partition(":")
    with lock:
        p = pending
        if not p or not secrets.compare_digest(nonce, p["nonce"]):
            return
        pending = None  # one-shot
    tg("editMessageReplyMarkup", chat_id=OWNER, message_id=p["message_id"])
    if p["expires"] < time.time():
        end_request(p, "expired", "not approved in time; nothing changed")
    elif kind == "a":
        set_state(p["sha"], "building", "building, test-activating, health check…")
        threading.Thread(target=deploy, args=(p["sha"],), daemon=True).start()
    else:
        end_request(p, "denied", "nothing changed")


def expire_pending():
    global pending
    with lock:
        p = pending
        if not p or p["expires"] > time.time():
            return
        pending = None
    tg("editMessageReplyMarkup", chat_id=OWNER, message_id=p["message_id"])
    end_request(p, "expired", "not approved in time; nothing changed")


def poll_telegram():
    offset = None
    while True:
        try:
            expire_pending()
            report_result()
            updates = tg("getUpdates", timeout=50, offset=offset, allowed_updates=["callback_query"])
            if updates is None:
                time.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                if "callback_query" in u:
                    on_callback(u["callback_query"])
        except Exception as e:
            # A dead poll thread would leave the socket serving while buttons go unseen.
            # Exit the whole process (type only: messages may hold the token); systemd restarts it.
            log(f"poll loop crashed: {type(e).__name__}; exiting for restart")
            # Confirm the updates read so far (offset is advanced before each is handled), so a
            # malformed update is not redelivered after the restart and cannot crash-loop the bot.
            if offset is not None:
                tg("getUpdates", timeout=0, offset=offset)
            os._exit(1)


def status(arg):
    if arg:
        r = get_state(arg)
        return f"{r['state']}\t{state_line(arg, r)}" if r else f"unknown\tno record of {arg[:12]}"
    with lock:
        p = pending
    with states_lock:
        sha = max(states, key=lambda s: states[s]["t"], default=None)
        r = states.get(sha)
    return ((f"pending: {p['sha'][:12]} ({int(p['expires'] - time.time())} s left)\n" if p else
             "pending: none\n") + f"last: {state_line(sha, r) if r else 'nothing recorded'}")


def handle(conn):
    with conn:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        cmd, _, arg = conn.makefile().readline(4096).strip().partition(" ")
        if uid not in ALLOWED_UIDS:
            reply = "not allowed"
        elif cmd == "request":
            try:
                reply = request(clean_summary(arg))
            except subprocess.CalledProcessError as e:
                reply = f"git failed: {e.stderr.strip() if e.stderr else e}"
        elif cmd == "status":
            reply = status(arg)
        else:
            reply = "unknown command (request [SUMMARY] | status [SHA])"
        log(f"uid {uid} {cmd!r} ({len(arg)} chars)")
        conn.sendall((reply + "\n").encode())


def serve():
    global TOKEN, OWNER, CLONE, REPORTED, STATES, ALLOWED_UIDS
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "token")) as f:
        TOKEN = f.read().strip()
    OWNER = int(os.environ["DEPLOY_BOT_OWNER"])
    CLONE = os.path.join(os.environ["STATE_DIRECTORY"], "nixos")
    REPORTED = os.path.join(os.environ["STATE_DIRECTORY"], "last-reported")
    STATES = os.path.join(os.environ["STATE_DIRECTORY"], "states.json")
    ALLOWED_UIDS = {pwd.getpwnam(u).pw_uid for u in os.environ["DEPLOY_BOT_USERS"].split()}
    load_states()
    threading.Thread(target=poll_telegram, daemon=True).start()
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(SOCK)
    os.chmod(SOCK, 0o666)  # gate is SO_PEERCRED, not file mode
    s.listen(4)
    log("serving")
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


# --- client (runs as the calling agent's user) -------------------------------------------------

def ask(cmd):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(120)
        s.connect(SOCK)
        s.sendall((cmd + "\n").encode())
        return s.makefile().read()


def notify(term, text):
    try:
        subprocess.run(["hc", "send", term, text], timeout=300,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass


def watch(sha, term, interval=20, limit=2 * 3600):
    """Send each state change of sha to hc terminal term until a final state (at most limit s)."""
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp",
                        f"mediabox-deploy-watch-{sha[:12]}-{re.sub(r'[^A-Za-z0-9]', '_', term)}")
    with open(path, "w") as lockf:
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # this terminal already watches this sha
        watch_loop(sha, term, interval, limit)


def watch_loop(sha, term, interval, limit):
    seen = "requested"
    end = time.monotonic() + limit
    while time.monotonic() < end:
        try:
            state, _, line = ask(f"status {sha}").strip().partition("\t")
        except OSError:
            state = ""  # bot restarting (a deploy can restart it); its states are on disk
        if state and state not in (seen, "unknown"):
            seen = state
            notify(term, f"[deploy] {line}")
        if state in FINAL_STATES:
            return
        time.sleep(interval)
    notify(term, f"[deploy] {sha[:7]}: stopped watching after {limit // 60} min, last state {seen}; "
                 "run mediabox-deploy-bot status")


def client_request(summary):
    reply = ask("request " + clean_summary(summary) if summary else "request")
    print(reply, end="")
    m = re.match(rf"(?:requested|already waiting for approval of|already building) ({SHA})", reply)
    # The opencode sandbox unsets HC_TERMINAL_ID; its `hc send` takes the second one.
    term = os.environ.get("HC_TERMINAL_ID") or os.environ.get("OPENCODE_REPORT_FROM")
    if not m:
        return
    if term and shutil.which("hc"):
        subprocess.Popen([sys.executable, os.path.realpath(__file__), "watch", m[1], term],
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"watching {m[1][:7]}: each state change arrives in this terminal ({term}) as [deploy] ...")
    else:
        print("no terminal id or hc: poll `mediabox-deploy-bot status` yourself")


def main():
    ap = argparse.ArgumentParser(prog="mediabox-deploy-bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    r = sub.add_parser("request", help="ask to deploy origin/main's head")
    r.add_argument("--summary", help=f"what changes, for the owner (one line, max {SUMMARY_MAX} chars)")
    st = sub.add_parser("status")
    st.add_argument("sha", nargs="?")
    w = sub.add_parser("watch")
    w.add_argument("sha")
    w.add_argument("terminal")
    a = ap.parse_args()
    if a.cmd == "serve":
        serve()
    elif a.cmd == "request":
        client_request(a.summary)
    elif a.cmd == "status":
        print(ask("status" + (f" {a.sha}" if a.sha else "")), end="")
    else:
        watch(a.sha, a.terminal)


if __name__ == "__main__":
    main()
