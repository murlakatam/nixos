"""arr-tools: allowlisted Radarr/Sonarr/Transmission/Plex/Prowlarr calls for agents, without giving them the keys.

`arr-tools serve` runs as its own (systemd DynamicUser) user, reads the keys from
$CREDENTIALS_DIRECTORY and answers one JSON request per connection on a unix socket.
Only uids of ARR_TOOLS_USERS may call it (SO_PEERCRED). Every other subcommand is
the client: it sends {"op", "args"} and prints the JSON reply.

Keys never leave the daemon: they go in headers only, replies are projected to fixed
fields, and every reply and log line passes through redact().
"""

import argparse
import base64
import datetime
import grp
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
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


class Arr:
    """Radarr or Sonarr (same v3 API shape)."""

    def __init__(self, name, url, key):
        self.name = name
        self.url = url.rstrip("/")
        self.key = key

    def get(self, path, **params):
        return self.request(path, None, params)

    def post(self, path, body):
        return self.request(path, body, {})

    def delete(self, path, **params):
        return self.request(path, None, params, method="DELETE")

    def request(self, path, body, params, method=None):
        url = f"{self.url}/api/v3/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"X-Api-Key": self.key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
            return json.loads(raw) if raw.strip() else None  # DELETE answers with an empty body
        except urllib.error.HTTPError as e:
            raise OpError(f"{self.name} HTTP {e.code}: {upstream_message(e)}") from None
        except urllib.error.URLError as e:
            raise OpError(f"{self.name} unreachable: {type(e.reason).__name__}") from None


class Plex:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token

    def get(self, endpoint, http_method="GET", **params):  # not "path": plex.scan passes path= as a query param
        url = f"{self.url}/{endpoint}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"X-Plex-Token": self.token, "Accept": "application/json"},
                                     method=http_method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            raise OpError(f"plex HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise OpError(f"plex unreachable: {type(e.reason).__name__}") from None
        return json.loads(data) if data.strip() else None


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
    if ("tmdb" in args) == ("id" in args):
        raise OpError("give exactly one of tmdb, id")
    if "id" in args:  # Radarr's own id, e.g. movieId from radarr.queue
        movies = [radarr.get(f"movie/{positive_int(args, 'id')}")]
    else:
        movies = radarr.get("movie", tmdbId=positive_int(args, "tmdb"))
    profiles = {p["id"]: p["name"] for p in radarr.get("qualityprofile")}
    out = []
    for m in movies:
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


def op_radarr_lookup(radarr, args):
    """Search TMDB through Radarr (to find the tmdb id for add-movie)."""
    term = args.get("term")
    if not isinstance(term, str) or not term.strip():
        raise OpError("term must be a non-empty string")
    return [{**pick(m, "title", "originalTitle", "year", "tmdbId", "imdbId", "runtime", "status"),
             "inRadarr": bool(m.get("id"))}
            for m in radarr.get("movie/lookup", term=term)[:25]]


def op_radarr_add_movie(radarr, args):
    """Add by TMDB id with an existing quality profile and root folder; monitored, no search
    (radarr.search grabs; files can also come from manual import)."""
    tmdb = positive_int(args, "tmdb")
    profiles = {str(p.get("name")): p.get("id") for p in radarr.get("qualityprofile")}
    roots = [str(r.get("path", "")).rstrip("/") for r in radarr.get("rootfolder")]
    profile, root = args.get("profile"), args.get("root")
    if profile not in profiles:
        raise OpError(f"unknown profile {profile!r}; known: {sorted(profiles)}")
    if not isinstance(root, str) or root.rstrip("/") not in roots:
        raise OpError(f"unknown root folder {root!r}; known: {roots}")
    if radarr.get("movie", tmdbId=tmdb):
        raise OpError(f"tmdb {tmdb} is already in Radarr (see radarr.movie)")
    found = [m for m in radarr.get("movie/lookup", term=f"tmdb:{tmdb}") if m.get("tmdbId") == tmdb]
    if not found:
        raise OpError(f"tmdb {tmdb} not found by Radarr's lookup")
    body = {**found[0], "qualityProfileId": profiles[profile], "rootFolderPath": root.rstrip("/"),
            "monitored": True, "minimumAvailability": "released",
            "addOptions": {"monitor": "movieOnly", "searchForMovie": False}}
    m = radarr.post("movie", body)
    log(f"radarr.add-movie tmdb {tmdb} -> movie {m.get('id')}")
    return {**pick(m, "id", "title", "year", "tmdbId", "monitored", "path"), "qualityProfile": profile}


def op_radarr_search(radarr, args):
    """Radarr MoviesSearch for one movie (its indexers, its profile, it grabs)."""
    mid = positive_int(args, "movie")
    radarr.get(f"movie/{mid}")  # unknown id -> error here, not a silent no-op command
    cmd = radarr.post("command", {"name": "MoviesSearch", "movieIds": [mid]})
    log(f"radarr.search movie {mid}, command {cmd.get('id')}")
    return {"movie": mid, "command": pick(cmd, "id", "name", "status")}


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


def op_queue_remove(arr, args):
    """Drop stale items (e.g. importBlocked after a manual import) from Radarr's or Sonarr's queue.
    Always removeFromClient=false and blocklist=false: the torrent keeps seeding, its data stays
    (transmission.remove decides that), and the release is not blocklisted.
    Removing one item drops every item of that download (Sonarr has one per episode), so one
    DELETE per download; "removed" lists all of that download's items, asked for or not."""
    ids = args.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids):
        raise OpError("ids must be a non-empty list of positive integers")
    q = arr.get("queue", pageSize=500, includeUnknownMovieItems="true", includeUnknownSeriesItems="true")
    records = q.get("records", [])
    known = {r.get("id"): r for r in records}
    missing = sorted({i for i in ids if i not in known})
    if missing:
        raise OpError(f"not in {arr.name}'s queue: {missing} (see {arr.name}.queue)")
    downloads = {}  # downloadId (or the item itself, without one) -> first asked id
    for i in sorted(set(ids)):
        downloads.setdefault(known[i].get("downloadId") or f"item:{i}", i)
    removed = []
    for key, i in downloads.items():
        arr.delete(f"queue/{i}", removeFromClient="false", blocklist="false")
        group = [r for r in records if r.get("downloadId") == key] if not key.startswith("item:") else [known[i]]
        removed += [pick(r, "id", "title", "downloadId", "trackedDownloadState") for r in group]
    return {"removed": removed, "downloads": len(downloads), "removeFromClient": False, "blocklist": False}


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


# ---- slice 2: Radarr import/rescan, Transmission files, Plex scan -----------

IMPORT_ROOTS = ("/srv/media/Transmission/complete", "/srv/media/Transmission/repack")
PLEX_ROOTS = ("/srv/media/Media",)
# Radarr's path -> the same dir as Plex's libraries know it (bind mount), "a=b;c=d".
PLEX_ALIASES = [tuple(x.split("=", 1)) for x in os.environ.get("PLEX_PATH_ALIASES", "").split(";") if "=" in x]


def positive_int(args, key):
    v = args.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise OpError(f"{key} must be a positive integer")
    return v


def under(path, roots, what):
    if not isinstance(path, str) or not path.startswith("/"):
        raise OpError(f"{what} must be an absolute path")
    p = os.path.normpath(path)
    if not any(p == r or p.startswith(r + "/") for r in roots):
        raise OpError(f"{what} must be under {' or '.join(roots)}")
    return p


def import_candidates(radarr, folder):
    # No movieId: with it Radarr scans the movie's library folder instead of `folder`.
    return radarr.get("manualimport", folder=folder, filterExistingFiles="true")


def command_view(c):
    return pick(c, "id", "name", "status", "result", "message", "queued", "started", "ended", "duration")


def op_radarr_manual_import_scan(radarr, args):
    folder = under(args.get("folder"), IMPORT_ROOTS, "folder")
    out = []
    for c in import_candidates(radarr, folder):
        m = c.get("movie") or {}
        out.append({
            **pick(c, "path", "relativePath", "size", "releaseGroup", "downloadId"),
            "movieId": m.get("id"), "movieTitle": m.get("title"),
            "quality": (c.get("quality") or {}).get("quality", {}).get("name"),
            "languages": names(c.get("languages")),
            "rejections": [r.get("reason") for r in c.get("rejections") or []],
        })
    return out


def queue_download_id(records, path):
    """The download a file belongs to: a folder scan doesn't say. Without it Radarr has no import on record
    for the torrent, and a torrent it didn't grab returns to the queue as "Movie title mismatch"."""
    for r in records:
        out = os.path.normpath(r.get("outputPath") or "/")
        if out != "/" and out not in IMPORT_ROOTS and (path == out or path.startswith(out + "/")):
            return r.get("downloadId")
    return None


def op_radarr_manual_import(radarr, args):
    """Import files Radarr itself found in the folder: quality/languages come from its scan,
    never from the caller. Copy mode = hardlink on the same filesystem (torrent keeps seeding)."""
    movie = positive_int(args, "movie")
    folder = under(args.get("folder"), IMPORT_ROOTS, "folder")
    files = args.get("files")
    if not isinstance(files, list) or not files:
        raise OpError("files must be a non-empty list of paths")
    wanted = sorted({under(f, IMPORT_ROOTS, "file") for f in files})
    found = {os.path.normpath(c.get("path", "")): c for c in import_candidates(radarr, folder)}
    missing = [f for f in wanted if f not in found]
    if missing:
        raise OpError(f"not in Radarr's scan of the folder (already imported, or not a video?): {missing}")
    queue = radarr.get("queue", pageSize=500, includeUnknownMovieItems="true").get("records", [])
    body = {"name": "ManualImport", "importMode": "copy", "files": [
        {"path": found[f]["path"], "movieId": movie, "quality": found[f].get("quality"),
         "languages": found[f].get("languages") or [], "releaseGroup": found[f].get("releaseGroup"),
         "downloadId": found[f].get("downloadId") or queue_download_id(queue, f), "indexerFlags": found[f].get("indexerFlags", 0)}
        for f in wanted]}
    return command_view(radarr.post("command", body))


UNPARSED = "unable to parse file"
NAME_REJECTION = re.compile(r"(?i)unknown movie|unable to parse")


def op_radarr_import_stuck(radarr, args):
    """Import finished grabs Radarr holds back only because it can't parse the file name ("unfaithful.mkv"),
    into the movie it grabbed them for. Only movies without a file, and only downloads with a single video.
    Left to a person: releases matched by ID or not at all (Radarr isn't sure of the movie)."""
    out, taken = [], set()
    for r in radarr.get("queue", pageSize=500).get("records", []):
        messages = [str(t).lower() for s in r.get("statusMessages") or [] for t in s.get("messages") or []]
        mid = r.get("movieId")
        if r.get("trackedDownloadState") != "importPending" or not mid or not r.get("downloadId"):
            continue
        if not messages or any(UNPARSED not in t for t in messages):
            continue
        item = pick(r, "movieId", "title")
        out.append(item)
        if mid in taken or radarr.get(f"movie/{mid}").get("hasFile"):
            item["skipped"] = "movie already has a file"
            continue
        found = radarr.get("manualimport", downloadId=r["downloadId"], filterExistingFiles="true") or []
        if len(found) != 1:
            item["skipped"] = f"{len(found)} video files, expected 1"
            continue
        rejected = [x.get("reason") for x in found[0].get("rejections") or []
                    if not NAME_REJECTION.search(str(x.get("reason")))]
        if rejected:
            item["skipped"] = f"rejected: {rejected}"
            continue
        taken.add(mid)
        item["file"] = under(found[0].get("path"), IMPORT_ROOTS, "file")
        if args.get("dry_run"):
            continue
        # quality/languages from the grabbed release: the file name has none
        cmd = radarr.post("command", {"name": "ManualImport", "importMode": "copy", "files": [
            {"path": found[0]["path"], "movieId": mid, "quality": r.get("quality"),
             "languages": r.get("languages") or [], "releaseGroup": found[0].get("releaseGroup"),
             "downloadId": r["downloadId"], "indexerFlags": found[0].get("indexerFlags", 0)}]})
        item["command"] = cmd.get("id")
        log(f"radarr.import-stuck movie {mid}: {item['file']}, command {cmd.get('id')}")
    return out


