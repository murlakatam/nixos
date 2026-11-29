"""arr-tools: allowlisted Radarr calls for agents, without giving them the API key.

`arr-tools serve` runs as its own (systemd DynamicUser) user, reads the key from
$CREDENTIALS_DIRECTORY and answers one JSON request per connection on a unix socket.
Only uids of ARR_TOOLS_USERS may call it (SO_PEERCRED). Every other subcommand is
the client: it sends {"op", "args"} and prints the JSON reply.

Keys never leave the daemon: they go in headers only, replies are projected to fixed
fields, and every reply and log line passes through redact().
"""

import argparse
import json
import os
import pwd
import re
import socket
import socketserver
import struct
import sys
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


def redact(text):
    for s in SECRETS:
        text = text.replace(s, "[redacted]")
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


OPS = {
    "radarr.movie": op_radarr_movie,
    "radarr.queue": op_radarr_queue,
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
            reply = {"ok": True, "result": OPS[op](self.server.radarr, args)}
            status = "ok"
        except OpError as e:
            reply, status = {"ok": False, "error": str(e)}, f"error: {e}"
        except Exception as e:  # never echo request data or tracebacks
            reply, status = {"ok": False, "error": f"internal error ({type(e).__name__})"}, f"internal {type(e).__name__}"
        log(f"uid={uid} op={op} args={json.dumps(args, sort_keys=True)} -> {status}")
        self.wfile.write(redact(json.dumps(reply)).encode() + b"\n")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve():
    creds = os.environ["CREDENTIALS_DIRECTORY"]
    with open(os.path.join(creds, "radarr-apikey")) as f:
        key = f.read().strip()
    SECRETS.append(key)
    allowed = {pwd.getpwnam(u).pw_uid for u in os.environ["ARR_TOOLS_USERS"].split()}
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o666)  # the SO_PEERCRED allowlist is the gate
    srv.allowed = allowed
    srv.radarr = Radarr(os.environ["RADARR_URL"], key)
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
    reply = json.loads(data)
    print(json.dumps(reply, indent=2, ensure_ascii=False))
    return 0 if reply.get("ok") else 1


def main():
    p = argparse.ArgumentParser(prog="arr-tools", description="Allowlisted Radarr calls (no API key needed).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the daemon (systemd only)")
    m = sub.add_parser("radarr.movie", help="Radarr movie by TMDB id")
    m.add_argument("--tmdb", type=int, required=True)
    sub.add_parser("radarr.queue", help="Radarr download queue")
    a = p.parse_args()
    if a.cmd == "serve":
        serve()
        return 0
    args = {"tmdb": a.tmdb} if a.cmd == "radarr.movie" else {}
    return call(a.cmd, args)


if __name__ == "__main__":
    sys.exit(main())
