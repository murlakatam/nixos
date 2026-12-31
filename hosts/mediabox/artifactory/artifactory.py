"""artifactory: POST an HTML file, get back JSON with its URL (a random UUID) and a private edit key; GET that URL
renders it, PUT with `Authorization: Bearer <key>` replaces it. Only the key's hash is kept, in <uuid>.key; a page
without one (published before there were keys) is read-only.

POST /?feedback also returns a comment link, <url>/comment#<comment key>: our own page with a comment box around the
uploaded one in a sandboxed iframe. The comment key is in the fragment, so it reaches neither the logs nor the iframe,
and it is all that lets anyone comment. GET <url>/comments?after=<n> with the edit key returns the comments after
number n, one JSON object a line; PUT <url>/comments/<n>?status=<status> with the edit key answers one. The comment page
also shows the comments with those answers, offers the page's parts (elements with an id and data-comment="<label>")
to comment on, and opens the page's links after asking the user.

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
from urllib.parse import unquote

DATA = os.environ.get("STATE_DIRECTORY", "/var/lib/artifactory")
SOCKET = os.environ.get("ARTIFACTORY_SOCKET", "/run/artifactory/web.sock")
BASE_URL = os.environ.get("ARTIFACTORY_URL", "http://localhost")
MAX_BODY = 10 * 1024 * 1024
MAX_TOTAL = int(os.environ.get("ARTIFACTORY_MAX_TOTAL", 2 * 1024 ** 3))
DRAIN = 10 * MAX_BODY  # read and drop this much of a refused body, so the client sees the 413, not a reset
MAX_COMMENT = 4000  # characters; the comment box has the same maxlength
MAX_COMMENTS = 200  # per page
MAX_REPLY = 1000
MAX_SECTION = 100
MAX_STAR = 200
MAX_STARS = 200
STATUSES = ("working", "done", "question")
UUID_PATH = re.compile(r"/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
BOX_PATH = re.compile(UUID_PATH.pattern + "/comment")
FRAMED_PATH = re.compile(UUID_PATH.pattern + "/framed")
THREAD_PATH = re.compile(UUID_PATH.pattern + "/thread")
STARS_PATH = re.compile(UUID_PATH.pattern + "/stars")
SEND_PATH = re.compile(UUID_PATH.pattern + r"/comments(?:\?section=([^&]*))?")
REPLY_PATH = re.compile(UUID_PATH.pattern + r"/comments/([0-9]{1,9})\?status=(\w*)")
COMMENTS_PATH = re.compile(UUID_PATH.pattern + r"/comments(?:\?after=([0-9]{1,9}))?")
CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data:; media-src data:; font-src data:; form-action 'none'; base-uri 'none'")
# Added to the page inside the comment link only: a click on a web link asks our page, which asks the user. It runs in the
# page's own sandbox and holds nothing: a page can send that message itself, so our page checks all of it.
LINKS = b"""
<script>addEventListener("click", (e) => {
  const a = e.target.closest?.("a[href]");
  if (!a || e.defaultPrevented || !/^https?:$/.test(a.protocol) || a.href.split("#")[0] === location.href.split("#")[0]) return;
  e.preventDefault();
  parent.postMessage({link: a.href}, "*");
});</script>
"""
SCRIPT = r"""
const $ = (s) => document.querySelector(s), page = location.pathname.replace(/\/comment$/, ""), framed = page + "/framed";
const form = $("form"), frame = $("iframe"), state = $("output"), list = $("#list"), dialog = $("dialog"), go = $("dialog a");
const auth = () => ({Authorization: "Bearer " + location.hash.slice(1)});
const add = (tag, text) => list.appendChild(document.createElement(tag)).textContent = text;
let shown, timer, closed = 0;
frame.addEventListener("load", () => { try { frame.contentWindow.postMessage({type: "stars", picks: JSON.parse(starCache)}, "*"); } catch {} });