def op_radarr_rescan(radarr, args):
    return command_view(radarr.post("command", {"name": "RescanMovie", "movieId": positive_int(args, "movie")}))


def op_radarr_delete_movie(radarr, args):
    """Delete a movie from Radarr AND its files (the user's call). --title must match, as a check."""
    mid = positive_int(args, "id")
    mv = radarr.get(f"movie/{mid}")
    if mv.get("title") != args.get("title"):
        raise OpError(f"movie {mid} is {mv.get('title')!r}, not {args.get('title')!r}")
    q = radarr.get("queue", pageSize=500, movieIds=mid)
    if q.get("totalRecords"):
        raise OpError(f"movie {mid} has {q['totalRecords']} queue item(s)")
    radarr.delete(f"movie/{mid}", deleteFiles="true", addImportExclusion="false")
    log(f"radarr.delete-movie {mid} {mv.get('title')!r} ({mv.get('path')}), files deleted")
    return {"deleted": mid, "title": mv.get("title"), "path": mv.get("path")}


def op_radarr_command(radarr, args):
    return command_view(radarr.get(f"command/{positive_int(args, 'id')}"))


def op_transmission_files(tr, args):
    tid = positive_int(args, "id")
    ts = tr.rpc("torrent-get", {"ids": [tid], "fields": ["id", "name", "downloadDir", "files", "fileStats"]}).get("torrents") or []
    if not ts:
        raise OpError(f"no torrent with id {tid}")
    t = ts[0]
    files = [{"index": i, "name": f.get("name"), "length": f.get("length"), "bytesCompleted": f.get("bytesCompleted"),
              "wanted": s.get("wanted"), "priority": s.get("priority")}
             for i, (f, s) in enumerate(zip(t.get("files") or [], t.get("fileStats") or []))]
    return {**pick(t, "id", "name", "downloadDir"), "files": files}


def plex_section(plex, d):
    """-> (section, path as that section knows it) for a path under PLEX_ROOTS (longest location match)."""
    forms = [d] + [b + d[len(a):] for a, b in PLEX_ALIASES if d == a or d.startswith(a + "/")]
    best = None
    sections = ((plex.get("library/sections") or {}).get("MediaContainer") or {}).get("Directory") or []
    for sec in sections:
        for loc in sec.get("Location") or []:
            lp = str(loc.get("path", "")).rstrip("/")
            for f in forms:
                if lp and (f == lp or f.startswith(lp + "/")) and (best is None or len(lp) > len(best[1])):
                    best = (sec, lp, f)
    if best is None:
        raise OpError("no Plex library covers that path")
    return best[0], best[2]


def op_plex_scan(plex, args):
    """Partial scan of one directory, in the library whose location covers it."""
    sec, f = plex_section(plex, under(args.get("path"), PLEX_ROOTS, "path"))
    plex.get(f"library/sections/{urllib.parse.quote(str(sec.get('key')))}/refresh", path=f)
    return {"section": sec.get("title"), "path": f, "scanStarted": True}


def plex_movie(plex, args):
    """The Plex movie item whose media part is this file."""
    sec, f = plex_section(plex, under(args.get("file"), PLEX_ROOTS, "file"))
    if sec.get("type") != "movie":
        raise OpError(f"{sec.get('title')!r} is not a movie library")
    res = plex.get(f"library/sections/{urllib.parse.quote(str(sec.get('key')))}/all", type=1) or {}
    items = (res.get("MediaContainer") or {}).get("Metadata") or []
    for m in items:
        if any(p.get("file") == f for md in m.get("Media") or [] for p in md.get("Part") or []):
            return m
    raise OpError("Plex has no movie with that file (plex.scan its folder first)")


def plex_candidates(plex, rk, args):
    title = args.get("title")
    if not isinstance(title, str) or not title.strip():
        raise OpError("title must be a non-empty string (a name, or tmdb-<id> / imdb-tt<id>)")
    params = {"manual": 1, "title": title}
    if args.get("year") is not None:
        params["year"] = positive_int(args, "year")
    res = plex.get(f"library/metadata/{rk}/matches", **params) or {}
    return [pick(r, "guid", "name", "year", "score") for r in (res.get("MediaContainer") or {}).get("SearchResult") or []]


def op_plex_matches(plex, args):
    """What Plex matched a movie file to now, and its candidates for a title (Fix Match search)."""
    m = plex_movie(plex, args)
    return {"current": pick(m, "ratingKey", "title", "year", "guid"),
            "candidates": plex_candidates(plex, m.get("ratingKey"), args)[:10]}


def op_plex_match(plex, args):
    """Fix Match: set a movie file's Plex item to one candidate of plex.matches (same title/year search)."""
    m = plex_movie(plex, args)
    rk = m.get("ratingKey")
    hit = [c for c in plex_candidates(plex, rk, args) if c.get("guid") == args.get("guid")]
    if not hit:
        raise OpError("guid is not among the candidates for that title/year (see plex.matches)")
    year = {"year": hit[0]["year"]} if hit[0].get("year") else {}  # Plex answers 400 to an empty year
    plex.get(f"library/metadata/{rk}/match", http_method="PUT", guid=hit[0]["guid"], name=hit[0].get("name", ""), **year)
    log(f"plex.match {args.get('file')} -> {hit[0]}")
    return {"ratingKey": rk, "was": pick(m, "title", "year"), "now": hit[0]}


# ---- slice 3: donors (Prowlarr search -> Transmission repack/) ---------------

TRANSMISSION_ROOT = "/srv/media/Transmission"
REPACK = "/srv/media/Transmission/repack"
HANDLE_TTL = 24 * 3600
DONOR_KBPS = 1  # start limit: enough for magnet metadata, not for the video (lang-repack-design §3.3)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None  # Prowlarr answers magnet-only results with a redirect to magnet:


