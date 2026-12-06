"""arr-tools: allowlisted Radarr/Transmission calls for agents, without giving them the keys.

`arr-tools serve` runs as its own (systemd DynamicUser) user, reads the keys from
$CREDENTIALS_DIRECTORY and answers one JSON request per connection on a unix socket.
Only uids of ARR_TOOLS_USERS may call it (SO_PEERCRED). Every other subcommand is
the client: it sends {"op", "args"} and prints the JSON reply.

Keys never leave the daemon: they go in headers only, replies are projected to fixed
fields, and every reply and log line passes through redact().
"""

import argparse
import base64
import json
import os
import pwd
import re
import socket
import socketserver
import struct
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

SOCK = os.environ.get("ARR_TOOLS_SOCK", "/run/arr-tools/sock")
MAX_REQUEST = 64 * 1024
TIMEOUT = 30

SECRETS = []  # literal secret values, filled by serve()
SECRET_PARAM = re.compile(
    r"(?i)((?:api_?key|token|x-plex-token|password|passkey)[\"']?\s*[=:]\s*[\"']?)[^&\"'\s,}]+"
)
# Tracker URLs (e.g. in a Transmission errorString) can carry a RuTracker/Baravik passkey,
# in the query (pk=, uk=, passkey=) or as a long path segment (/<key>/announce).
URL = re.compile(r"(?i)\b(?:https?|udp|wss?)://[^\s\"'<>()]+")
PASSKEY_URL = re.compile(r"(?i)announce|/ann\b|scrape|passkey|[?&](?:pk|uk|key|auth)=|/[a-z0-9]{16,}(?:/|$)")


def redact(text):
    for s in SECRETS:
        text = text.replace(s, "[redacted]")
    text = URL.sub(lambda m: "[redacted-url]" if PASSKEY_URL.search(m.group(0)) else m.group(0), text)
    return SECRET_PARAM.sub(r"\1[redacted]", text)


def log(line):
    print(redact(line), file=sys.stderr, flush=True)


class OpError(Exception):
    pass


# ---- upstream -------------------------------------------------------------


class Radarr:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key

    def get(self, path, **params):
        url = f"{self.url}/api/v3/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"X-Api-Key": self.key, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise OpError(f"radarr HTTP {e.code}: {upstream_message(e)}") from None
        except urllib.error.URLError as e:
            raise OpError(f"radarr unreachable: {type(e.reason).__name__}") from None