async function loadPage() {
  frame.src = framed;
  // Parsed only: nothing in this document runs or loads.
  const doc = new DOMParser().parseFromString(await (await fetch(page)).text(), "text/html");
  form.section.length = 1;
  for (const s of doc.querySelectorAll("[id][data-comment]")) form.section.add(new Option(s.dataset.comment, s.id));
  form.section.hidden = form.section.length < 2;
}

let starCache = "[]";
async function loadStars() {
  const r = await fetch(page + "/stars", {headers: auth()});
  if (!r.ok) return;
  const raw = await r.text();
  if (raw === starCache) return;
  starCache = raw;
  frame.contentWindow.postMessage({type: "stars", picks: JSON.parse(raw)}, "*");
}
async function toggleStar(pick) {
  const r = await fetch(page + "/stars", {method: "PUT", body: pick, headers: {"Content-Type": "text/plain", ...auth()}});
  if (!r.ok) return;
  starCache = await r.text();
  frame.contentWindow.postMessage({type: "stars", picks: JSON.parse(starCache)}, "*");
}
async function loadComments() {
  const r = await fetch(page + "/thread", {headers: auth()}), raw = await r.text();
  if (!r.ok) throw new Error(raw);
  if (raw === shown) return;
  shown = raw;
  const all = JSON.parse(raw), groups = new Map([...form.section.options].map((o) => [o.value && o.text, []]));
  for (const c of all) groups.set(c.section || "", [...groups.get(c.section || "") || [], c]);
  list.replaceChildren();
  $("summary").textContent = `Comments (${all.length})`;
  for (const [section, cs] of groups) {
    if (cs.length) add("h2", section || "Whole page");
    for (const c of cs) {
      add("p", c.text);
      const status = {working: "Working on it", done: "Done", question: "Question"}[c.status] || "Waiting";
      add("small", status + (c.reply ? ": " + c.reply : ""));
    }
  }
}

form.section.onchange = () => { frame.src = framed + "#" + encodeURIComponent(form.section.value); };
form.reload.onclick = () => loadPage();
form.onsubmit = async (e) => {
  e.preventDefault();
  form.send.disabled = true;
  state.textContent = "Sending…";
  try {
    const o = form.section.selectedOptions[0];
    const r = await fetch(page + "/comments" + (o.value && "?section=" + encodeURIComponent(o.text)), {method: "POST",
      body: form.text.value, headers: {"Content-Type": "text/plain", ...auth()}});
    if (!r.ok) throw new Error(await r.text());
    form.text.value = "";
    state.textContent = "Sent";
    $("details").open = true;
    loadComments().catch(() => {});
  } catch (err) {
    state.textContent = "Not sent: " + err.message;
  }
  form.send.disabled = false;
};

// The page asks for a link. Only after a real click or key press in it, one at a time (so the address can't change under
// the user's finger) and not within 5 s of the last one (so it can't get in the way of commenting). Cancel has the focus,
// and Open comes a second later (so a double click can't hit it). No user:password@, which can pass for the host.
onmessage = (e) => {
  if (e.source !== frame.contentWindow) return;
  if (e.data && e.data.type === "star" && typeof e.data.pick === "string") { toggleStar(e.data.pick).catch(() => {}); return; }
  if (dialog.open || !navigator.userActivation.isActive) return;
  if (document.activeElement !== frame || Date.now() - closed < 5000) return;
  let url;
  try { url = new URL(e.data.link); } catch { return; }
  if (!/^https?:$/.test(url.protocol) || url.username || url.password) return;
  $("#host").textContent = url.host;
  $("#address").textContent = go.href = url.href;
  go.style.visibility = "hidden";
  clearTimeout(timer);
  timer = setTimeout(() => { go.style.visibility = ""; }, 1000);
  dialog.showModal();
};
dialog.onclose = () => { closed = Date.now(); };
go.onclick = $("#cancel").onclick = () => dialog.close();

