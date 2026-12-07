"""mediabox-deploy-bot: Telegram approval for mediabox-deploy@<sha> (see ../deploy-bot.nix).

serve    long-poll Telegram (outbound only) + unix socket for agents (SO_PEERCRED uid gate)
request  (agents) ask for a deploy of origin/main's current head; takes no arguments
status   (agents) show the pending request and the last result

One request at a time. The approval message shows the commit, the log and diffstat since the
running generation, and one-shot Approve/Deny buttons that only the allow-listed Telegram user
can press and that expire. Approve starts mediabox-deploy@<sha>.service (polkit allows exactly
that unit name for this user); root re-checks that <sha> is still origin/main's head.
"""
import json
import os
import pwd
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

SOCK = "/run/mediabox-deploy-bot/sock"
REPO_URL = "https://github.com/murlakatam/nixos.git"
COMPARE = "https://github.com/murlakatam/nixos/compare/"
EXPIRE_S = 15 * 60
MAX_LINES = 15

lock = threading.Lock()
pending = None  # dict(nonce, sha, message_id, expires)
last = "no deploy requested since the bot started"


def log(msg):
    print(msg, flush=True)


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
    return tg("sendMessage", chat_id=OWNER, text=text[:4000], **kw)


def running_rev():
    try:
        rev = subprocess.run(["/run/current-system/sw/bin/nixos-version", "--configuration-revision"],
                             capture_output=True, text=True).stdout.strip()
    except OSError:
        rev = ""
    return rev if re.fullmatch(r"[0-9a-f]{40}", rev) else None


def head_lines(text, n=MAX_LINES):
    lines = text.splitlines()
    return "\n".join(lines[:n] + ([f"... {len(lines) - n} more"] if len(lines) > n else []))


def fetch_head():
    if not os.path.isdir(os.path.join(CLONE, ".git")):
        subprocess.run(["git", "clone", "-q", "--no-checkout", REPO_URL, CLONE],
                       check=True, capture_output=True, text=True)
    git("fetch", "-q", "origin", "main")
    return git("rev-parse", "refs/remotes/origin/main")


def describe(sha):
    subject = git("log", "-1", "--format=%s", sha)
    run = running_rev()
    lines = [f"mediabox deploy request: {sha[:12]}", subject, ""]
    if run and run == sha:
        lines.append("This commit is already the running one (re-deploy).")
    elif run and subprocess.run(["git", "-C", CLONE, "merge-base", "--is-ancestor", run, sha],
                                stderr=subprocess.DEVNULL).returncode == 0:
        rng = f"{run}..{sha}"
        lines += [f"Since running {run[:12]}:",
                  head_lines(git("log", "--oneline", "--no-decorate", rng)), "",
                  head_lines(git("diff", "--stat=60", rng)), "",
                  COMPARE + f"{run[:12]}...{sha[:12]}"]
    else:
        why = f"running {run[:12]} is not an ancestor" if run else "running revision unknown"
        lines += [f"({why}; showing this commit only)",
                  head_lines(git("show", "--stat=60", "--format=", sha))]
    lines += ["", f"Expires in {EXPIRE_S // 60} min."]
    return "\n".join(lines)


def request():
    global pending
    sha = fetch_head()
    with lock:
        if pending and pending["sha"] == sha and pending["expires"] > time.time():
            return f"already waiting for approval of {sha[:12]}"
        if pending:
            tg("editMessageReplyMarkup", chat_id=OWNER, message_id=pending["message_id"])
            send(f"Request for {pending['sha'][:12]} superseded by {sha[:12]}.")
        nonce = secrets.token_hex(8)
        kb = {"inline_keyboard": [[{"text": "Approve", "callback_data": f"a:{nonce}"},
                                   {"text": "Deny", "callback_data": f"d:{nonce}"}]]}
        msg = send(describe(sha), reply_markup=kb)
        if not msg:
            pending = None
            return "could not send the Telegram message; nothing requested"
        pending = {"nonce": nonce, "sha": sha, "message_id": msg["message_id"],
                   "expires": time.time() + EXPIRE_S}
    log(f"requested {sha}")
    return f"requested {sha[:12]}; waiting for approval in Telegram ({EXPIRE_S // 60} min)"


