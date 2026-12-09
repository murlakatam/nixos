"""langrepack-web: a read-only phone page over the langrepack queue, behind `tailscale serve` (tailnet only).

Listens on a unix socket that only tailscaled (root) can reach; serve adds Tailscale-User-Login, and only the
node owner's login (resolved at start into ALLOWED, never in the repo) gets the page. Everything else gets 403.
"""
import html
import json
import os
import re
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler

JOBS = os.environ.get("LANGREPACK_JOBS", "/srv/media/Transmission/repack/jobs")
LOGS = os.environ.get("LANGREPACK_LOGS", "/srv/media/Transmission/repack/logs")
ALLOWED = os.environ.get("LANGREPACK_WEB_ALLOWED", "/run/langrepack-web/allowed")
SOCKET = os.environ.get("LANGREPACK_WEB_SOCKET", "/run/langrepack-web/web.sock")

# pill colour per state; active work first, then what needs a human, then waiting, then finished
GROUPS = [
    ("Working", ["merging", "verified", "swapped", "ready", "retag", "donor_download"]),
    ("Needs you", ["review", "confirm_lang"]),
    ("Waiting for a donor", ["need_rus"]),
    ("Finished / skipped", ["done", "exempt", "rus_only"]),
]
TONE = {"merging": "act", "verified": "act", "swapped": "act", "ready": "act", "retag": "act",
        "donor_download": "act", "review": "warn", "confirm_lang": "warn", "need_rus": "wait",
        "done": "ok", "exempt": "mute", "rus_only": "mute"}


