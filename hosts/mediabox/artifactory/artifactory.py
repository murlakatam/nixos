"""artifactory: POST an HTML file, get back its URL with a random UUID; GET that URL renders it.

Listens on a unix socket behind `tailscale serve` (tailnet only). The pages are untrusted: every response carries
a CSP: a page runs its inline scripts in an opaque origin of its own and can't load or send anything. CSP doesn't
cover navigation (location=, links, meta refresh), WebRTC, preconnect and DNS prefetch; the empty Connection-Allowlist
does, in browsers that have it (Chromium 159 does). Elsewhere those can still carry data out.
"""
import os
import re
import socketserver
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler

DATA = os.environ.get("STATE_DIRECTORY", "/var/lib/artifactory")
SOCKET = os.environ.get("ARTIFACTORY_SOCKET", "/run/artifactory/web.sock")
BASE_URL = os.environ.get("ARTIFACTORY_URL", "http://localhost")
MAX_BODY = 10 * 1024 * 1024
MAX_TOTAL = int(os.environ.get("ARTIFACTORY_MAX_TOTAL", 2 * 1024 ** 3))
DRAIN = 10 * MAX_BODY  # read and drop this much of a refused body, so the client sees the 413, not a reset
UUID_PATH = re.compile(r"/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data:; media-src data:; font-src data:; form-action 'none'; base-uri 'none'")
WRITE = threading.Lock()  # one writer at a time: the total check and the write belong together


def used():
    """Disk use, a whole 4 KiB block at least per file: tiny files can't slip under the cap."""
    return sum(-(-f.stat().st_size // 4096) * 4096 for f in os.scandir(DATA))


def store(body):
    """The new page's id, or None when it would go over the total cap."""
    with WRITE:
        if used() + len(body) > MAX_TOTAL:
            return None
        page = str(uuid.uuid4())
        tmp = os.path.join(DATA, "upload.tmp")  # not a UUID, so never served; the next upload overwrites a leftover
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, os.path.join(DATA, page))
        return page


class Handler(BaseHTTPRequestHandler):
    server_version = "artifactory"
    sys_version = ""
    timeout = 60  # a stalled client doesn't keep its thread

    def send(self, code, body, ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection-Allowlist", "()")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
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
        if self.path != "/":
            return self.send(404, b"POST to /\n")
        # Also keeps other websites out: a browser won't send this type cross-origin without a preflight, which fails.
        if self.headers.get_content_type() != "text/html":
            return self.send(415, b"send it with Content-Type: text/html\n")
        if not body or len(body) != n:
            return self.send(400, b"empty or incomplete body\n")
        page = store(body)
        if not page:
            return self.send(507, b"artifactory is full\n")
        self.send(201, f"{BASE_URL}/{page}\n".encode())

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