DEPLOY_LOG = "/var/log/mediabox-deploy/deploy.log"
FINAL = re.compile(r"^\S+ (ok |refused |rollback: )")
report_lock = threading.Lock()


def report_result():
    """Send deploy.log's last line to the owner if it is a final result not reported yet.

    Called after each deploy, at startup and every poll round, so a result whose deploy
    thread died (the bot restarted during test activation) still arrives. Returns the line
    if it sent one."""
    global last
    with report_lock:
        try:
            with open(DEPLOY_LOG) as f:
                line = (f.read().splitlines() or [""])[-1]
        except OSError:
            return None
        try:
            with open(REPORTED) as f:
                reported = f.read().strip()
        except OSError:
            reported = ""
        if not FINAL.match(line) or line == reported:
            return None
        if not send("mediabox deploy result:\n" + line):
            return None
        with open(REPORTED, "w") as f:
            f.write(line + "\n")
        last = line
        log(f"reported {line}")
        return line


def deploy(sha):
    global last
    rc = subprocess.run(["systemctl", "start", f"mediabox-deploy@{sha}.service"]).returncode
    if not report_result() and rc != 0:
        last = f"{sha[:12]}: FAILED (exit {rc}), no result in the deploy log"
        log(last)
        send(last)


def on_callback(cq):
    global pending, last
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
        send(f"Request for {p['sha'][:12]} expired; ask again.")
        last = f"{p['sha'][:12]}: expired"
    elif kind == "a":
        log(f"approved {p['sha']}")
        send(f"Approved {p['sha'][:12]}: building, test-activating, health check...")
        threading.Thread(target=deploy, args=(p["sha"],), daemon=True).start()
    else:
        log(f"denied {p['sha']}")
        send(f"Denied {p['sha'][:12]}.")
        last = f"{p['sha'][:12]}: denied"


def expire_pending():
    global pending, last
    with lock:
        p = pending
        if not p or p["expires"] > time.time():
            return
        pending = None
    tg("editMessageReplyMarkup", chat_id=OWNER, message_id=p["message_id"])
    send(f"Request for {p['sha'][:12]} expired.")
    last = f"{p['sha'][:12]}: expired"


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


def handle(conn):
    with conn:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        cmd = conn.makefile().readline().strip()
        if uid not in ALLOWED_UIDS:
            reply = "not allowed"
        elif cmd == "request":
            try:
                reply = request()
            except subprocess.CalledProcessError as e:
                reply = f"git failed: {e.stderr.strip() if e.stderr else e}"
        elif cmd == "status":
            with lock:
                p = pending
            reply = (f"pending: {p['sha'][:12]} ({int(p['expires'] - time.time())} s left)\n" if p else
                     "pending: none\n") + f"last: {last}"
        else:
            reply = "unknown command (request | status)"
        log(f"uid {uid} {cmd!r}")
        conn.sendall((reply + "\n").encode())


def serve():
    global TOKEN, OWNER, CLONE, REPORTED, ALLOWED_UIDS
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "token")) as f:
        TOKEN = f.read().strip()
    OWNER = int(os.environ["DEPLOY_BOT_OWNER"])
    CLONE = os.path.join(os.environ["STATE_DIRECTORY"], "nixos")
    REPORTED = os.path.join(os.environ["STATE_DIRECTORY"], "last-reported")
    ALLOWED_UIDS = {pwd.getpwnam(u).pw_uid for u in os.environ["DEPLOY_BOT_USERS"].split()}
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


def client(cmd):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(120)
    s.connect(SOCK)
    s.sendall((cmd + "\n").encode())
    print(s.makefile().read(), end="")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) == 2 else ""
    if cmd == "serve":
        serve()
    elif cmd in ("request", "status"):
        client(cmd)
    else:
        sys.exit("usage: mediabox-deploy-bot request | status")