def allowed_login():
    try:
        with open(ALLOWED, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def load_jobs():
    out = []
    for n in sorted(os.listdir(JOBS)):
        if n.endswith(".json"):
            try:
                with open(os.path.join(JOBS, n), encoding="utf-8") as f:
                    out.append(json.load(f))
            except (OSError, ValueError):
                pass  # mid-rename or half-written: next refresh
    # langrepack's ordered(): priority first, then id
    return sorted(out, key=lambda j: (-j.get("priority", 0), j["id"]))


def last_report(j):
    """Newest merge report for this job (langrepack's start_job names log dirs <stamp>-<stem>)."""
    if not j.get("merges"):
        return None
    stem = re.sub(r"[^\w.-]+", "_", os.path.splitext(os.path.basename(j["path"]))[0])[:80]
    try:
        dirs = sorted(d for d in os.listdir(LOGS) if d[16:] == stem)
    except OSError:
        return None
    for d in reversed(dirs):
        try:
            with open(os.path.join(LOGS, d, "report.json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return None


def ago(t, now):
    s = max(0, int(now - t))
    for unit, n in (("d", 86400), ("h", 3600), ("min", 60)):
        if s >= n:
            return f"{s // n} {unit} ago"
    return "just now"


def sync_text(r):
    if not r:
        return ""
    if r.get("error"):
        return "merge crashed"
    v = r.get("verify_2") or r.get("verify_1") or {}
    bits = [r.get("sync_quality") or r.get("verdict") or ""]
    if v.get("residual_ms") is not None:
        bits.append(f"residual {v['residual_ms']} ms, spread {v['spread_ms']} ms")
    if "verified" in r:
        bits.append("verified" if r["verified"] else "not verified")
    return ", ".join(b for b in bits if b)


def card(j, now):
    e = html.escape
    d = j.get("donor") or {}
    h = (j.get("history") or [{}])[-1]
    tone = TONE.get(j["state"], "mute")
    title = f"{j.get('title') or j['id']}" + (f" ({j['year']})" if j.get("year") else "")
    prio = f'<span class="prio">#{e(str(j["priority"]))}</span>' if j.get("priority") else ""
    rows = [f'<div class="top"><span class="pill {tone}">{e(j["state"].replace("_", " "))}</span>{prio}'
            f'<h2>{e(title)}</h2></div>']
    m = re.match(r"(\d+(?:\.\d+)?)%", str(d.get("progress") or ""))
    if j["state"] == "donor_download" and d:
        pct = float(m.group(1)) if m else 0.0
        rows.append(f'<div class="bar"><i style="width:{pct:.0f}%"></i></div>'
                    f'<p class="sub">donor {e(str(d.get("progress") or "waiting for metadata"))} · {e(d.get("name") or d.get("title") or "")}</p>')
    s = sync_text(last_report(j)) if j["state"] not in ("need_rus", "donor_download") else ""
    if s:
        rows.append(f'<p class="sub">sync: {e(s)}</p>')
    rows.append(f'<p class="note">{e(h.get("note") or "")}</p>'
                f'<p class="when">{e(ago(h.get("t") or j.get("updated") or now, now))}</p>')
    return '<article class="card">' + "".join(rows) + "</article>"


CSS = """
:root{--bg:#f6f5f2;--card:#fff;--fg:#1d1d1f;--mute:#6b6b70;--line:#e4e2dc;--act:#2563eb;--warn:#c2410c;--wait:#7c6f1f;--ok:#15803d}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1f1f23;--fg:#ececef;--mute:#9a9aa2;--line:#2e2e34;--act:#7aa2ff;--warn:#fb923c;--wait:#d6c25a;--ok:#4ade80}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,-apple-system,sans-serif}
main{max-width:640px;margin:0 auto;padding:12px 16px 40px}header{display:flex;justify-content:space-between;align-items:baseline}
h1{font-size:20px;margin:4px 0 8px}.stamp{color:var(--mute);font-size:13px}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);margin:20px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:0 0 10px}
.top{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px}h2{font-size:16px;margin:0;flex-basis:100%;overflow-wrap:anywhere}
.pill{font-size:12px;font-weight:600;padding:2px 8px;border-radius:999px;border:1px solid currentColor}
.act{color:var(--act)}.warn{color:var(--warn)}.wait{color:var(--wait)}.ok{color:var(--ok)}.mute{color:var(--mute)}
.prio{font-size:12px;color:var(--mute)}.bar{height:8px;background:var(--line);border-radius:4px;margin:10px 0 4px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--act)}.sub,.note,.when{margin:6px 0 0;overflow-wrap:anywhere}
.sub{font-size:14px;color:var(--mute)}.when{font-size:12px;color:var(--mute)}
details>summary{cursor:pointer;color:var(--mute);margin:20px 0 8px;font-size:13px;text-transform:uppercase;letter-spacing:.06em}
"""


def page(jobs, now):
    parts = []
    for name, states in GROUPS:
        cards = [card(j, now) for j in jobs if j["state"] in states]
        if not cards:
            continue
        body = "".join(cards)
        if name.startswith("Finished"):
            parts.append(f"<details><summary>{name} · {len(cards)}</summary>{body}</details>")
        else:
            parts.append(f"<h3>{name} · {len(cards)}</h3>{body}")
    known = {s for _, ss in GROUPS for s in ss}
    other = [card(j, now) for j in jobs if j["state"] not in known]
    if other:
        parts.append(f"<h3>Other · {len(other)}</h3>" + "".join(other))
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<meta http-equiv=refresh content=30><title>langrepack</title>"
            f"<style>{CSS}</style></head><body><main><header><h1>langrepack</h1>"
            f"<span class=stamp>{time.strftime('%H:%M', time.localtime(now))} · refreshes every 30 s</span></header>"
            f"{''.join(parts) or '<p>No jobs.</p>'}</main></body></html>")


class Handler(BaseHTTPRequestHandler):
    server_version = "langrepack-web"
    sys_version = ""

    def send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def identity_ok(self):
        want = allowed_login()
        return bool(want) and self.headers.get("Tailscale-User-Login", "") == want

    def do_GET(self):
        if not self.identity_ok():
            return self.send(403, "forbidden\n", "text/plain; charset=utf-8")
        try:
            body = page(load_jobs(), time.time())
        except Exception as e:  # show the error type, never a page half-rendered
            return self.send(500, f"error: {type(e).__name__}\n", "text/plain; charset=utf-8")
        self.send(200, body)

    do_HEAD = do_GET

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
    print(f"langrepack-web on {SOCKET}", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