loadPage().then(() => Promise.all([loadComments(), loadStars()])).catch((err) => { state.textContent = "Can't load the comments: " + err.message; });
setInterval(() => { if (document.hidden) return; loadComments().catch(() => {}); loadStars().catch(() => {}); }, 15000);
"""
BOX = f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><title>Comment</title>
<meta name="viewport" content="width=device-width, interactive-widget=resizes-content">
<style>
  :root {{ color-scheme: light dark; font: 16px system-ui }}
  body {{ margin: 0; height: 100dvh; display: flex; flex-direction: column }}
  iframe {{ flex: 1; min-height: 0; border: 0; background: #fff }}
  details, form {{ padding: 8px; border-top: 1px solid gray }}
  summary {{ padding: 6px 0 }}
  #list {{ max-height: 35dvh; overflow: auto }}
  h2 {{ font-size: 1rem; margin: 8px 0 0 }}
  p, small {{ display: block; margin: 4px 0; white-space: pre-wrap; overflow-wrap: anywhere }}
  form {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px }}
  select, textarea {{ flex: 1 1 100%; min-width: 0; box-sizing: border-box }}
  select, textarea, button, dialog a {{ font: inherit; min-height: 44px }}
  dialog {{ box-sizing: border-box; width: min(100% - 16px, 32rem) }}
  #address {{ max-height: 40dvh; overflow: auto; font-family: monospace }}
  #host {{ font-weight: bold }}
  dialog a {{ display: inline-block; padding: 10px 24px; box-sizing: border-box }}
</style>
<iframe sandbox="allow-scripts" title="The page"></iframe>
<details><summary>Comments</summary><div id="list"></div></details>
<form>
  <select name="section" aria-label="Part of the page" hidden><option value="">Whole page</option></select>
  <textarea name="text" rows="2" maxlength="{MAX_COMMENT}" required aria-label="Comment" placeholder="Comment"></textarea>
  <button name="send">Send</button> <button name="reload" type="button">Reload page</button> <output></output>
</form>
<dialog aria-labelledby="ask">
  <p id="ask">Open this address in a new tab?</p>
  <p id="host"></p>
  <p id="address"></p>
  <button id="cancel">Cancel</button> <a target="_blank" rel="noopener noreferrer">Open</a>
</dialog>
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


def save(name, data, extra=0):
    """Write or replace a file whole, WRITE held; False when that, and extra bytes, would go over the total cap."""
    path = os.path.join(DATA, name)
    old = blocks(os.path.getsize(path)) if os.path.exists(path) else 0
    if used() - old + blocks(len(data)) + extra > MAX_TOTAL:
        return False
    tmp = os.path.join(DATA, "upload.tmp")  # not a UUID, so never served; the next upload overwrites a leftover
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def store(body, page, keys):
    """Write the page, a new one with its keys by kind; False when that would go over the total cap."""
    with WRITE:
        if not save(page, body, 4096 * len(keys)):
            return False
        for kind, key in keys.items():
            save(f"{page}.{kind}", digest(key).encode())
        return True


def comments(page):
    """The page's comments, one JSON line each."""
    try:
        with open(os.path.join(DATA, page + ".comments"), "rb") as f:
            return f.readlines()
    except FileNotFoundError:
        return []


def add_comment(page, section, text):
    """False when the page has its fill of comments, or the total cap is reached."""
    with WRITE:
        old = comments(page)
        new = {"n": len(old) + 1, "at": time.strftime("%FT%TZ", time.gmtime()), "section": section, "text": text}
        line = json.dumps(new, ensure_ascii=False).encode() + b"\n"
        return len(old) < MAX_COMMENTS and save(page + ".comments", b"".join(old) + line)


def replies(page):
    """The agent's answers: {"<comment number>": {"status": ..., "reply": ...}}."""
    try:
        with open(os.path.join(DATA, page + ".replies"), "rb") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def add_reply(page, n, status, text):
    with WRITE:
        return save(page + ".replies", json.dumps(replies(page) | {n: {"status": status, "reply": text}}).encode())


def stars(page):
    try:
        with open(os.path.join(DATA, page + ".stars"), "rb") as f:
            v = json.load(f)
            return v if isinstance(v, list) else []
    except FileNotFoundError:
        return []