class Prowlarr:
    """Search results become opaque handles: download URLs carry apikey=, magnets a tracker passkey.
    Both stay in this process; callers only ever see the handle."""

    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key
        self.handles = {}
        self.lock = threading.Lock()

    def get(self, path, **params):
        url = f"{self.url}/api/v1/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers={"X-Api-Key": self.key, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:  # searches hit the trackers
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise OpError(f"prowlarr HTTP {e.code}: {upstream_message(e)}") from None
        except urllib.error.URLError as e:
            raise OpError(f"prowlarr unreachable: {type(e.reason).__name__}") from None

    def remember(self, release):
        now = time.time()
        with self.lock:
            for h in [h for h, v in self.handles.items() if v["expires"] < now]:
                del self.handles[h]
            handle = secrets.token_hex(6)
            self.handles[handle] = {**release, "expires": now + HANDLE_TTL}
        return handle

    def release(self, handle):
        with self.lock:
            r = self.handles.get(handle) if isinstance(handle, str) else None
        if not r or r["expires"] < time.time():
            raise OpError("unknown or expired release handle (handles live 24 h and are lost on a restart; search again)")
        return r

    def torrent(self, r):
        """-> ("filename", magnet) or ("metainfo", base64 .torrent)."""
        if str(r.get("magnet") or "").startswith("magnet:"):
            return "filename", r["magnet"]
        u = urllib.parse.urlsplit(str(r.get("download") or ""))
        if not re.fullmatch(r"/\d+/download", u.path):
            raise OpError("release has no magnet and no Prowlarr download link")
        base = urllib.parse.urlsplit(self.url)  # always fetch from the local Prowlarr, whatever host it named
        url = urllib.parse.urlunsplit((base.scheme, base.netloc, u.path, u.query, ""))
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(urllib.request.Request(url, headers={"X-Api-Key": self.key}), timeout=60) as resp:
                data = resp.read(16 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""
            if loc.startswith("magnet:"):
                return "filename", loc
            raise OpError(f"prowlarr download HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise OpError(f"prowlarr unreachable: {type(e.reason).__name__}") from None
        if not data.startswith(b"d"):
            raise OpError("prowlarr download is not a .torrent file")
        return "metainfo", base64.b64encode(data).decode()


class Donors:
    def __init__(self, prowlarr, transmission):
        self.prowlarr = prowlarr
        self.transmission = transmission


def op_prowlarr_search(prowlarr, args):
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise OpError("query must be a non-empty string")
    params = {"query": query, "type": "search", "limit": 100}
    wanted = args.get("indexers") or []
    if wanted:
        known = {str(i.get("name", "")).lower(): i.get("id") for i in prowlarr.get("indexer")}
        missing = [n for n in wanted if not isinstance(n, str) or n.lower() not in known]
        if missing:
            raise OpError(f"unknown indexer(s) {missing}; known: {sorted(known)}")
        params["indexerIds"] = [known[n.lower()] for n in wanted]
    cats = args.get("categories") or []
    if cats:
        if not all(isinstance(c, int) and not isinstance(c, bool) and c > 0 for c in cats):
            raise OpError("categories must be positive integers")
        params["categories"] = cats
    out = []
    for r in prowlarr.get("search", **params):
        handle = None  # only torrents can go to transmission.add; usenet results (anibel) are listed without one
        if r.get("protocol") == "torrent":
            handle = prowlarr.remember({"title": r.get("title"), "magnet": r.get("magnetUrl"), "download": r.get("downloadUrl")})
        out.append({"handle": handle, **pick(r, "protocol", "title", "size", "seeders", "leechers", "grabs", "files",
                                             "indexer", "publishDate", "imdbId", "tmdbId"),
                    "categories": names(r.get("categories"))})
    return out


def in_root(path, root):
    p = os.path.normpath(str(path or "/"))
    return p == root or p.startswith(root + "/")


def in_repack(path):
    return in_root(path, REPACK)


def repack_torrent(tr, args):
    tid = positive_int(args, "id")
    ts = tr.rpc("torrent-get", {"ids": [tid], "fields": ["id", "name", "downloadDir", "files"]}).get("torrents") or []
    if not ts:
        raise OpError(f"no torrent with id {tid}")
    if not in_repack(ts[0].get("downloadDir")):
        raise OpError(f"torrent {tid} is not in {REPACK}; only donor torrents there can be changed")
    return ts[0]


def op_transmission_add(donors, args):
    """Add paused, cap the download at DONOR_KBPS, then start: metadata arrives, the video doesn't."""
    tr = donors.transmission
    r = donors.prowlarr.release(args.get("release"))
    kind, value = donors.prowlarr.torrent(r)
    added = tr.rpc("torrent-add", {kind: value, "download-dir": REPACK, "paused": True})
    if "torrent-duplicate" in added:
        t = added["torrent-duplicate"]
        return {**pick(t, "id", "name"), "duplicate": True}
    t = added.get("torrent-added") or {}
    if not t.get("id"):
        raise OpError("transmission did not return the added torrent")
    tr.rpc("torrent-set", {"ids": [t["id"]], "downloadLimited": True, "downloadLimit": DONOR_KBPS})
    tr.rpc("torrent-start", {"ids": [t["id"]]})
    return {**pick(t, "id", "name"), "duplicate": False, "downloadDir": REPACK, "downloadLimitKBps": DONOR_KBPS}


def file_indexes(args, key, count):
    v = args.get(key) or []
    if not isinstance(v, list) or not all(isinstance(i, int) and not isinstance(i, bool) and 0 <= i < count for i in v):
        raise OpError(f"{key} must be file indexes 0..{count - 1} (see transmission.files)")
    return v


def op_transmission_select(tr, args):
    t = repack_torrent(tr, args)
    n = len(t.get("files") or [])
    if n == 0:
        raise OpError("no file list yet (metadata not fetched); try again shortly")
    wanted, unwanted = file_indexes(args, "wanted", n), file_indexes(args, "unwanted", n)
    if not wanted and not unwanted:
        raise OpError("give --wanted and/or --unwanted")
    if set(wanted) & set(unwanted):
        raise OpError("an index is both wanted and unwanted")
    fields = {}
    if wanted:
        fields["files-wanted"] = wanted
    if unwanted:
        fields["files-unwanted"] = unwanted
    tr.rpc("torrent-set", {"ids": [t["id"]], **fields})
    return {"id": t["id"], "wanted": wanted, "unwanted": unwanted}


def op_transmission_unlimit(tr, args):
    t = repack_torrent(tr, args)
    tr.rpc("torrent-set", {"ids": [t["id"]], "downloadLimited": False})
    return {"id": t["id"], "downloadLimited": False}


def op_transmission_nudge(tr, args):
    """Stop, start and reannounce a stuck repack/ torrent (what pause/resume by hand fixed for Kiki at 99%)."""
    t = repack_torrent(tr, args)
    ids = [t["id"]]
    tr.rpc("torrent-stop", {"ids": ids})
    time.sleep(1)
    tr.rpc("torrent-start", {"ids": ids})
    tr.rpc("torrent-reannounce", {"ids": ids})
    log(f"transmission.nudge {t['id']}: stopped, started, reannounced")
    return {"id": t["id"], "name": t.get("name"), "nudged": True}


def library_links(t):
    """Files of the torrent that may still be in the library. /srv/media is one filesystem, so
    link count 1 means no other name (e.g. under Media) points at the data. Unknown = refuse."""
    held = []
    for f in t.get("files") or []:
        # realpath: a symlinked dir under the root must not lead into Media or another fs
        p = os.path.realpath(os.path.join(t["downloadDir"], f.get("name", "")))
        if not in_root(p, os.path.realpath(TRANSMISSION_ROOT)):
            held.append((f.get("name"), "path outside " + TRANSMISSION_ROOT))
            continue
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue  # nothing on disk (never downloaded, or .part)
        except OSError as e:
            held.append((f.get("name"), f"cannot stat: {e.strerror}"))
            continue
        if not stat.S_ISREG(st.st_mode):
            held.append((f.get("name"), "not a regular file"))
        elif st.st_nlink > 1:
            held.append((f.get("name"), f"{st.st_nlink} links (still in the library?)"))
    return held


# ---- seeding policy (user rule 2026-12-09): baravik grabs seed BARAVIK_DAYS after finishing --------

COMPLETE = TRANSMISSION_ROOT + "/complete"
BARAVIK = "baravik"  # case-insensitive substring of the indexer name in Radarr/Sonarr history
BARAVIK_DAYS = 90  # was 30 until 2026-12-25
RUTRACKER = "rutracker"  # same, for grabs that needn't seed at all (user rule 2026-12-25)
RUTRACKER_HOST = re.compile(r"(?i)(^|\.)(t-ru\.org|rutracker\.(org|cc|net|nl))$")
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".m2ts", ".mov", ".wmv", ".mpg", ".mpeg", ".webm", ".vob"}
TORRENT_FIELDS = ["id", "name", "downloadDir", "files", "hashString", "doneDate", "percentDone"]


class Seeding:
    def __init__(self, transmission, radarr, sonarr):
        self.transmission, self.radarr, self.sonarr = transmission, radarr, sonarr

    def torrent(self, tid):
        ts = self.transmission.rpc("torrent-get", {"ids": [tid], "fields": TORRENT_FIELDS}).get("torrents") or []
        if not ts:
            raise OpError(f"no torrent with id {tid}")
        return ts[0]

    def origin(self, t):
        """Who grabbed it, from Radarr/Sonarr history by torrent hash: {arr, indexer, records} or None."""
        h = str(t.get("hashString") or "").upper()
        if not re.fullmatch(r"[0-9A-F]{40}", h):
            raise OpError("torrent has no usable hash")
        for arr in (self.radarr, self.sonarr):
            recs = [r for r in (arr.get("history", downloadId=h, pageSize=50).get("records") or [])
                    if r.get("eventType") == "grabbed"]
            if recs:
                return {"arr": arr, "indexer": str((recs[0].get("data") or {}).get("indexer") or ""), "records": recs}
        return None

    def is_rutracker(self, t, o):
        """By the indexer in the history; without one (added by hand), by its tracker hosts."""
        if o:
            return RUTRACKER in o["indexer"].lower()
        ts = self.transmission.rpc("torrent-get", {"ids": [t["id"]], "fields": ["trackers"]}).get("torrents") or [{}]
        # hosts only, compared here: an announce URL carries the passkey
        hosts = [urllib.parse.urlsplit(str(x.get("announce"))).hostname or "" for x in ts[0].get("trackers") or []]
        return any(RUTRACKER_HOST.search(h) for h in hosts)

    def library_inodes(self, o):
        """(dev, ino) of the files Radarr/Sonarr record as the library copy for this grab."""
        paths = []
        if o["arr"] is self.radarr:
            for mid in {r.get("movieId") for r in o["records"] if r.get("movieId")}:
                f = (self.radarr.get(f"movie/{int(mid)}") or {}).get("movieFile") or {}
                paths.append(f.get("path"))
        else:
            for sid in {r.get("seriesId") for r in o["records"] if r.get("seriesId")}:
                paths += [f.get("path") for f in self.sonarr.get("episodefile", seriesId=int(sid)) or []]
        out = set()
        for p in paths:
            if isinstance(p, str) and in_root(os.path.realpath(p), os.path.realpath(LIBRARY)):
                try:
                    st = os.lstat(os.path.realpath(p))
                    out.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
        return out


def all_library_inodes():
    """(dev, ino) of every file in the library."""
    def fail(e):
        raise OpError(f"cannot read the library: {e.strerror}")
    out = set()
    for d, _, files in os.walk(LIBRARY, onerror=fail):
        for f in files:
            try:
                st = os.lstat(os.path.join(d, f))
            except FileNotFoundError:
                continue  # renamed or replaced meanwhile
            out.add((st.st_dev, st.st_ino))
    return out


def done_days(t):
    d = t.get("doneDate") or 0
    return (time.time() - d) / 86400 if d > 0 and t.get("percentDone") == 1 else None


def is_baravik(o):
    return bool(o) and BARAVIK in o["indexer"].lower()


def op_transmission_retire(seeding, args):
    """Remove a finished torrent whose videos the library keeps: a baravik grab from complete/ once it
    has seeded BARAVIK_DAYS, a RuTracker one from anywhere at once. Every video file must be the very
    file (inode) in the library (baravik: the one Radarr/Sonarr record), so the library keeps it; other
    files (.nfo, samples...) go with the torrent. Unknown source = refuse. drop_unused (RuTracker only):
    videos the library doesn't use may go too, as long as it keeps at least one."""
    tid = positive_int(args, "id")
    t = seeding.torrent(tid)
    d = t.get("downloadDir")
    o = seeding.origin(t)
    baravik = is_baravik(o)
    if not baravik and not seeding.is_rutracker(t, o):
        raise OpError(f"torrent {tid} is neither a baravik grab nor from RuTracker "
                      f"(indexer: {o['indexer'] if o else 'no history'}); use transmission.remove")
    root = COMPLETE if baravik else TRANSMISSION_ROOT
    if not isinstance(d, str) or not in_root(os.path.realpath(d), os.path.realpath(root)):
        raise OpError(f"torrent {tid} is not under {root}")
    age = done_days(t)
    if age is None:
        raise OpError(f"torrent {tid} has not finished downloading")
    if baravik and age < BARAVIK_DAYS:
        raise OpError(f"torrent {tid} has seeded {int(age)} of {BARAVIK_DAYS} days")
    lib = seeding.library_inodes(o) if baravik else all_library_inodes()
    drop = bool(args.get("drop_unused"))
    if drop and baravik:
        raise OpError("drop-unused is for RuTracker torrents only")
    held, videos, unused = [], 0, []
    for f in t.get("files") or []:
        name = f.get("name", "")
        p = os.path.realpath(os.path.join(d, name))
        if not in_root(p, os.path.realpath(d)):
            held.append((name, "path outside the torrent folder"))
            continue
        try:
            st = os.lstat(p)
        except OSError as e:
            if not (drop and isinstance(e, FileNotFoundError)):  # an unwanted file, never downloaded
                held.append((name, f"cannot stat: {e.strerror}"))
            continue
        if not stat.S_ISREG(st.st_mode):
            held.append((name, "not a regular file"))
        elif os.path.splitext(name)[1].lower() in VIDEO_EXT:
            if (st.st_dev, st.st_ino) in lib:
                videos += 1
            elif drop:
                unused.append(name)
            else:
                held.append((name, "not the library copy"))
    if held or not videos:
        raise OpError(f"torrent {tid} not retired: {held[:5] or 'no video files in the library'}")
    result = {"id": tid, "name": t.get("name"), "indexer": o["indexer"] if o else "RuTracker (tracker host)", "seededDays": int(age),
              "videoFiles": videos, "dryRun": bool(args.get("dry_run"))}
    if drop:
        result["unusedVideos"] = unused
    if not result["dryRun"]:
        seeding.transmission.rpc("torrent-remove", {"ids": [tid], "delete-local-data": True})
        log(f"transmission.retire {tid} ({result['indexer']}, {int(age)} days): library keeps {videos} video file(s), {len(unused)} unused deleted")
    return result


def op_transmission_remove(seeding, args):
    """Remove a torrent and its data, from anywhere under TRANSMISSION_ROOT, only if none of
    its files is hardlinked elsewhere (user rule 2026-12-07: originals/donors go after a week).
    Outside repack/, a baravik grab must also have seeded BARAVIK_DAYS (user rule 2026-12-09)."""
    tr = seeding.transmission
    tid = positive_int(args, "id")
    t = seeding.torrent(tid)
    d = t.get("downloadDir")
    if not isinstance(d, str) or not in_root(os.path.realpath(d), os.path.realpath(TRANSMISSION_ROOT)):
        raise OpError(f"torrent {tid} is not under {TRANSMISSION_ROOT}")
    if not in_root(os.path.realpath(d), os.path.realpath(REPACK)):
        o = seeding.origin(t)  # lookup errors refuse
        age = done_days(t)
        if is_baravik(o) and (age is None or age < BARAVIK_DAYS):
            raise OpError(f"torrent {tid} is a baravik grab ({o['indexer']}) and seeds {BARAVIK_DAYS} days; "
                          f"{0 if age is None else int(age)} so far")
    held = library_links(t)
    if held:
        raise OpError(f"torrent {tid} not removed; files still linked or unknown: {held[:5]}")
    tr.rpc("torrent-remove", {"ids": [tid], "delete-local-data": True})
    return {"removed": tid, "name": t.get("name"), "dataDeleted": True}


# ---- library swap (langrepack slice 2) ---------------------------------------

LIBRARY = "/srv/media/Media"
REPLACED = REPACK + "/.replaced"
MEDIA_GID_NAME = "media"


def real_file(path, root, what):
    """realpath under root (both resolved), lstat'ed: a regular file, never a symlink."""
    under(path, (root,), what)
    if os.path.islink(path):
        raise OpError(f"{what} must not be a symlink")
    rp = os.path.realpath(path)
    if not in_root(rp, os.path.realpath(root)) or rp == os.path.realpath(root):
        raise OpError(f"{what} must be under {root}")
    try:
        st = os.lstat(rp)
    except OSError as e:
        raise OpError(f"{what}: cannot stat ({e.strerror})")
    if not stat.S_ISREG(st.st_mode):
        raise OpError(f"{what} must be a regular file")
    return rp, st


def backup_slot(path):
    """path, or for a second swap of the same file on the same day path's stem + .1, .2, ... + ext."""
    stem, ext = os.path.splitext(path)
    n, cand = 0, path
    while os.path.lexists(cand):
        n += 1
        cand = f"{stem}.{n}{ext}"
    return cand


def op_library_swap(lock, args):
    """Put a repacked file in place of a library file. Order: link new under a temp name next to
    old, hardlink old into REPLACED (kept a week, user rule), then rename the temp over old's
    name: the library name never disappears, and nothing changes until both links exist."""
    old, ost = real_file(args.get("old"), LIBRARY, "old")
    new, nst = real_file(args.get("new"), REPACK, "new")
    if in_root(new, REPLACED):
        raise OpError(f"new must not be under {REPLACED}")
    if ost.st_ino != positive_int(args, "expect_inode") or int(ost.st_mtime) != positive_int(args, "expect_mtime"):
        raise OpError("old changed since the probe (inode or mtime differs); probe again")
    if ost.st_dev != nst.st_dev:
        raise OpError("old and new are on different filesystems")
    if nst.st_gid != grp.getgrnam(MEDIA_GID_NAME).gr_gid or nst.st_mode & 0o660 != 0o660:
        raise OpError("new must be group media and group read/write (chmod 664)")
    d, base = os.path.split(old)
    final = os.path.join(d, os.path.splitext(base)[0] + os.path.splitext(new)[1])
    if final != old and os.path.lexists(final):
        raise OpError("target name (old's stem + new's extension) already exists")
    slot = os.path.join(REPLACED, time.strftime("%Y-%m-%d"), os.path.relpath(old, LIBRARY))
    tmp = os.path.join(d, f".arr-swap-{secrets.token_hex(4)}.tmp")
    with lock:
        backup = backup_slot(slot)
        try:
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            os.link(new, tmp)
        except OSError as e:
            raise OpError(f"swap failed, library unchanged: {e.strerror}")
        try:
            os.link(old, backup)
            os.rename(tmp, final)
        except OSError as e:
            for leftover in (tmp, backup):
                if os.path.lexists(leftover) and os.path.samefile(leftover, new if leftover == tmp else old):
                    os.unlink(leftover)
            raise OpError(f"swap failed, library unchanged: {e.strerror}")
        if final != old:
            try:
                os.unlink(old)
            except OSError as e:
                raise OpError(f"new is in place as {final}, but old's name could not be removed: {e.strerror}")
    log(f"library.swap {old} (ino {ost.st_ino}, {ost.st_size} B) -> {final} (ino {nst.st_ino}, {nst.st_size} B); "
        f"old kept at {backup}")
    return {"old": {"path": old, "inode": ost.st_ino, "size": ost.st_size, "keptAt": backup},
            "new": {"path": final, "inode": nst.st_ino, "size": nst.st_size, "from": new}}


# ---- slice 4: Sonarr (series, episodes, queue, add, import, rescan) ----------

EPISODE_SPEC = re.compile(r"(?i)S(\d{1,3})((?:E\d{1,4})+)")


def series_view(s, profiles):
    stats = s.get("statistics") or {}
    return {**pick(s, "id", "title", "year", "tvdbId", "imdbId", "monitored", "status", "path", "qualityProfileId"),
            "qualityProfile": profiles.get(s.get("qualityProfileId")),
            "episodeFileCount": stats.get("episodeFileCount"), "episodeCount": stats.get("episodeCount")}


def op_sonarr_series(sonarr, args):
    """Series already in Sonarr, by TVDB id or title substring."""
    tvdb, title = args.get("tvdb"), args.get("title")
    if (tvdb is None) == (title is None):
        raise OpError("give exactly one of tvdb, title")
    if tvdb is not None:
        series = sonarr.get("series", tvdbId=positive_int(args, "tvdb"))
    else:
        if not isinstance(title, str) or not title.strip():
            raise OpError("title must be a non-empty string")
        series = [s for s in sonarr.get("series") if title.lower() in str(s.get("title", "")).lower()]
    profiles = {p["id"]: p["name"] for p in sonarr.get("qualityprofile")}
    return [series_view(s, profiles) for s in series]


def op_sonarr_lookup(sonarr, args):
    """Search TVDB through Sonarr (to find the tvdb id for add-series)."""
    term = args.get("term")
    if not isinstance(term, str) or not term.strip():
        raise OpError("term must be a non-empty string")
    return [{**pick(s, "title", "year", "tvdbId", "imdbId", "network", "status"),
             "seasons": len(s.get("seasons") or []), "inSonarr": bool(s.get("id"))}
            for s in sonarr.get("series/lookup", term=term)[:25]]


def op_sonarr_add_series(sonarr, args):
    """Add by TVDB id with an existing quality profile and root folder; monitored, season
    folders, no search (files come from manual import or the user's own grab).
    monitor="none" monitors the series but no episodes (pick them with sonarr.episodes.monitor)."""
    tvdb = positive_int(args, "tvdb")
    monitor = args.get("monitor", "all")
    if monitor not in ("all", "none"):
        raise OpError("monitor must be all or none")
    profiles = {str(p.get("name")): p.get("id") for p in sonarr.get("qualityprofile")}
    roots = [str(r.get("path", "")).rstrip("/") for r in sonarr.get("rootfolder")]
    profile, root = args.get("profile"), args.get("root")
    if profile not in profiles:
        raise OpError(f"unknown profile {profile!r}; known: {sorted(profiles)}")
    if not isinstance(root, str) or root.rstrip("/") not in roots:
        raise OpError(f"unknown root folder {root!r}; known: {roots}")
    if sonarr.get("series", tvdbId=tvdb):
        raise OpError(f"tvdb {tvdb} is already in Sonarr (see sonarr.series)")
    found = [s for s in sonarr.get("series/lookup", term=f"tvdb:{tvdb}") if s.get("tvdbId") == tvdb]
    if not found:
        raise OpError(f"tvdb {tvdb} not found by Sonarr's lookup")
    body = {**found[0], "qualityProfileId": profiles[profile], "rootFolderPath": root.rstrip("/"),
            "monitored": True, "seasonFolder": True,
            "addOptions": {"monitor": monitor, "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False}}
    s = sonarr.post("series", body)
    note = {}
    if monitor == "none":
        # Sonarr applies monitor=none (series monitored=false too) when its first RefreshSeries of the
        # new series finishes, seconds after this POST; a PUT before that is undone. Wait, then re-monitor.
        if not wait_series_refresh(sonarr, s["id"]):
            note = {"note": f"Sonarr's first refresh took over {ADD_WAIT} s; check sonarr.series and run "
                            "sonarr.series.monitor --monitored true if it shows false"}
        if not sonarr.get(f"series/{s['id']}").get("monitored"):
            set_series_monitored(sonarr, s["id"], True)
        s = {**s, **pick(sonarr.get(f"series/{s['id']}"), "monitored")}
    return {**series_view(s, {v: k for k, v in profiles.items()}), **note}


ADD_WAIT = 60  # s; a new series' first RefreshSeries (TVDB fetch + disk scan)


def wait_series_refresh(sonarr, sid):
    """True once a RefreshSeries command for this series has finished."""
    deadline = time.time() + ADD_WAIT
    while time.time() < deadline:
        for c in sonarr.get("command") or []:
            b = c.get("body") or {}
            if c.get("name") == "RefreshSeries" and (sid in (b.get("seriesIds") or []) or b.get("seriesId") == sid) \
                    and c.get("status") in ("completed", "failed", "aborted", "cancelled"):
                return True
        time.sleep(2)
    return False


def op_sonarr_episodes(sonarr, args):
    sid = positive_int(args, "series")
    eps = sonarr.get("episode", seriesId=sid)
    return [pick(e, "id", "seasonNumber", "episodeNumber", "title", "airDate", "hasFile", "monitored", "episodeFileId")
            for e in sorted(eps, key=lambda e: (e.get("seasonNumber", 0), e.get("episodeNumber", 0)))]


def bool_arg(args, key):
    v = {"true": True, "false": False}.get(args.get(key), args.get(key))
    if not isinstance(v, bool):
        raise OpError(f"{key} must be true or false")
    return v


def episode_ids(sonarr, sid, specs):
    """Episode ids for S01E02[E03] specs in one series; refuses any not in it."""
    if not isinstance(specs, list) or not specs:
        raise OpError("give at least one episode (S01E02)")
    by_num = {(e.get("seasonNumber"), e.get("episodeNumber")): e.get("id") for e in sonarr.get("episode", seriesId=sid)}
    ids, missing = [], []
    for spec in specs:
        m = EPISODE_SPEC.fullmatch(spec) if isinstance(spec, str) else None
        if not m:
            raise OpError(f"bad episode {spec!r}: use S01E02[E03...]")
        season = int(m.group(1))
        for n in (int(n) for n in m.group(2).upper().split("E")[1:]):
            if (season, n) not in by_num:
                missing.append(f"S{season:02d}E{n:02d}")
            elif by_num[(season, n)] not in ids:
                ids.append(by_num[(season, n)])
    if missing:
        raise OpError(f"not in series {sid}: {', '.join(missing)} (see sonarr.episodes)")
    return ids


def op_sonarr_episodes_monitor(sonarr, args):
    """Set monitored on the given episodes (S01E02) of one series; refuses ones not in it."""
    sid = positive_int(args, "series")
    monitored = bool_arg(args, "monitored")
    ids = episode_ids(sonarr, sid, args.get("episodes"))
    sonarr.request("episode/monitor", {"episodeIds": ids, "monitored": monitored}, {}, method="PUT")
    log(f"sonarr.episodes.monitor series {sid}: {len(ids)} episode(s) monitored={monitored}")
    return {"series": sid, "episodeIds": ids, "monitored": monitored}


def op_sonarr_episodes_search(sonarr, args):
    """Sonarr EpisodeSearch for the given episodes of one series (its indexers, its profile, it grabs)."""
    sid = positive_int(args, "series")
    ids = episode_ids(sonarr, sid, args.get("episodes"))
    cmd = sonarr.post("command", {"name": "EpisodeSearch", "episodeIds": ids})
    log(f"sonarr.episodes.search series {sid}: {len(ids)} episode(s), command {cmd.get('id')}")
    return {"series": sid, "episodeIds": ids, "command": pick(cmd, "id", "name", "status")}


def op_sonarr_season_search(sonarr, args):
    """Sonarr SeasonSearch: one whole season of one series, so season packs qualify (an episode search
    rejects them). Sonarr grabs per profile."""
    sid = positive_int(args, "series")
    season = args.get("season")
    seasons = {e.get("seasonNumber") for e in sonarr.get("episode", seriesId=sid)}
    if not isinstance(season, int) or isinstance(season, bool) or season not in seasons:
        raise OpError(f"season must be one of series {sid}'s seasons: {sorted(seasons)}")
    cmd = sonarr.post("command", {"name": "SeasonSearch", "seriesId": sid, "seasonNumber": season})
    log(f"sonarr.season.search series {sid} season {season}, command {cmd.get('id')}")
    return {"series": sid, "season": season, "command": pick(cmd, "id", "name", "status")}


def set_series_monitored(sonarr, sid, monitored):
    """PUT the series back as Sonarr returned it, only `monitored` changed (seasons and episodes untouched)."""
    s = sonarr.get(f"series/{sid}")
    s["monitored"] = monitored
    return sonarr.request(f"series/{sid}", s, {}, method="PUT")


def op_sonarr_series_monitor(sonarr, args):
    """Series-level monitored flag. Sonarr's automatic searches skip unmonitored series."""
    sid = positive_int(args, "series")
    monitored = bool_arg(args, "monitored")
    s = set_series_monitored(sonarr, sid, monitored)
    log(f"sonarr.series.monitor series {sid}: monitored={monitored}")
    return pick(s, "id", "title", "monitored")


def op_sonarr_remove_series(sonarr, args):
    """Drop a series from Sonarr (e.g. a wrong TVDB match). Never deletes files; --title must match, as a check."""
    sid = positive_int(args, "series")
    s = sonarr.get(f"series/{sid}")
    if s.get("title") != args.get("title"):
        raise OpError(f"series {sid} is {s.get('title')!r}, not {args.get('title')!r}")
    q = sonarr.get("queue", pageSize=500, seriesIds=sid)
    if q.get("totalRecords"):
        raise OpError(f"series {sid} has {q['totalRecords']} queue item(s)")
    sonarr.delete(f"series/{sid}", deleteFiles="false", addImportListExclusion="false")
    log(f"sonarr.remove-series {sid} {s.get('title')!r} ({s.get('path')}), files kept")
    return {"removed": sid, "title": s.get("title"), "path": s.get("path"), "filesKept": True}


def op_sonarr_queue(sonarr, args):
    q = sonarr.get("queue", pageSize=500, includeUnknownSeriesItems="true")
    out = []
    for r in q.get("records", []):
        item = pick(r, "id", "seriesId", "episodeId", "seasonNumber", "title", "status", "trackedDownloadStatus",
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


def sonarr_candidates(sonarr, folder):
    return sonarr.get("manualimport", folder=folder, filterExistingFiles="true")


def op_sonarr_manual_import_scan(sonarr, args):
    folder = under(args.get("folder"), IMPORT_ROOTS, "folder")
    out = []
    for c in sonarr_candidates(sonarr, folder):
        s = c.get("series") or {}
        out.append({
            **pick(c, "path", "relativePath", "size", "releaseGroup", "downloadId", "seasonNumber"),
            "seriesId": s.get("id"), "seriesTitle": s.get("title"),
            "episodes": [f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}" for e in c.get("episodes") or []],
            "quality": (c.get("quality") or {}).get("quality", {}).get("name"),
            "languages": names(c.get("languages")),
            "rejections": [r.get("reason") for r in c.get("rejections") or []],
        })
    return out


def parse_file_spec(spec):
    """"PATH" or "PATH=S01E02[E03...]" -> (path, (season, [episodes]) or None)."""
    if not isinstance(spec, str):
        raise OpError("each file must be a string: PATH or PATH=S01E02")
    path, _, ep = spec.rpartition("=")
    m = EPISODE_SPEC.fullmatch(ep) if path else None
    if not m:
        return under(spec, IMPORT_ROOTS, "file"), None
    return under(path, IMPORT_ROOTS, "file"), (int(m.group(1)), [int(n) for n in m.group(2).upper().split("E")[1:]])


def op_sonarr_manual_import(sonarr, args):
    """Import files Sonarr itself found in the folder (quality/languages from its scan), into the
    given series, at the given episodes (PATH=S01E02) or Sonarr's own match. Copy mode = hardlink."""
    sid = positive_int(args, "series")
    folder = under(args.get("folder"), IMPORT_ROOTS, "folder")
    files = args.get("files")
    if not isinstance(files, list) or not files:
        raise OpError("files must be a non-empty list: PATH or PATH=S01E02")
    specs = dict(parse_file_spec(f) for f in files)
    if len(specs) != len(files):
        raise OpError("a file is listed twice")
    found = {os.path.normpath(c.get("path", "")): c for c in sonarr_candidates(sonarr, folder)}
    missing = sorted(p for p in specs if p not in found)
    if missing:
        raise OpError(f"not in Sonarr's scan of the folder (already imported, or not a video?): {missing}")
    by_num = {(e.get("seasonNumber"), e.get("episodeNumber")): e.get("id") for e in sonarr.get("episode", seriesId=sid)}
    out, used = [], set()
    for path, spec in sorted(specs.items()):
        c = found[path]
        if spec:
            season, nums = spec
            unknown = [n for n in nums if (season, n) not in by_num]
            if unknown:
                raise OpError(f"{path}: no episode S{season:02d}E{unknown[0]:02d} in series {sid} (see sonarr.episodes)")
            ids = [by_num[(season, n)] for n in nums]
        else:
            if (c.get("series") or {}).get("id") != sid or not c.get("episodes"):
                raise OpError(f"{path}: Sonarr did not match it to series {sid}; give PATH=S01E02")
            season = c.get("seasonNumber")
            ids = [e.get("id") for e in c["episodes"]]
        if used & set(ids):
            raise OpError(f"{path}: an episode is already given to another file")
        used |= set(ids)
        out.append({"path": c["path"], "seriesId": sid, "seasonNumber": season, "episodeIds": ids,
                    "quality": c.get("quality"), "languages": c.get("languages") or [],
                    "releaseGroup": c.get("releaseGroup"), "downloadId": c.get("downloadId"),
                    "indexerFlags": c.get("indexerFlags", 0),
                    "releaseType": "multiEpisode" if len(ids) > 1 else "singleEpisode"})
    return command_view(sonarr.post("command", {"name": "ManualImport", "importMode": "copy", "files": out}))


def op_sonarr_rescan(sonarr, args):
    return command_view(sonarr.post("command", {"name": "RescanSeries", "seriesId": positive_int(args, "series")}))


def op_sonarr_rename(sonarr, args):
    """Rename a series' files to Sonarr's naming format (Sonarr's own preview, then RenameFiles).
    dry_run returns the preview only. Needs renameEpisodes on (declarr.nix), else nothing to do."""
    sid = positive_int(args, "series")
    preview = [{**pick(p, "seasonNumber", "episodeNumbers", "existingPath", "newPath"), "episodeFileId": p.get("episodeFileId")}
               for p in sonarr.get("rename", seriesId=sid)]
    if args.get("dry_run") or not preview:
        return {"series": sid, "files": preview, "command": None}
    cmd = sonarr.post("command", {"name": "RenameFiles", "seriesId": sid, "files": [p["episodeFileId"] for p in preview]})
    return {"series": sid, "files": preview, "command": command_view(cmd)}


def op_sonarr_command(sonarr, args):
    return command_view(sonarr.get(f"command/{positive_int(args, 'id')}"))


KEEP_REPLACED_DAYS = 7  # user rule: originals stay a week after a swap


def op_library_purge_replaced(lock, args):
    """Delete REPLACED/<YYYY-MM-DD>/ trees older than KEEP_REPLACED_DAYS (date from the folder name).
    Regular files only; symlinks, odd names and anything resolving outside the date dir are skipped
    and reported. Empty dirs are removed afterwards."""
    dry = bool(args.get("dry_run"))
    today = datetime.date.today()
    root = os.path.realpath(REPLACED)
    purged, nbytes, skipped = 0, 0, []
    with lock:
        try:
            entries = sorted(os.listdir(root))
        except FileNotFoundError:
            entries = []
        for name in entries:
            day = os.path.join(root, name)
            try:
                age = (today - datetime.date.fromisoformat(name)).days if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) else None
            except ValueError:
                age = None
            if age is None or os.path.islink(day) or not os.path.isdir(day):
                skipped.append((name, "not a dated folder"))
                continue
            if age <= KEEP_REPLACED_DAYS:
                continue
            for d, dirs, files in os.walk(day, topdown=False):
                for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
                    p = os.path.join(d, n)
                    rel = os.path.relpath(p, root)
                    st = os.lstat(p)
                    if not stat.S_ISREG(st.st_mode) or not in_root(os.path.realpath(p), day):
                        skipped.append((rel, "not a regular file"))
                        continue
                    if not dry:
                        os.unlink(p)
                        log(f"library.purge-replaced {rel} ({st.st_size} B, {st.st_nlink} links)")
                    purged += 1
                    nbytes += st.st_size
                if not dry and not os.path.islink(d) and not os.listdir(d):
                    os.rmdir(d)
    return {"dryRun": dry, "purged": purged, "bytes": nbytes, "keepDays": KEEP_REPLACED_DAYS, "skipped": skipped[:20]}


# ---- move between root folders (e.g. Kids <-> Regular) ----------------------

MOVE_WAIT = 100  # s; Radarr/Sonarr move files in a background command after the PUT


class Mover:
    def __init__(self, radarr, sonarr, plex, lock):
        self.radarr, self.sonarr, self.plex, self.lock = radarr, sonarr, plex, lock


def arr_move(m, arr, kind, idkey, args):
    """Point a movie/series at another configured root folder with moveFiles=true (what the user
    did by hand for 'I Swear (2025)'), wait for the folder to land, then Plex-scan old and new."""
    iid = positive_int(args, "id")
    root = args.get("root")
    if not isinstance(root, str) or not root.startswith("/"):
        raise OpError("root must be an absolute path")
    roots = sorted(os.path.normpath(str(r.get("path", ""))) for r in arr.get("rootfolder") or [])
    root = os.path.normpath(root)
    if root not in roots:
        raise OpError(f"root must be one of {arr.name}'s root folders: {roots}")
    obj = arr.get(f"{kind}/{iid}") or {}
    cur = os.path.normpath(str(obj.get("path") or "/"))
    new = os.path.join(root, os.path.basename(cur))
    for p in (cur, new):
        if not in_root(os.path.realpath(p), os.path.realpath(LIBRARY)) or p == LIBRARY:
            raise OpError(f"{p} is not under {LIBRARY}")
    if os.path.dirname(cur) == root:
        raise OpError(f"{kind} {iid} is already in {root}")
    if os.path.lexists(new):
        raise OpError(f"{new} already exists")
    queued = [r for r in (arr.get("queue", pageSize=500).get("records") or []) if r.get(idkey) == iid]
    if queued:
        raise OpError(f"{kind} {iid} has {len(queued)} queue item(s); move it once they are imported or removed")
    langrepack_busy(os.path.realpath(cur))
    had_files = os.path.isdir(cur)
    with m.lock:  # not during a library.swap
        obj["path"], obj["rootFolderPath"] = new, root
        arr.request(f"{kind}/{iid}", obj, {"moveFiles": "true"}, method="PUT")
        moved, deadline = not had_files, time.time() + MOVE_WAIT
        while not moved and time.time() < deadline:
            time.sleep(2)
            moved = os.path.isdir(new) and not os.path.lexists(cur)
    scans = []
    if moved and had_files:
        for p in (cur, new):
            try:
                scans.append(op_plex_scan(m.plex, {"path": p}))
            except OpError as e:
                scans.append({"path": p, "error": str(e)})
    log(f"{arr.name}.move {kind} {iid}: {cur} -> {new} ({'moved' if moved else 'still moving after %d s' % MOVE_WAIT})")
    return {"id": iid, "title": obj.get("title"), "from": cur, "to": new, "moved": moved, "plex": scans,
            **({} if moved else {"note": "Radarr/Sonarr is still moving files; run plex.scan on both folders later"})}


def op_radarr_move(m, args):
    return arr_move(m, m.radarr, "movie", "movieId", args)


def op_sonarr_move(m, args):
    return arr_move(m, m.sonarr, "series", "seriesId", args)


def op_library_rename(m, args):
    """Rename/move a file or folder that Radarr/Sonarr don't manage, within the library (e.g. to Plex's
    'Show (Year)/Season 01/Show - S01E01.ext' naming). Never overwrites; parent folders are created."""
    lib = os.path.realpath(LIBRARY)
    old = os.path.normpath(under(args.get("old"), (LIBRARY,), "old"))
    new = os.path.normpath(under(args.get("new"), (LIBRARY,), "new"))
    if os.path.islink(old) or not os.path.exists(old):
        raise OpError("old must exist and not be a symlink")
    parent = os.path.dirname(new)
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    if os.path.realpath(old) != old or os.path.realpath(parent) != parent:
        raise OpError("paths must not go through symlinks")
    if os.path.lexists(new):
        raise OpError(f"{new} already exists")
    if in_root(new, old):
        raise OpError("new must not be inside old")
    roots = {os.path.normpath(str(r.get("path", ""))) for arr in (m.radarr, m.sonarr) for r in arr.get("rootfolder") or []}
    if old in roots or old == lib:
        raise OpError("old must not be a root folder")
    into = None
    if args.get("series"):  # a loose episode file into this Sonarr series' folder; Sonarr rescans and takes it
        into = os.path.normpath(str(m.sonarr.get(f"series/{positive_int(args, 'series')}").get("path") or ""))
        if not os.path.isfile(old) or not in_root(new, into) or new == into:
            raise OpError(f"--series: old must be a file and new inside {into}")
    managed = [str(x.get("path") or "") for x in m.radarr.get("movie") or []] + \
              [str(x.get("path") or "") for x in m.sonarr.get("series") or []]
    for p in (os.path.normpath(x) for x in managed if x):
        if in_root(old, p) or in_root(p, old) or (in_root(new, p) and p != into):
            raise OpError(f"{p} is managed by Radarr/Sonarr: use radarr.move / sonarr.move / sonarr.rename")
    with m.lock:  # not during a library.swap
        try:
            os.makedirs(os.path.dirname(new), exist_ok=True)
            os.rename(old, new)
            if into and os.path.dirname(old) not in roots and not os.listdir(os.path.dirname(old)):
                os.rmdir(os.path.dirname(old))  # the loose episode's own folder, now empty
        except OSError as e:
            raise OpError(f"rename failed: {e.strerror}")
    scans = []
    gone = os.path.dirname(old)
    for p in dict.fromkeys((gone if os.path.isdir(gone) else os.path.dirname(gone), os.path.dirname(new))):
        try:
            scans.append(op_plex_scan(m.plex, {"path": p}))
        except OpError as e:
            scans.append({"path": p, "error": str(e)})
    if into:
        scans.append(command_view(m.sonarr.post("command", {"name": "RescanSeries", "seriesId": positive_int(args, "series")})))
    log(f"library.rename {old} -> {new}")
    return {"old": old, "new": new, "plex": scans}


# op -> (upstream attribute on the server, handler)
# ---- episode file fixes (Avatar: mislabelled and joined episodes) --------------------------

JOBS = REPACK + "/jobs"  # langrepack's queue; top-level *.json only ("path", "state" are stable, per langrepack)
JOB_ACTIVE = {"donor_download", "base_download", "ready", "retag", "merging", "verified", "swapped"}
STAGING = REPACK + "/.arr-staging"
IMPORT_WAIT = 90  # s; a hardlink ManualImport finishes in seconds


def langrepack_busy(path):
    """Refuse while an active langrepack job holds this library file, or one in this folder. For a file its swap would
    refuse anyway (--expect-inode/--expect-mtime), so there this only spares a wasted merge."""
    try:
        names = [n for n in os.listdir(JOBS) if n.endswith(".json")]
    except OSError:
        return
    for n in names:
        try:
            with open(os.path.join(JOBS, n)) as f:
                job = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(job, dict) and job.get("state") in JOB_ACTIVE and \
                in_root(os.path.realpath(str(job.get("path") or "/")), path):
            raise OpError(f"langrepack job {n[:-5]} is {job['state']} on {job['path']}; wait or ask langrepack")


def wait_command(arr, cid):
    deadline = time.time() + IMPORT_WAIT
    while True:
        c = arr.get(f"command/{cid}")
        if c.get("status") in ("completed", "failed", "aborted", "cancelled") or time.time() > deadline:
            return c
        time.sleep(1)


def op_sonarr_reassign(m, args):
    """Re-import an existing library episode file as other episode(s) of its series (a mislabelled file).
    Order: hardlink the file into staging and into .replaced/<date>/ (kept a week), import the staged
    link as the given episodes, and only then drop the old episode-file record (Sonarr deletes the old
    name). If the import fails, the library is unchanged."""
    sonarr = m.sonarr
    sid = positive_int(args, "series")
    old, ost = real_file(args.get("file"), LIBRARY, "file")
    spath = os.path.realpath(str(sonarr.get(f"series/{sid}").get("path") or "/"))
    if not in_root(old, spath) or old == spath:
        raise OpError(f"file must be inside series {sid}'s folder {spath}")
    ef = next((f for f in sonarr.get("episodefile", seriesId=sid) or []
               if os.path.realpath(str(f.get("path") or "/")) == old), None)
    if not ef:
        raise OpError(f"file is not an episode file of series {sid} in Sonarr (see sonarr.episodes)")
    specs = args.get("episodes")
    ids = episode_ids(sonarr, sid, specs)
    eps = {e["id"]: e for e in sonarr.get("episode", seriesId=sid)}
    seasons = {eps[i].get("seasonNumber") for i in ids}
    if len(seasons) != 1:
        raise OpError("episodes must all be in one season")
    taken = [f"S{eps[i]['seasonNumber']:02d}E{eps[i]['episodeNumber']:02d}" for i in ids
             if eps[i].get("episodeFileId") not in (0, None, ef["id"])]
    if taken:
        raise OpError(f"{', '.join(taken)} already has a file; that file has to go first")
    if set(ids) == {i for i, e in eps.items() if e.get("episodeFileId") == ef["id"]}:
        raise OpError("file is already exactly those episodes")
    langrepack_busy(old)
    season = seasons.pop()
    spec = f"S{season:02d}" + "".join(f"E{eps[i]['episodeNumber']:02d}" for i in sorted(ids, key=lambda i: eps[i]["episodeNumber"]))
    with m.lock:  # not during a library.swap
        stage = os.path.join(STAGING, secrets.token_hex(4))
        staged = os.path.join(stage, os.path.basename(old))
        backup = backup_slot(os.path.join(REPLACED, time.strftime("%Y-%m-%d"), os.path.relpath(old, LIBRARY)))
        try:
            os.makedirs(stage)
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            os.link(old, staged)
            os.link(old, backup)
        except OSError as e:
            raise OpError(f"reassign failed, library unchanged: {e.strerror}")
        cmd = op_sonarr_manual_import(sonarr, {"series": sid, "folder": stage, "files": [f"{staged}={spec}"]})
        done = wait_command(sonarr, cmd["id"])
        now = {e["id"]: e for e in sonarr.get("episode", seriesId=sid)}
        if done.get("status") != "completed" or any(now[i].get("episodeFileId") in (0, None, ef["id"]) for i in ids):
            os.unlink(backup)  # library unchanged: no backup needed
            raise OpError(f"Sonarr import {cmd['id']} {done.get('status')}: library unchanged; staged link left at {staged}")
        if any(e.get("episodeFileId") == ef["id"] for e in now.values()):
            sonarr.delete(f"episodefile/{ef['id']}")  # the old name; the data lives on under the new one
        try:
            os.unlink(staged)
            os.rmdir(stage)
        except OSError:
            pass
    new = sorted({str(f.get("path")) for f in sonarr.get("episodefile", seriesId=sid) or []
                  if f.get("id") in {now[i].get("episodeFileId") for i in ids}})
    scans = []
    for p in dict.fromkeys(os.path.dirname(x) for x in [old] + new):
        try:
            scans.append(op_plex_scan(m.plex, {"path": p}))
        except OpError as e:
            scans.append({"path": p, "error": str(e)})
    log(f"sonarr.reassign series {sid}: {old} (ino {ost.st_ino}) -> {spec} as {new}; old name kept at {backup}")
    return {"series": sid, "episodes": spec, "old": {"path": old, "keptAt": backup}, "new": new, "plex": scans}


def op_sonarr_replace(m, args):
    """Put prepared parts (files under repack/, e.g. a joined double episode cut by mkvmerge --split)
    in place of one library episode file: old kept in .replaced/<date>/ (a week), each part imported
    (ManualImport, copy = hardlink) as its episode(s), then the old record dropped if Sonarr has not
    already. One season; parts must cover every episode the old file had, and no part may land on an
    episode that holds another file."""
    sonarr = m.sonarr
    sid = positive_int(args, "series")
    old, ost = real_file(args.get("old"), LIBRARY, "old")
    spath = os.path.realpath(str(sonarr.get(f"series/{sid}").get("path") or "/"))
    if not in_root(old, spath) or old == spath:
        raise OpError(f"old must be inside series {sid}'s folder {spath}")
    ef = next((f for f in sonarr.get("episodefile", seriesId=sid) or []
               if os.path.realpath(str(f.get("path") or "/")) == old), None)
    if not ef:
        raise OpError(f"old is not an episode file of series {sid} in Sonarr (see sonarr.episodes)")
    raw = args.get("parts")
    if not isinstance(raw, list) or not raw:
        raise OpError("give at least one part: PATH=S02E12")
    eps = {e["id"]: e for e in sonarr.get("episode", seriesId=sid)}
    parts, used = [], set()
    for spec in raw:
        path, _, ep = str(spec).rpartition("=")
        if not path:
            raise OpError(f"part {spec!r}: use PATH=S02E12[E13]")
        rp, pst = real_file(path, REPACK, "part")
        if in_root(rp, REPLACED) or in_root(rp, STAGING):
            raise OpError("a part must not be under .replaced or .arr-staging")
        if pst.st_dev != ost.st_dev:
            raise OpError("part is on another filesystem than the library")
        ids = episode_ids(sonarr, sid, [ep])
        if used & set(ids):
            raise OpError(f"{ep}: an episode is given to two parts")
        used |= set(ids)
        parts.append((rp, ep.upper(), ids))
    if len({eps[i].get("seasonNumber") for i in used}) != 1:
        raise OpError("parts must all be in one season")
    had = {i for i, e in eps.items() if e.get("episodeFileId") == ef["id"]}
    lost = had - used
    if lost:
        names = ", ".join(sorted(f"S{eps[i]['seasonNumber']:02d}E{eps[i]['episodeNumber']:02d}" for i in lost))
        raise OpError(f"parts leave {names} without a file; include it")
    taken = sorted(f"S{eps[i]['seasonNumber']:02d}E{eps[i]['episodeNumber']:02d}" for i in used
                   if eps[i].get("episodeFileId") not in (0, None, ef["id"]))
    if taken:
        raise OpError(f"{', '.join(taken)} already has another file; that file has to go first")
    if len({p[0] for p in parts}) != len(parts) or old in {p[0] for p in parts}:
        raise OpError("parts must be distinct files, not old itself")
    langrepack_busy(old)
    with m.lock:  # not during a library.swap
        stage = os.path.join(STAGING, secrets.token_hex(4))
        backup = backup_slot(os.path.join(REPLACED, time.strftime("%Y-%m-%d"), os.path.relpath(old, LIBRARY)))
        try:
            os.makedirs(stage)
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            staged = []
            for n, (rp, ep, ids) in enumerate(parts):
                st = os.path.join(stage, f"{n}-{os.path.basename(rp)}")
                os.link(rp, st)
                staged.append(f"{st}={ep}")
            os.link(old, backup)
        except OSError as e:
            raise OpError(f"replace failed, library unchanged: {e.strerror}")
        cmd = op_sonarr_manual_import(sonarr, {"series": sid, "folder": stage, "files": staged})
        done = wait_command(sonarr, cmd["id"])
        now = {e["id"]: e for e in sonarr.get("episode", seriesId=sid)}
        missing = [i for i in used if now[i].get("episodeFileId") in (0, None, ef["id"])]
        if done.get("status") != "completed" or missing:
            if not missing or len(missing) < len(used):  # partly imported: keep the backup, say what landed
                raise OpError(f"Sonarr import {cmd['id']} {done.get('status')}: only some parts landed; "
                              f"old kept at {backup}, staged links at {stage}; check sonarr.episodes")
            os.unlink(backup)
            raise OpError(f"Sonarr import {cmd['id']} {done.get('status')}: library unchanged; staged links left at {stage}")
        if any(e.get("episodeFileId") == ef["id"] for e in now.values()):
            sonarr.delete(f"episodefile/{ef['id']}")
        for x in staged:
            try:
                os.unlink(x.rpartition("=")[0])
            except OSError:
                pass
        try:
            os.rmdir(stage)
        except OSError:
            pass
    fids = {now[i].get("episodeFileId") for i in used}
    new = sorted(str(f.get("path")) for f in sonarr.get("episodefile", seriesId=sid) or [] if f.get("id") in fids)
    scans = []
    for p in dict.fromkeys(os.path.dirname(x) for x in [old] + new):
        try:
            scans.append(op_plex_scan(m.plex, {"path": p}))
        except OpError as e:
            scans.append({"path": p, "error": str(e)})
    log(f"sonarr.replace series {sid}: {old} (ino {ost.st_ino}) -> {len(parts)} part(s) "
        f"{', '.join(p[1] for p in parts)} as {new}; old kept at {backup}")
    return {"series": sid, "old": {"path": old, "keptAt": backup}, "new": new, "plex": scans}


EXTRA_KINDS = ("Behind The Scenes", "Deleted Scenes", "Featurettes", "Interviews", "Shorts", "Trailers")


def op_library_add_extra(m, args):
    """Copy a video from a download into <Radarr movie folder>/<kind>/: Plex shows it as an extra of the film,
    and Radarr's scan skips these folders. A copy: complete/ is another (read-only) mount here, so no hardlink."""
    src, _ = real_file(args.get("file"), TRANSMISSION_ROOT, "file")
    if os.path.splitext(src)[1].lower() not in VIDEO_EXT:
        raise OpError("file must be a video")
    kind = args.get("kind")
    if kind not in EXTRA_KINDS:
        raise OpError(f"unknown kind {kind!r}; known: {', '.join(EXTRA_KINDS)}")
    movie = under(m.radarr.get(f"movie/{positive_int(args, 'movie')}").get("path"), (LIBRARY,), "movie folder")
    if not os.path.isdir(movie):
        raise OpError(f"no such folder: {movie}")
    d = os.path.join(movie, kind)
    dst, tmp = os.path.join(d, os.path.basename(src)), os.path.join(d, f".arr-extra-{secrets.token_hex(4)}.tmp")
    if os.path.lexists(dst):
        raise OpError(f"already exists: {dst}")
    try:
        os.makedirs(d, exist_ok=True)
        shutil.copyfile(src, tmp)
        os.link(tmp, dst)  # unlike rename, never overwrites
    except OSError as e:
        raise OpError(f"copy failed: {e.strerror}")
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    log(f"library.add-extra: {src} -> {dst}")
    return {"extra": dst, "plex": op_plex_scan(m.plex, {"path": movie})}


SUBTITLE_NAME = re.compile(r"\.([a-z]{2})((?:\.(?:sdh|forced))?)(\.(?:srt|ass|sup))$", re.IGNORECASE)
SUBTITLE_MAX = 64 * 1024 * 1024  # .sup (bitmap) tracks run to tens of MB; text subs are far smaller


def op_library_add_subtitle(m, args):
    """Copy a subtitle file next to a library video as <video stem>.<lang>[.sdh|.forced].<ext>, the name Plex
    reads as an external subtitle. lang/flag/ext come from the staged file's name (...<lang>[.sdh|.forced].<ext>).
    A copy (complete/ is a read-only mount here), never an overwrite, then a Plex scan of the folder."""
    video, _ = real_file(args.get("video"), LIBRARY, "video")
    if os.path.splitext(video)[1].lower() not in VIDEO_EXT:
        raise OpError("video must be a video file")
    src, sst = real_file(args.get("file"), TRANSMISSION_ROOT, "file")
    mt = SUBTITLE_NAME.search(os.path.basename(src))
    if not mt:
        raise OpError("file name must end in .<lang>[.sdh|.forced].<srt|ass|sup>, lang a 2-letter ISO 639-1 code")
    if sst.st_size > SUBTITLE_MAX:
        raise OpError(f"file is over {SUBTITLE_MAX // (1024 * 1024)} MB; not a subtitle?")
    d = os.path.dirname(video)
    dst = os.path.join(d, os.path.splitext(os.path.basename(video))[0] + "." + "".join(mt.groups()).lower())
    tmp = os.path.join(d, f".arr-sub-{secrets.token_hex(4)}.tmp")
    if os.path.lexists(dst):
        raise OpError(f"already exists: {dst}")
    try:
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o664)
        os.link(tmp, dst)  # unlike rename, never overwrites
    except OSError as e:
        raise OpError(f"copy failed: {e.strerror}")
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    log(f"library.add-subtitle: {src} -> {dst}")
    return {"subtitle": dst, "plex": op_plex_scan(m.plex, {"path": d})}


OPS = {
    "radarr.movie": ("radarr", op_radarr_movie),
    "radarr.lookup": ("radarr", op_radarr_lookup),
    "radarr.add-movie": ("radarr", op_radarr_add_movie),
    "radarr.search": ("radarr", op_radarr_search),
    "radarr.queue": ("radarr", op_radarr_queue),
    "radarr.queue.remove": ("radarr", op_queue_remove),
    "sonarr.queue.remove": ("sonarr", op_queue_remove),
    "transmission.list": ("transmission", op_transmission_list),
    "radarr.manual-import.scan": ("radarr", op_radarr_manual_import_scan),
    "radarr.manual-import": ("radarr", op_radarr_manual_import),
    "radarr.import-stuck": ("radarr", op_radarr_import_stuck),
    "radarr.rescan": ("radarr", op_radarr_rescan),
    "radarr.delete-movie": ("radarr", op_radarr_delete_movie),
    "radarr.command": ("radarr", op_radarr_command),
    "transmission.files": ("transmission", op_transmission_files),
    "plex.scan": ("plex", op_plex_scan),
    "plex.matches": ("plex", op_plex_matches),
    "plex.match": ("plex", op_plex_match),
    "prowlarr.search": ("prowlarr", op_prowlarr_search),
    "transmission.add": ("donors", op_transmission_add),
    "transmission.select": ("transmission", op_transmission_select),
    "transmission.unlimit": ("transmission", op_transmission_unlimit),
    "transmission.nudge": ("transmission", op_transmission_nudge),
    "transmission.remove": ("seeding", op_transmission_remove),
    "transmission.retire": ("seeding", op_transmission_retire),
    "library.swap": ("library", op_library_swap),
    "radarr.move": ("mover", op_radarr_move),
    "sonarr.move": ("mover", op_sonarr_move),
    "library.rename": ("mover", op_library_rename),
    "library.add-extra": ("mover", op_library_add_extra),
    "library.add-subtitle": ("mover", op_library_add_subtitle),
    "library.purge-replaced": ("library", op_library_purge_replaced),
    "sonarr.series": ("sonarr", op_sonarr_series),
    "sonarr.lookup": ("sonarr", op_sonarr_lookup),
    "sonarr.add-series": ("sonarr", op_sonarr_add_series),
    "sonarr.episodes": ("sonarr", op_sonarr_episodes),
    "sonarr.episodes.monitor": ("sonarr", op_sonarr_episodes_monitor),
    "sonarr.episodes.search": ("sonarr", op_sonarr_episodes_search),
    "sonarr.season.search": ("sonarr", op_sonarr_season_search),
    "sonarr.series.monitor": ("sonarr", op_sonarr_series_monitor),
    "sonarr.remove-series": ("sonarr", op_sonarr_remove_series),
    "sonarr.queue": ("sonarr", op_sonarr_queue),
    "sonarr.manual-import.scan": ("sonarr", op_sonarr_manual_import_scan),
    "sonarr.manual-import": ("sonarr", op_sonarr_manual_import),
    "sonarr.rescan": ("sonarr", op_sonarr_rescan),
    "sonarr.rename": ("sonarr", op_sonarr_rename),
    "sonarr.reassign": ("mover", op_sonarr_reassign),
    "sonarr.replace": ("mover", op_sonarr_replace),
    "sonarr.command": ("sonarr", op_sonarr_command),
}


# ---- daemon ---------------------------------------------------------------


def peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


# Users not listed here may call every op. langrepack parses downloaded files: only what langrepack.py calls.
USER_OPS = {"langrepack": {"library.swap", "library.purge-replaced", "plex.scan", "prowlarr.search", "transmission.add",
                           "transmission.files", "transmission.list", "transmission.nudge", "transmission.remove",
                           "transmission.select", "transmission.unlimit"}}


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
            if op not in self.server.allowed[uid]:
                raise OpError("op not allowed for this user")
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
    allowed = {pwd.getpwnam(u).pw_uid: USER_OPS.get(u, OPS) for u in os.environ["ARR_TOOLS_USERS"].split()}
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o666)  # the SO_PEERCRED allowlist is the gate
    srv.allowed = allowed
    srv.radarr = Arr("radarr", os.environ["RADARR_URL"], key)
    srv.sonarr = Arr("sonarr", os.environ["SONARR_URL"], credential("sonarr-apikey"))
    srv.transmission = Transmission(os.environ["TRANSMISSION_URL"], credential("transmission-username"),
                                    credential("transmission-password"))
    srv.plex = Plex(os.environ["PLEX_URL"], credential("plex-token"))
    srv.prowlarr = Prowlarr(os.environ["PROWLARR_URL"], credential("prowlarr-apikey"))
    srv.donors = Donors(srv.prowlarr, srv.transmission)
    srv.library = threading.Lock()
    srv.seeding = Seeding(srv.transmission, srv.radarr, srv.sonarr)
    srv.mover = Mover(srv.radarr, srv.sonarr, srv.plex, srv.library)
    log(f"listening on {SOCK}, allowed uids {sorted(allowed)}")
    srv.serve_forever()


# ---- client ---------------------------------------------------------------


def call(op, args):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(150)  # longest daemon op: prowlarr.search (120 s)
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
    p = argparse.ArgumentParser(prog="arr-tools", description="Allowlisted Radarr/Sonarr/Transmission/Plex/Prowlarr calls (no keys needed).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the daemon (systemd only)")
    m = sub.add_parser("radarr.movie", help="Radarr movie by TMDB id or Radarr id")
    g = m.add_mutually_exclusive_group(required=True)
    g.add_argument("--tmdb", type=int)
    g.add_argument("--id", type=int, help="Radarr's movie id (movieId in radarr.queue)")
    m = sub.add_parser("radarr.lookup", help="search TMDB through Radarr: title, year, tmdbId, inRadarr")
    m.add_argument("--term", required=True)
    m = sub.add_parser("radarr.add-movie", help="add a movie by TMDB id (monitored, no search)")
    m.add_argument("--tmdb", type=int, required=True)
    m.add_argument("--profile", required=True, help="quality profile name (an error lists them)")
    m.add_argument("--root", required=True, help="Radarr root folder (an error lists them)")
    m = sub.add_parser("radarr.search", help="Radarr searches and grabs one movie (command id)")
    m.add_argument("--movie", type=int, required=True, help="Radarr's movie id")
    sub.add_parser("radarr.queue", help="Radarr download queue")
    for arr in ("radarr", "sonarr"):
        s = sub.add_parser(f"{arr}.queue.remove", help=f"drop items from {arr}'s queue; the torrent and its data stay, no blocklist")
        s.add_argument("--id", dest="ids", type=int, action="append", required=True, help=f"queue id from {arr}.queue (repeatable)")
    t = sub.add_parser("transmission.list", help="Transmission torrents (no tracker data)")
    t.add_argument("--name", help="case-insensitive substring of the torrent name")
    s = sub.add_parser("radarr.manual-import.scan", help="what Radarr would import from a download folder")
    s.add_argument("--folder", required=True, help="under /srv/media/Transmission/{complete,repack}")
    s = sub.add_parser("radarr.manual-import", help="import files (hardlink) into a Radarr movie")
    s.add_argument("--movie", type=int, required=True)
    s.add_argument("--folder", required=True, help="folder Radarr scans (as in manual-import.scan)")
    s.add_argument("--file", dest="files", action="append", required=True, help="file path from the scan (repeatable)")
    s = sub.add_parser("radarr.import-stuck", help="import finished grabs whose file name Radarr cannot parse")
    s.add_argument("--dry-run", dest="dry_run", action="store_true", default=None, help="only show what it would import")
    s = sub.add_parser("radarr.rescan", help="rescan one movie's folder")
    s.add_argument("--movie", type=int, required=True)
    s = sub.add_parser("radarr.delete-movie", help="delete a movie from Radarr together with its files")
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--title", required=True, help="the movie's exact Radarr title, as a check")
    s = sub.add_parser("radarr.command", help="status of a Radarr command (from import/rescan)")
    s.add_argument("--id", type=int, required=True)
    s = sub.add_parser("transmission.files", help="files of one torrent: progress and wanted flag")
    s.add_argument("--id", type=int, required=True)
    s = sub.add_parser("plex.scan", help="Plex partial scan of one directory")
    s.add_argument("--path", required=True, help="under /srv/media/Media")
    for name, desc in (("plex.matches", "a movie file's current Plex match and candidates for a title"),
                       ("plex.match", "Fix Match: set a movie file's Plex match to a candidate guid")):
        s = sub.add_parser(name, help=desc)
        s.add_argument("--file", required=True, help="movie file under /srv/media/Media")
        s.add_argument("--title", required=True, help="search title, or tmdb-<id> / imdb-tt<id>")
        s.add_argument("--year", type=int)
        if name == "plex.match":
            s.add_argument("--guid", required=True, help="a candidate guid from plex.matches")
    s = sub.add_parser("prowlarr.search", help="search indexers; results carry handles, never URLs")
    s.add_argument("--query", required=True)
    s.add_argument("--indexer", dest="indexers", action="append", help="indexer name (repeatable), e.g. RuTracker")
    s.add_argument("--category", dest="categories", type=int, action="append", help="Newznab category id (repeatable)")
    s = sub.add_parser("transmission.add", help=f"add a search result to {REPACK}, started at {DONOR_KBPS} KB/s")
    s.add_argument("--release", required=True, help="handle from prowlarr.search")
    s = sub.add_parser("transmission.select", help="choose files of a repack/ torrent (indexes from transmission.files)")
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--wanted", type=lambda v: [int(i) for i in v.split(",")], help="e.g. 1,2")
    s.add_argument("--unwanted", type=lambda v: [int(i) for i in v.split(",")], help="e.g. 0")
    s = sub.add_parser("transmission.unlimit", help="lift the download limit of a repack/ torrent")
    s.add_argument("--id", type=int, required=True)
    s = sub.add_parser("transmission.nudge", help="stop, start and reannounce a stuck repack/ torrent")
    s.add_argument("--id", type=int, required=True)
    s = sub.add_parser("transmission.remove", help="remove a torrent AND its data (none of its files may be hardlinked)")
    s.add_argument("--id", type=int, required=True)
    s = sub.add_parser("transmission.retire", help="remove a torrent whose videos the library keeps: RuTracker at once, baravik after 90 days")
    s.add_argument("--id", type=int, required=True)
    s.add_argument("--dry-run", dest="dry_run", action="store_true", default=None, help="only check")
    s.add_argument("--drop-unused", dest="drop_unused", action="store_true", default=None,
                   help="RuTracker: also delete the torrent's videos the library doesn't use (it must keep at least one)")
    s = sub.add_parser("library.swap", help="put a repacked file from repack/ in place of a library file")
    s.add_argument("--old", required=True, help="file under /srv/media/Media")
    s.add_argument("--new", required=True, help="file under /srv/media/Transmission/repack (chmod 664)")
    s.add_argument("--expect-inode", dest="expect_inode", type=int, required=True, help="old's inode at probe time")
    s.add_argument("--expect-mtime", dest="expect_mtime", type=int, required=True, help="old's mtime (s) at probe time")
    for name, what in (("radarr.move", "movie"), ("sonarr.move", "series")):
        s = sub.add_parser(name, help=f"move a {what} to another root folder (files too), then Plex-scan both")
        s.add_argument("--id", type=int, required=True, help=f"{name.split('.')[0].capitalize()} {what} id")
        s.add_argument("--root", required=True, help="one of its root folders, e.g. /srv/media/Media/Movies/Regular")
    s = sub.add_parser("library.rename", help="rename/move a file or folder Radarr/Sonarr don't manage, then Plex-scan")
    s.add_argument("--old", required=True, help="under /srv/media/Media")
    s.add_argument("--new", required=True, help="under /srv/media/Media; must not exist (parents are created)")
    s.add_argument("--series", type=int, help="Sonarr series id: new may be inside its folder (an episode file); Sonarr rescans")
    s = sub.add_parser("library.add-extra", help="copy a downloaded video into a movie's folder as a Plex extra")
    s.add_argument("--movie", type=int, required=True, help="Radarr's movie id")
    s.add_argument("--file", required=True, help="video under /srv/media/Transmission")
    s.add_argument("--kind", required=True, choices=EXTRA_KINDS)
    s = sub.add_parser("library.add-subtitle", help="copy a subtitle file next to a library video (Plex external sub)")
    s.add_argument("--video", required=True, help="the film/episode video under /srv/media/Media")
    s.add_argument("--file", required=True, help="under /srv/media/Transmission, named ...<lang>[.sdh|.forced].<srt|ass|sup>")
    s = sub.add_parser("library.purge-replaced", help="delete repack/.replaced/<date>/ older than 7 days")
    s.add_argument("--dry-run", dest="dry_run", action="store_true", default=None, help="only report")
    s = sub.add_parser("sonarr.series", help="series already in Sonarr")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--tvdb", type=int)
    g.add_argument("--title", help="case-insensitive substring")
    s = sub.add_parser("sonarr.lookup", help="search TVDB through Sonarr (tvdb id for add-series)")
    s.add_argument("--term", required=True)
    s = sub.add_parser("sonarr.add-series", help="add a series (monitored, season folders, no search)")
    s.add_argument("--tvdb", type=int, required=True)
    s.add_argument("--profile", required=True, help="quality profile name (an error lists them)")
    s.add_argument("--root", required=True, help="Sonarr root folder (an error lists them)")
    s.add_argument("--monitor", choices=["all", "none"], help="episodes to monitor (default all); none = pick later")
    s = sub.add_parser("sonarr.episodes", help="episodes of one series: id, season/number, hasFile")
    s.add_argument("--series", type=int, required=True)
    s = sub.add_parser("sonarr.episodes.monitor", help="monitor or unmonitor given episodes of one series")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--episode", dest="episodes", action="append", required=True, help="S01E02[E03] (repeatable)")
    s.add_argument("--monitored", required=True, choices=["true", "false"])
    s = sub.add_parser("sonarr.episodes.search", help="Sonarr searches and grabs the given episodes (command id)")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--episode", dest="episodes", action="append", required=True, help="S01E02[E03] (repeatable)")
    s = sub.add_parser("sonarr.season.search", help="Sonarr searches one whole season (season packs too) and grabs (command id)")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--season", type=int, required=True)
    s = sub.add_parser("sonarr.series.monitor", help="series-level monitored flag (episodes untouched)")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--monitored", required=True, choices=["true", "false"])
    s = sub.add_parser("sonarr.reassign", help="re-import a library episode file as other episode(s) (mislabel fix)")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--file", required=True, help="the library episode file")
    s.add_argument("--episode", dest="episodes", action="append", required=True, help="S02E14 (repeatable, one season)")
    s = sub.add_parser("sonarr.replace", help="put prepared parts (repack/) in place of one library episode file")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--old", required=True, help="the library episode file to replace")
    s.add_argument("--part", dest="parts", action="append", required=True, help="PATH=S02E12[E13] (repeatable)")
    s = sub.add_parser("sonarr.remove-series", help="drop a series from Sonarr; files stay on disk")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--title", required=True, help="the series' exact Sonarr title, as a check")
    sub.add_parser("sonarr.queue", help="Sonarr download queue")
    s = sub.add_parser("sonarr.manual-import.scan", help="what Sonarr would import from a download folder")
    s.add_argument("--folder", required=True, help="under /srv/media/Transmission/{complete,repack}")
    s = sub.add_parser("sonarr.manual-import", help="import files (hardlink) into a Sonarr series")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--folder", required=True, help="folder Sonarr scans (as in manual-import.scan)")
    s.add_argument("--file", dest="files", action="append", required=True,
                   help="PATH (Sonarr's own match) or PATH=S01E02[E03] (repeatable)")
    s = sub.add_parser("sonarr.rescan", help="rescan one series' folder")
    s.add_argument("--series", type=int, required=True)
    s = sub.add_parser("sonarr.rename", help="rename one series' files to Sonarr's naming format")
    s.add_argument("--series", type=int, required=True)
    s.add_argument("--dry-run", dest="dry_run", action="store_true", default=None, help="only show old -> new paths")
    s = sub.add_parser("sonarr.command", help="status of a Sonarr command (from import/rescan/rename)")
    s.add_argument("--id", type=int, required=True)
    a = p.parse_args()
    if a.cmd == "serve":
        serve()
        return 0
    args = {k: v for k, v in vars(a).items() if k != "cmd" and v is not None}
    return call(a.cmd, args)


if __name__ == "__main__":
    sys.exit(main())