class Transmission:
    """RPC with the 409 session-id handshake (one retry). A 401 is never retried: it latches
    auth_failed, so a bad password can't walk into the anti-brute-force lockout."""

    def __init__(self, url, user, password):
        self.url = url
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        SECRETS.append(self.auth.split()[1])
        self.session = ""
        self.auth_failed = False
        self.lock = threading.Lock()  # one call at a time: at most one 401 ever reaches Transmission

    def rpc(self, method, arguments):
        with self.lock:
            if self.auth_failed:
                raise OpError("transmission auth failed earlier (HTTP 401); not retrying (RPC lockout risk); fix the creds, then restart arr-tools")
            body = json.dumps({"method": method, "arguments": arguments}).encode()
            for attempt in (1, 2):
                req = urllib.request.Request(self.url, data=body, headers={
                    "Authorization": self.auth, "X-Transmission-Session-Id": self.session,
                    "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                        reply = json.load(r)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 409 and attempt == 1:
                        self.session = e.headers.get("X-Transmission-Session-Id", "")
                        continue
                    if e.code == 401:
                        self.auth_failed = True
                        raise OpError("transmission HTTP 401: auth failed; not retrying (RPC lockout risk)") from None
                    raise OpError(f"transmission HTTP {e.code}") from None
                except urllib.error.URLError as e:
                    raise OpError(f"transmission unreachable: {type(e.reason).__name__}") from None
        if reply.get("result") != "success":
            raise OpError(f"transmission: {str(reply.get('result'))[:200]}")
        return reply.get("arguments") or {}


def upstream_message(e):
    try:
        body = json.loads(e.read(4096))
    except Exception:
        return e.reason or "no message"
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"][:300]
    if isinstance(body, list) and body and isinstance(body[0], dict):
        return str(body[0].get("errorMessage", "no message"))[:300]
    return "no message"


def pick(d, *keys):
    return {k: d.get(k) for k in keys if k in d}


def names(items):
    return [i.get("name") for i in items or [] if isinstance(i, dict)]


# ---- ops ------------------------------------------------------------------


def op_radarr_movie(radarr, args):
    tmdb = args.get("tmdb")
    if not isinstance(tmdb, int) or tmdb <= 0:
        raise OpError("tmdb must be a positive integer")
    profiles = {p["id"]: p["name"] for p in radarr.get("qualityprofile")}
    out = []
    for m in radarr.get("movie", tmdbId=tmdb):
        movie = pick(m, "id", "title", "year", "tmdbId", "imdbId", "monitored", "hasFile",
                     "isAvailable", "status", "path", "sizeOnDisk", "qualityProfileId")
        movie["qualityProfile"] = profiles.get(m.get("qualityProfileId"))
        f = m.get("movieFile")
        if f:
            movie["movieFile"] = {
                **pick(f, "id", "relativePath", "size", "releaseGroup", "edition"),
                "quality": (f.get("quality") or {}).get("quality", {}).get("name"),
                "languages": names(f.get("languages")),
            }
        out.append(movie)
    return out


def op_radarr_queue(radarr, args):
    q = radarr.get("queue", pageSize=500, includeUnknownMovieItems="true")
    out = []
    for r in q.get("records", []):
        item = pick(r, "id", "movieId", "title", "status", "trackedDownloadStatus",
                    "trackedDownloadState", "size", "sizeleft", "timeleft", "estimatedCompletionTime",
                    "downloadClient", "downloadId", "protocol", "indexer", "outputPath", "errorMessage")
        item["languages"] = names(r.get("languages"))
        item["quality"] = (r.get("quality") or {}).get("quality", {}).get("name")
        item["statusMessages"] = [
            {"title": s.get("title"), "messages": s.get("messages", [])}
            for s in r.get("statusMessages", [])
        ]
        out.append(item)
    return {"totalRecords": q.get("totalRecords"), "records": out}


TR_STATUS = {0: "stopped", 1: "check-wait", 2: "checking", 3: "download-wait",
             4: "downloading", 5: "seed-wait", 6: "seeding"}
# Fixed field list: never trackers, trackerStats, magnetLink, torrentFile (passkeys).
TR_FIELDS = ["id", "name", "status", "percentDone", "sizeWhenDone", "leftUntilDone", "rateDownload",
             "rateUpload", "eta", "peersConnected", "uploadRatio", "downloadDir", "error", "errorString",
             "addedDate", "doneDate"]


def op_transmission_list(tr, args):
    name = args.get("name")
    if name is not None and not isinstance(name, str):
        raise OpError("name must be a string")
    out = []
    for t in tr.rpc("torrent-get", {"fields": TR_FIELDS}).get("torrents", []):
        if name and name.lower() not in str(t.get("name", "")).lower():
            continue
        item = pick(t, *TR_FIELDS)
        item["status"] = TR_STATUS.get(t.get("status"), str(t.get("status")))
        out.append(item)
    return out


# op -> (upstream attribute on the server, handler)
OPS = {
    "radarr.movie": ("radarr", op_radarr_movie),
    "radarr.queue": ("radarr", op_radarr_queue),
    "transmission.list": ("transmission", op_transmission_list),
}


# ---- daemon ---------------------------------------------------------------


def peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        uid = peer_uid(self.connection)
        op, args, reply = "?", {}, None
        try:
            if uid not in self.server.allowed:
                raise OpError("caller not allowed")
            line = self.rfile.readline(MAX_REQUEST + 1)
            if len(line) > MAX_REQUEST:
                raise OpError("request too large")
            req = json.loads(line)
            op, args = req.get("op", "?"), req.get("args") or {}
            if op not in OPS or not isinstance(args, dict):
                raise OpError(f"unknown op (known: {', '.join(sorted(OPS))})")
            upstream, fn = OPS[op]
            reply = {"ok": True, "result": fn(getattr(self.server, upstream), args)}
            status = "ok"
        except OpError as e:
            reply, status = {"ok": False, "error": str(e)}, f"error: {e}"
        except Exception as e:  # never echo request data or tracebacks
            reply, status = {"ok": False, "error": f"internal error ({type(e).__name__})"}, f"internal {type(e).__name__}"
        log(f"uid={uid} op={op} args={json.dumps(args, sort_keys=True)} -> {status}")
        self.wfile.write(redact(json.dumps(reply)).encode() + b"\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def credential(name):
    with open(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], name)) as f:
        value = f.read().strip()
    SECRETS.append(value)
    return value


def serve():
    key = credential("radarr-apikey")
    allowed = {pwd.getpwnam(u).pw_uid for u in os.environ["ARR_TOOLS_USERS"].split()}
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o666)  # the SO_PEERCRED allowlist is the gate
    srv.allowed = allowed
    srv.radarr = Radarr(os.environ["RADARR_URL"], key)
    srv.transmission = Transmission(os.environ["TRANSMISSION_URL"], credential("transmission-username"),
                                    credential("transmission-password"))
    log(f"listening on {SOCK}, allowed uids {sorted(allowed)}")
    srv.serve_forever()


# ---- client ---------------------------------------------------------------


def call(op, args):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(TIMEOUT + 10)
            s.connect(SOCK)
            s.sendall(json.dumps({"op": op, "args": args}).encode() + b"\n")
            data = s.makefile("rb").readline()
    except OSError as e:
        print(json.dumps({"ok": False, "error": f"cannot reach {SOCK}: {e.strerror or type(e).__name__}"}))
        return 2
    if not data:
        print(json.dumps({"ok": False, "error": "daemon closed the connection without a reply (see journalctl -u arr-tools)"}))
        return 2
    reply = json.loads(data)
    print(json.dumps(reply, indent=2, ensure_ascii=False))
    return 0 if reply.get("ok") else 1


def main():
    p = argparse.ArgumentParser(prog="arr-tools", description="Allowlisted Radarr/Transmission calls (no keys needed).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the daemon (systemd only)")
    m = sub.add_parser("radarr.movie", help="Radarr movie by TMDB id")
    m.add_argument("--tmdb", type=int, required=True)
    sub.add_parser("radarr.queue", help="Radarr download queue")
    t = sub.add_parser("transmission.list", help="Transmission torrents (no tracker data)")
    t.add_argument("--name", help="case-insensitive substring of the torrent name")
    a = p.parse_args()
    if a.cmd == "serve":
        serve()
        return 0
    args = {}
    if a.cmd == "radarr.movie":
        args = {"tmdb": a.tmdb}
    elif a.cmd == "transmission.list" and a.name:
        args = {"name": a.name}
    return call(a.cmd, args)


if __name__ == "__main__":
    sys.exit(main())