def toggle_star(page, pick):
    with WRITE:
        got = [s for s in stars(page) if isinstance(s, str)]
        got.remove(pick) if pick in got else got.append(pick)
        got = got[:MAX_STARS]
        return got if save(page + ".stars", json.dumps(got, ensure_ascii=False).encode()) else None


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
        if m := THREAD_PATH.fullmatch(self.path):
            if not self.allowed(m.group(1), "comment-key"):
                return self.send(403, b"wrong comment link\n")
            answers = replies(m.group(1))
            thread = [c | answers.get(str(c["n"]), {}) for c in map(json.loads, comments(m.group(1)))]
            return self.send(200, json.dumps(thread).encode(), "application/json")
        if m := STARS_PATH.fullmatch(self.path):
            if not self.allowed(m.group(1), "comment-key"):
                return self.send(403, b"wrong comment link\n")
            return self.send(200, json.dumps(stars(m.group(1)), ensure_ascii=False).encode(), "application/json")
        m = BOX_PATH.fullmatch(self.path)
        if m and os.path.exists(os.path.join(DATA, m.group(1) + ".comment-key")):
            return self.send(200, BOX, "text/html; charset=utf-8", BOX_CSP)
        framed = FRAMED_PATH.fullmatch(self.path)
        m = framed or UUID_PATH.fullmatch(self.path)
        try:
            with open(os.path.join(DATA, m.group(1)), "rb") as f:
                body = f.read()
        except (AttributeError, FileNotFoundError):  # not a UUID, or no such page
            return self.send(404, b"not found\n")
        self.send(200, body + LINKS if framed else body, "text/html; charset=utf-8")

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
        m = SEND_PATH.fullmatch(self.path)
        if m and self.command == "POST":
            return self.comment(m.group(1), unquote(m.group(2) or "").strip()[:MAX_SECTION], body)
        m = STARS_PATH.fullmatch(self.path)
        if m and self.command == "PUT":
            return self.star(m.group(1), body)
        m = REPLY_PATH.fullmatch(self.path)
        if m and self.command == "PUT":
            return self.reply(*m.groups(), body)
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

    def text(self, body):
        """The body as text, or None when it is incomplete or not UTF-8."""
        try:
            return body.decode().strip() if len(body) == int(self.headers["Content-Length"]) else None
        except UnicodeDecodeError:
            return None

    def comment(self, page, section, body):
        if not self.allowed(page, "comment-key"):
            return self.send(403, b"wrong comment link\n")
        text = self.text(body)
        if not text:
            return self.send(400, b"empty, incomplete or not UTF-8\n")
        if len(text) > MAX_COMMENT:
            return self.send(413, b"comment too long\n")
        if not add_comment(page, section, text):
            return self.send(507, b"no room for more comments\n")
        self.send(201, b"ok\n")

    def reply(self, page, n, status, body):
        if not self.allowed(page, "key"):
            return self.send(403, b"wrong edit key\n")
        n = int(n)
        if not 1 <= n <= len(comments(page)):
            return self.send(404, b"no such comment\n")
        text = self.text(body)
        if text is None or status not in STATUSES:
            return self.send(400, f"status is one of {', '.join(STATUSES)}; the body is UTF-8 text\n".encode())
        if len(text) > MAX_REPLY:
            return self.send(413, b"reply too long\n")
        if not add_reply(page, str(n), status, text):
            return self.send(507, b"artifactory is full\n")
        self.send(200, b"ok\n")

    def star(self, page, body):
        if not self.allowed(page, "comment-key"):
            return self.send(403, b"wrong comment link\n")
        text = self.text(body)
        if not text:
            return self.send(400, b"empty, incomplete or not UTF-8\n")
        if len(text) > MAX_STAR:
            return self.send(413, b"too long\n")
        got = toggle_star(page, text)
        if got is None:
            return self.send(507, b"artifactory is full\n")
        self.send(200, json.dumps(got, ensure_ascii=False).encode(), "application/json")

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
