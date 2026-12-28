"""artifactory: POST an HTML file, get back JSON with its URL (a random UUID) and a private edit key; GET that URL
renders it, PUT with `Authorization: Bearer <key>` replaces it. Only the key's hash is kept, in <uuid>.key; a page
without one (published before there were keys) is read-only.

POST /?feedback also returns a comment link, <url>/comment#<comment key>: our own page with a comment box around the
uploaded one in a sandboxed iframe. The comment key is in the fragment, so it reaches neither the logs nor the iframe,
and it is all that lets anyone comment. GET <url>/comments?after=<n> with the edit key returns the comments after
number n, one JSON object a line.

Listens on a unix socket behind `tailscale serve` (tailnet only). The pages are untrusted: every response carries
a CSP: a page runs its inline scripts in an opaque origin of its own and can't load or send anything. CSP doesn't
cover navigation (location=, links, meta refresh), WebRTC, preconnect and DNS prefetch; the empty Connection-Allowlist
does, in browsers that have it (Chromium 159 does). Elsewhere those can still carry data out.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socketserver
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler

DATA = os.environ.get("STATE_DIRECTORY", "/var/lib/artifactory")
SOCKET = os.environ.get("ARTIFACTORY_SOCKET", "/run/artifactory/web.sock")
BASE_URL = os.environ.get("ARTIFACTORY_URL", "http://localhost")
MAX_BODY = 10 * 1024 * 1024
MAX_TOTAL = int(os.environ.get("ARTIFACTORY_MAX_TOTAL", 2 * 1024 ** 3))
DRAIN = 10 * MAX_BODY  # read and drop this much of a refused body, so the client sees the 413, not a reset
MAX_COMMENT = 4000  # characters; the comment box has the same maxlength
MAX_COMMENTS = 200  # per page
UUID_PATH = re.compile(r"/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
BOX_PATH = re.compile(UUID_PATH.pattern + "/comment")
COMMENTS_PATH = re.compile(UUID_PATH.pattern + r"/comments(?:\?after=([0-9]{1,9}))?")
CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data:; media-src data:; font-src data:; form-action 'none'; base-uri 'none'")
SCRIPT = """
const page = location.pathname.replace(/\\/comment$/, ""), form = document.forms[0], state = document.querySelector("output");
document.querySelector("iframe").src = page;
form.onsubmit = async (e) => {
  e.preventDefault();
  form.send.disabled = true;
  state.textContent = "Sending…";
  try {
    const r = await fetch(page + "/comments", {method: "POST", body: form.text.value,
      headers: {"Content-Type": "text/plain", Authorization: "Bearer " + location.hash.slice(1)}});
    if (!r.ok) throw new Error(await r.text());
    form.text.value = "";
    state.textContent = "Sent";
  } catch (err) {
    state.textContent = "Not sent: " + err.message;
  }
  form.send.disabled = false;
};
"""
BOX = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Comment</title>
<style>
  :root {{ color-scheme: light dark; font: 16px system-ui }}
  body {{ margin: 0; height: 100dvh; display: flex; flex-direction: column }}
  iframe {{ flex: 1; border: 0; background: #fff }}
  form {{ display: flex; flex-wrap: wrap; gap: 8px; padding: 8px; border-top: 1px solid gray }}
  textarea {{ flex: 1 1 100%; box-sizing: border-box; font: inherit }}
</style>
<iframe sandbox="allow-scripts" title="The page"></iframe>
<form>
  <textarea name="text" rows="3" maxlength="{MAX_COMMENT}" required aria-label="Comment" placeholder="Comment for the agent"></textarea>
  <button name="send">Send</button> <output></output>
</form>
<script>{SCRIPT}</script>
""".encode()
SCRIPT_HASH = base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
BOX_CSP = (f"default-src 'none'; script-src 'sha256-{SCRIPT_HASH}'; style-src 'unsafe-inline'; frame-src 'self'; "
           "connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
WRITE = threading.Lock()  # one writer at a time: the total check and the write belong together


def blocks(size):
    """Disk use, a whole 4 KiB block at least per file: tiny files can't slip under the cap."""
    return -(-size // 4096) * 4096


def used():
    return sum(blocks(f.stat().st_size) for f in os.scandir(DATA))


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def allowed(page, kind, key):
    """Is this the page's edit key (kind "key") or comment key (kind "comment-key")?"""
    try:
        with open(os.path.join(DATA, f"{page}.{kind}")) as f:
            return hmac.compare_digest(f.read(), digest(key))
    except FileNotFoundError:  # no such page, or one without a key
        return False


def store(body, page, keys):
    """Write the page, a new one with its keys by kind; False when that would go over the total cap."""
    path = os.path.join(DATA, page)
    with WRITE:
        freed = 0 if keys else blocks(os.path.getsize(path))
        if used() - freed + blocks(len(body)) + 4096 * len(keys) > MAX_TOTAL:
            return False
        for kind, key in keys.items():
            with open(f"{path}.{kind}", "w") as f:
                f.write(digest(key))
        tmp = os.path.join(DATA, "upload.tmp")  # not a UUID, so never served; the next upload overwrites a leftover
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
        return True


def comments(page):
    """The page's comments, one JSON line each."""
    try:
        with open(os.path.join(DATA, page + ".comments"), "rb") as f:
            return f.readlines()
    except FileNotFoundError:
        return []


def add_comment(page, text):
    """False when the page has its fill of comments, or the total cap is reached."""
    with WRITE:
        n = len(comments(page)) + 1
        line = json.dumps({"n": n, "at": time.strftime("%FT%TZ", time.gmtime()), "text": text}, ensure_ascii=False).encode() + b"\n"
        if n > MAX_COMMENTS or used() + blocks(len(line)) > MAX_TOTAL:
            return False
        with open(os.path.join(DATA, page + ".comments"), "ab") as f:
            f.write(line)
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "artifactory"
    sys_version = ""
    timeout = 60  # a stalled client doesn't keep its thread

    def allowed(self, page, kind):
        return allowed(page, kind, self.headers.get("Authorization", "").removeprefix("Bearer "))

    def send(self, code, body, ctype="text/plain; charset=utf-8", csp=CSP):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", csp)
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp == CSP:  # our own comment page does load the iframe and send the comment
            self.send_header("Connection-Allowlist", "()")
        self.send_header("Cache-Control", "no-cache")  # a reload shows the replaced page
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if m := COMMENTS_PATH.fullmatch(self.path):
            if not self.allowed(m.group(1), "key"):
                return self.send(403, b"wrong edit key\n")
            return self.send(200, b"".join(comments(m.group(1))[int(m.group(2) or 0):]))
        m = BOX_PATH.fullmatch(self.path)
        if m and os.path.exists(os.path.join(DATA, m.group(1) + ".comment-key")):
            return self.send(200, BOX, "text/html; charset=utf-8", BOX_CSP)
        m = UUID_PATH.fullmatch(self.path)
        try:
            with open(os.path.join(DATA, m.group(1)), "rb") as f:
                body = f.read()
        except (AttributeError, FileNotFoundError):  # not a UUID, or no such page
            return self.send(404, b"not found\n")
        self.send(200, body, "text/html; charset=utf-8")

    do_HEAD = do_GET

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,15}", length):
            return self.send(411, b"Content-Length required\n")
        n = int(length)
        if n > MAX_BODY:
            left = min(n, DRAIN)
            while left > 0 and (b := self.rfile.read(min(65536, left))):
                left -= len(b)
            return self.send(413, b"too large: 10 MB at most\n")
        body = self.rfile.read(n)
        m = COMMENTS_PATH.fullmatch(self.path)
        if m and self.command == "POST":
            return self.comment(m.group(1), body)
        page, keys = None, {}
        if self.command == "PUT":
            m = UUID_PATH.fullmatch(self.path)
            if not m or not self.allowed(m.group(1), "key"):
                return self.send(403, b"wrong edit key, or no such editable page\n")
            page = m.group(1)
        elif self.path not in ("/", "/?feedback"):
            return self.send(404, b"POST to /\n")
        # Also keeps other websites out: a browser won't send this type cross-origin without a preflight, which fails.
        if self.headers.get_content_type() != "text/html":
            return self.send(415, b"send it with Content-Type: text/html\n")
        if not body or len(body) != n:
            return self.send(400, b"empty or incomplete body\n")
        if not page:
            page = str(uuid.uuid4())
            keys["key"] = secrets.token_urlsafe(32)
            if self.path == "/?feedback":
                keys["comment-key"] = secrets.token_urlsafe(32)
        if not store(body, page, keys):
            return self.send(507, b"artifactory is full\n")
        reply = {"url": f"{BASE_URL}/{page}"}
        if keys:
            reply["edit_key"] = keys["key"]
        if "comment-key" in keys:
            reply["comment_url"] = f"{BASE_URL}/{page}/comment#{keys['comment-key']}"
        self.send(201 if keys else 200, json.dumps(reply).encode() + b"\n", "application/json")

    do_PUT = do_POST

    def comment(self, page, body):
        if not self.allowed(page, "comment-key"):
            return self.send(403, b"wrong comment link\n")
        try:
            text = body.decode().strip()
        except UnicodeDecodeError:
            text = ""
        if not text or len(body) != int(self.headers["Content-Length"]):
            return self.send(400, b"empty, incomplete or not UTF-8\n")
        if len(text) > MAX_COMMENT:
            return self.send(413, b"comment too long\n")
        if not add_comment(page, text):
            return self.send(507, b"no room for more comments\n")
        self.send(201, b"ok\n")

    def log_message(self, fmt, *args):  # unix socket: no client address; journald adds the time
        sys.stderr.write((fmt % args) + "\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if os.path.exists(SOCKET):
        os.remove(SOCKET)
    old = os.umask(0o177)  # socket 0600: only this user and root (tailscaled) can connect
    srv = Server(SOCKET, Handler)
    os.umask(old)
    srv.serve_forever()


if __name__ == "__main__":
    main()
