"""anibel: look up and fetch Belarusian dubs/subs from anibel.net (anime and cinema).

anibel.net has no documented API. This uses what its own player uses:
  - GraphQL at https://anibel.net/graphql (catalogue, episodes; no login)
  - POST https://api.anibel.stream/video (videoId -> HLS host/path, duration, subtitles)
  - the HLS master playlist on nN.anibel.stream (audio renditions, e.g. LANGUAGE="bel")
  - Google Drive files for older titles (resource 1): HEAD gives name and size
Any unexpected shape is an ApiChanged error (exit 3) naming what was expected, never a guess.
"""

import argparse
import concurrent.futures
import grp
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPHQL = "https://anibel.net/graphql"
VIDEO_API = "https://api.anibel.stream/video"
DRIVE_DOWNLOAD = "https://drive.usercontent.google.com/download?id={}&export=download&confirm=t"
UA = "anibel-cli/1"  # Cloudflare answers 403 to urllib's default User-Agent
TIMEOUT = 30
MEDIA_TYPES = ("anime", "cinema")
FILM_CONTENT_TYPES = {"film", "cinema", "movie"}
WORKERS = 6

HLS_URL = re.compile(r"^https://video\.anibel\.net/([0-9a-f-]{36})(?:[?#]|$)")
DRIVE_URL = re.compile(r"^https://drive\.google\.com/file/d/([A-Za-z0-9_-]{10,})(?:/|$)")
MEDIA_LINE = re.compile(r"^#EXT-X-MEDIA:(.*)$", re.M)
STREAM_LINE = re.compile(r"^#EXT-X-STREAM-INF:(.*)\n([^#\n].*)$", re.M)  # attributes, then the variant URI
ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


class ApiChanged(Exception):
    """anibel answered in a shape this tool does not know: fail loudly, don't guess."""


class NotFound(Exception):
    pass


# ---- http -----------------------------------------------------------------


def request(url, data=None, headers=None, method=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read(), r.headers
    except urllib.error.HTTPError as e:
        why = ""
        try:  # GraphQL puts the reason in the body: {"errors":[{"message":...}]}
            why = ": " + json.loads(e.read())["errors"][0]["message"][:300]
        except Exception:
            pass
        raise ApiChanged(f"{method or ('POST' if data else 'GET')} {url}: HTTP {e.code}{why}") from None
    except urllib.error.URLError as e:
        raise ApiChanged(f"{url}: unreachable ({e.reason})") from None


def gql(query, **variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    raw, _ = request(GRAPHQL, body, {"Content-Type": "application/json"})
    try:
        reply = json.loads(raw)
    except ValueError:
        raise ApiChanged(f"{GRAPHQL}: reply is not JSON") from None
    if not isinstance(reply, dict) or "data" not in reply:
        raise ApiChanged(f"{GRAPHQL}: no 'data' in reply: {str(reply)[:300]}")
    return reply


def need(obj, key, typ, where):
    """obj[key] must exist and be of typ; else the API changed."""
    if not isinstance(obj, dict) or key not in obj or not isinstance(obj[key], typ):
        got = type(obj.get(key)).__name__ if isinstance(obj, dict) and key in obj else "missing"
        raise ApiChanged(f"{where}: expected '{key}' as {typ}, got {got}")
    return obj[key]


# ---- catalogue ------------------------------------------------------------

MEDIA_FIELDS = "slug mediaType contentType year status title{be en ru alt}"


def kind_of(content_type, episodes=()):
    """anibel's contentType -> film/series. "cartoon" is both (Frozen, Arcane): a film when it has one episode."""
    ct = (content_type or "").lower()
    if ct == "cartoon":
        return "film" if len({e.get("episode") for e in episodes or () if isinstance(e, dict)}) == 1 else "series"
    return "film" if ct in FILM_CONTENT_TYPES else "series"


def search(query, limit):
    reply = gql(
        f"query($q:String!,$n:Int){{search(query:$q,limit:$n){{{MEDIA_FIELDS} episodes{{type episode}}}}}}",
        q=query, n=limit,
    )
    if reply.get("errors"):
        raise ApiChanged(f"search: {reply['errors'][0].get('message')}")
    hits = need(reply["data"], "search", list, "search")
    out = []
    for m in hits:
        if m.get("mediaType") not in MEDIA_TYPES:
            continue  # manga, games, books
        eps = need(m, "episodes", list, f"search {m.get('slug')}")
        out.append({
            "slug": need(m, "slug", str, "search"),
            "mediaType": m["mediaType"],
            "kind": kind_of(m.get("contentType"), eps),
            "contentType": m.get("contentType"),
            "year": m.get("year"),
            "title": m.get("title") or {},
            "dubEpisodes": len({e["episode"] for e in eps if e.get("type") == "dub"}),
            "subEpisodes": len({e["episode"] for e in eps if e.get("type") == "sub"}),
        })
    return out


def media(slug):
    """The title and its raw episode list. The API wants the right mediaType, so try each."""
    q = f"query($s:String!,$t:MediaTypes!){{media(slug:$s,mediaType:$t){{{MEDIA_FIELDS} episodes{{type episode endEpisode title url resource}}}}}}"
    for t in MEDIA_TYPES:
        reply = gql(q, s=slug, t=t)
        m = reply["data"].get("media")
        if m:
            return m
        errs = reply.get("errors") or []
        # A wrong slug/type answers with this server-side null dereference; anything else is new.
        if errs and not all("Cannot read properties of null" in (e.get("message") or "") for e in errs):
            raise ApiChanged(f"media {slug}: {errs[0].get('message')}")
    raise NotFound(f"no anime or cinema with slug {slug!r} (slugs are case-sensitive; try `anibel search`)")


def source_of(ep, slug):
    """One episode entry -> {type, host, id}. host: hls (anibel player) or drive."""
    where = f"{slug} episode entry"
    url = need(ep, "url", str, where)
    res = need(ep, "resource", int, where)
    m = HLS_URL.match(url)
    if m:  # anibel player; some films (Suzume) carry resource 1 here, not 2
        return {"type": ep["type"], "host": "hls", "id": m.group(1)}
    m = DRIVE_URL.match(url)
    if res == 1 and m:
        return {"type": ep["type"], "host": "drive", "id": m.group(1)}
    return {"type": ep["type"], "host": f"unknown(resource={res})", "id": None, "url": url}


def parse_episodes(spec):
    """'1-3,5' -> set of floats; None = all."""
    if not spec:
        return None
    out = set()
    for part in spec.split(","):
        a, _, b = part.strip().partition("-")
        try:
            lo, hi = float(a), float(b or a)
        except ValueError:
            raise SystemExit(f"bad --episodes {spec!r}: use e.g. 1-3,5") from None
        n = lo
        while n <= hi:
            out.add(n)
            n += 1
    return out


# ---- per-source details ---------------------------------------------------


def hls_details(video_id):
    raw, _ = request(VIDEO_API, urllib.parse.urlencode({"videoId": video_id}).encode(),
                     {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        v = json.loads(raw)
    except ValueError:
        raise ApiChanged(f"{VIDEO_API} {video_id}: reply is not JSON") from None
    where = f"{VIDEO_API} {video_id}"
    host = need(v, "host", str, where)
    hls = need(v, "hls", str, where)
    if not re.match(r"^https://[a-z0-9.-]+\.anibel\.stream$", host) or not hls.startswith("/"):
        raise ApiChanged(f"{where}: unexpected host/hls {host!r} {hls!r}")
    meta = need(v, "meta", dict, where)
    # Only absolute URLs: some entries have a bare "/subtitles/<id>/....ass" that exists on no host (anibel.net
    # answers it with its web page); a fetch would fail on it.
    subs = [s.get("path") for s in (v.get("subtitles") or []) if isinstance(s, dict) and str(s.get("path") or "").startswith("https://")]
    master_url = host + hls
    master = request(master_url)[0].decode("utf-8", "replace")
    if not master.startswith("#EXTM3U"):
        raise ApiChanged(f"{master_url}: not an HLS playlist")
    audio, video = [], []
    for line in MEDIA_LINE.findall(master):
        a = {k: val.strip('"') for k, val in ATTR.findall(line)}
        if a.get("TYPE") == "AUDIO":
            audio.append({"language": a.get("LANGUAGE"), "name": a.get("NAME"), "uri": a.get("URI")})
    for line, uri in STREAM_LINE.findall(master):
        a = {k: val.strip('"') for k, val in ATTR.findall(line)}
        if re.match(r"^\d+x\d+$", a.get("RESOLUTION", "")):
            video.append((int(a["RESOLUTION"].split("x")[1]), a["RESOLUTION"], uri.strip(), int(a.get("AVERAGE-BANDWIDTH") or 0)))
    if not audio or not video:
        raise ApiChanged(f"{master_url}: no audio renditions or video streams found")
    return {
        "duration": meta.get("duraction"),  # sic, the API's spelling
        "sourceName": v.get("title"),
        "master": master_url,
        "audio": [a["language"] for a in audio],
        "renditions": audio,
        "video": max(video)[1],
        "videoUri": max(video)[2],
        "bandwidth": max(video)[3] or None,  # average bits/s of the best variant with one audio track
        "subtitles": subs,
    }


def drive_details(file_id):
    _, h = request(DRIVE_DOWNLOAD.format(file_id), method="HEAD")
    disp = h.get("Content-Disposition") or ""
    m = re.search(r'filename="([^"]*)"', disp)
    if not m or not h.get("Content-Length"):
        raise ApiChanged(f"Drive {file_id}: no file name/size (not public any more, or Drive changed)")
    return {
        "duration": None,  # needs the media itself; known after fetch
        "sourceName": m.group(1),
        "size": int(h["Content-Length"]),
        "audio": None,  # usually one untagged Belarusian track; known after fetch
        "subtitles": [],
    }


def details(src):
    if src["host"] == "hls":
        return hls_details(src["id"])
    if src["host"] == "drive":
        return drive_details(src["id"])
    return {}


def show(slug, episodes=None):
    m = media(slug)
    raw = need(m, "episodes", list, f"media {slug}")
    eps = {}
    for e in raw:
        n = need(e, "episode", (int, float), f"{slug} episode entry")
        if episodes is not None and float(n) not in episodes:
            continue
        if e.get("type") not in ("dub", "sub"):
            raise ApiChanged(f"{slug} episode {n}: unknown type {e.get('type')!r} (expected dub/sub)")
        eps.setdefault(float(n), []).append(source_of(e, slug))
    # dub and sub entries usually share one HLS video (the sub entry just plays it with subs on): fetch once.
    uniq = {(s["host"], s["id"]) for srcs in eps.values() for s in srcs if s["id"]}
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        got = dict(zip(uniq, pool.map(lambda k: details({"host": k[0], "id": k[1]}), uniq)))
    out = []
    for n in sorted(eps):
        srcs = []
        for s in sorted(eps[n], key=lambda s: s["type"]):  # dub first
            srcs.append({**s, **got.get((s["host"], s["id"]), {})})
        dub = any(s["type"] == "dub" for s in srcs)
        out.append({
            "episode": int(n) if n == int(n) else n,
            "dub": dub,
            "sub": any(s["type"] == "sub" or s.get("subtitles") for s in srcs),
            "sources": srcs,
        })
    return {
        "slug": m["slug"],
        "mediaType": m.get("mediaType"),
        "kind": kind_of(m.get("contentType"), m.get("episodes")),
        "contentType": m.get("contentType"),
        "year": m.get("year"),
        "status": m.get("status"),
        "title": m.get("title") or {},
        "episodes": out,
    }


# ---- fetch: queue (client, as the caller) -------------------------------
#
# `anibel fetch` only writes a request into QUEUE. anibel-fetch.service (user anibel, group media,
# network but no home and no write access outside STAGING) picks it up (`anibel work`), downloads and
# remuxes there. So the untrusted media is only ever parsed by that user, never by the agent's.

STAGING = os.environ.get("ANIBEL_STAGING", "/srv/media/Transmission/repack/anibel")
QUEUE = os.path.join(STAGING, "queue")
STATUS = os.path.join(STAGING, "status")
WORK = os.path.join(STAGING, ".work")
GROUP = "media"  # the worker's group (anibel-fetch.service)
FFMPEG = os.environ.get("ANIBEL_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("ANIBEL_FFPROBE", "ffprobe")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:'!,()&+-]{0,150}$")
MIN_FREE = 30 * 2**30  # stop before the media disk gets this full
SEG_WORKERS = 8
RETRIES = 4
LANG3 = {"be": "bel", "bel": "bel", "en": "eng", "ja": "jpn", "jp": "jpn", "ru": "rus", "uk": "ukr", "pl": "pol",
         "de": "ger", "fr": "fre", "es": "spa", "it": "ita", "ko": "kor", "zh": "chi", "pt": "por"}
FINAL = ("done", "failed")


def write_json(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o664)
    os.replace(tmp, path)


def read_json(path):
    with open(path) as f:
        return json.load(f)


def out_dir(slug, out):
    """--out is a folder under STAGING (the worker can write nowhere else); default STAGING/<slug>."""
    d = os.path.realpath(os.path.join(STAGING, out or slug))
    if os.path.commonpath([d, os.path.realpath(STAGING)]) != os.path.realpath(STAGING) or d == os.path.realpath(STAGING):
        raise SystemExit(f"--out must be a folder under {STAGING}")
    for bad in (QUEUE, STATUS, WORK):
        if os.path.commonpath([d, os.path.realpath(bad)]) == os.path.realpath(bad):
            raise SystemExit(f"--out can't be inside {bad}")
    return d


def rm_dir(out):
    """`anibel rm` target: a folder under STAGING (as for --out), or a resume leftover .work/<name>."""
    d = os.path.realpath(os.path.join(STAGING, out))
    if os.path.dirname(d) == os.path.realpath(WORK):
        return d
    return out_dir("-", out)


def shown_gid(gid):
    """The st_gid a file of group `gid` has for this process: inside a user namespace (the opencode sandbox on this
    box maps only the caller's own group) every other group is shown as the overflow gid."""
    with open("/proc/self/gid_map") as f:
        ranges = [[int(x) for x in line.split()] for line in f]
    if any(first <= gid < first + count for first, _, count in ranges):
        return gid
    with open("/proc/sys/kernel/overflowgid") as f:
        return int(f.read())


def enqueue(slug, episodes, audio_only, out, op="fetch", subs_only=False):
    """op fetch: download; op rm: the worker deletes folder `out` (the caller can't: its files are the worker's)."""
    if op == "rm":
        folder = rm_dir(out)
        if not os.path.isdir(folder):
            raise SystemExit(f"no folder {folder}")
        slug = os.path.basename(folder)
    else:
        if not SLUG.match(slug):
            raise SystemExit(f"bad slug {slug!r}")
        parse_episodes(episodes)  # validate now, not in the worker
        slug = media(slug)["slug"]  # fail now on a wrong slug
        folder = out_dir(slug, out)
    # The worker writes here as group media. The caller (eugene) isn't in that group, so a chmod by it would
    # drop the setgid bit: make the dirs with the right mode instead; group media + setgid come from repack/.
    old = os.umask(0o002)
    try:
        for d in (STAGING, QUEUE, STATUS):
            os.makedirs(d, mode=0o2775, exist_ok=True)
            st = os.stat(d)
            if st.st_mode & 0o2070 != 0o2070 or st.st_gid != shown_gid(grp.getgrnam(GROUP).gr_gid):
                raise SystemExit(f"{d}: must be group {GROUP}, mode 2775 (setgid, group-writable) so the worker can write; "
                                 f"is {grp.getgrgid(st.st_gid).gr_name} {stat.S_IMODE(st.st_mode):o}. Fix by hand, or ask the user.")
    finally:
        os.umask(old)
    rid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    req = {"id": rid, "op": op, "slug": slug, "episodes": episodes, "audioOnly": audio_only, "subsOnly": subs_only,
           "out": folder, "requested": time.time()}
    write_json(os.path.join(STATUS, rid + ".json"), {"id": rid, "request": req, "state": "queued", "lines": []})
    write_json(os.path.join(QUEUE, rid + ".json"), req)
    return rid


def follow(rid, quiet=False):
    """Print the worker's progress lines for one request until it is done or failed."""
    path = os.path.join(STATUS, rid + ".json")
    shown, last_state, last_prog, since = 0, None, None, time.time()
    while True:
        try:
            st = read_json(path)
        except (OSError, ValueError):
            time.sleep(1)
            continue
        for line in st.get("lines", [])[shown:]:
            print(line, flush=True)
        shown = len(st.get("lines", []))
        if st.get("progress") and st["progress"] != last_prog and not quiet:
            print(f"  {st['progress']}", flush=True)
        last_prog = st.get("progress")
        if st["state"] != last_state:
            last_state, since = st["state"], time.time()
        if st["state"] in FINAL:
            return st
        if st["state"] == "queued" and time.time() - since > 120:
            print("still queued after 2 min: is anibel-fetch.path active? (systemctl status anibel-fetch.path anibel-fetch)", flush=True)
            since = time.time()
        time.sleep(5)


def status_list(limit):
    if not os.path.isdir(STATUS):
        return []
    out = []
    for name in sorted(os.listdir(STATUS), reverse=True)[:limit]:
        if name.endswith(".json"):
            try:
                st = read_json(os.path.join(STATUS, name))
            except (OSError, ValueError):
                continue
            r = st.get("request", {})
            out.append({"id": st["id"], "state": st["state"], "op": r.get("op", "fetch"), "slug": r.get("slug"), "episodes": r.get("episodes"),
                        "audioOnly": r.get("audioOnly"), "out": r.get("out"), "files": st.get("files", []),
                        "progress": st.get("progress"), "last": (st.get("lines") or [None])[-1]})
    return out


# ---- fetch: worker (anibel-fetch.service) ---------------------------------


class Status:
    def __init__(self, rid, req):
        self.path = os.path.join(STATUS, rid + ".json")
        lines = []
        if req.get("resumes"):
            try:
                lines = read_json(self.path).get("lines") or []
            except (OSError, ValueError, AttributeError):
                pass
        self.st = {"id": rid, "request": req, "state": "running", "lines": lines, "files": [], "progress": None}
        self.last = 0
        self.lock = threading.Lock()
        self.save()

    def save(self):
        write_json(self.path, self.st)

    def line(self, text):
        print(text, flush=True)  # journal
        with self.lock:
            self.st["lines"].append(time.strftime("%H:%M:%S ") + text)
            self.st["progress"] = None
            self.save()

    def progress(self, text):
        with self.lock:
            self.st["progress"] = text
            if time.time() - self.last > 5:
                self.last = time.time()
                self.save()

    def finish(self, state, files=None):
        self.st["state"] = state
        self.st["progress"] = None
        if files is not None:
            self.st["files"] = files
        self.save()


def get_bytes(url, dest, headers=None):
    """Download url to dest (atomic), with retries; resume a partial Drive file via Range."""
    part = dest + ".part"
    for attempt in range(1, RETRIES + 1):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        h = {"User-Agent": UA, **(headers or {})}
        if have:
            h["Range"] = f"bytes={have}-"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=TIMEOUT) as r:
                if (r.headers.get("Content-Type") or "").startswith("text/html"):
                    raise ApiChanged(f"{url}: got an HTML page instead of a file (Drive quota/permission page?)")
                mode = "ab" if have and r.status == 206 else "wb"
                with open(part, mode) as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                if r.length:  # bytes of Content-Length still missing: read(n) ends quietly on a closed connection
                    raise OSError(f"connection closed {r.length} bytes early")
            os.replace(part, dest)
            return os.path.getsize(dest)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:  # already complete
                os.replace(part, dest)
                return have
            if e.code in (403, 404, 410) or attempt == RETRIES:
                raise ApiChanged(f"GET {url}: HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            if attempt == RETRIES:
                raise ApiChanged(f"GET {url}: {e}") from None
        time.sleep(5 * attempt)


def media_playlist(url):
    """A VOD media playlist -> (init URL, [segment URLs]). Only the plain shape anibel serves is accepted."""
    text = request(url)[0].decode("utf-8", "replace")
    if not text.startswith("#EXTM3U") or "#EXT-X-ENDLIST" not in text:
        raise ApiChanged(f"{url}: not a finished VOD playlist")
    if "#EXT-X-KEY" in text or "#EXT-X-BYTERANGE" in text:
        raise ApiChanged(f"{url}: encrypted or byte-range playlist; not supported")
    m = re.search(r'^#EXT-X-MAP:URI="([^"]+)"', text, re.M)
    segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not m or not segs:
        raise ApiChanged(f"{url}: no init segment or no media segments")
    base = url.rsplit("/", 1)[0] + "/"
    return urllib.parse.urljoin(base, m.group(1)), [urllib.parse.urljoin(base, s) for s in segs]


def fetch_track(url, dest, label, status, n_done, n_all):
    """init + all segments of one HLS rendition -> one local fragmented MP4 at dest. Resumable per segment."""
    if os.path.exists(dest):
        return
    init, segs = media_playlist(url)
    d = dest + ".segs"
    os.makedirs(d, exist_ok=True)
    names = [os.path.join(d, "init.mp4")] + [os.path.join(d, f"{i:05d}.m4s") for i in range(len(segs))]
    todo = [(u, p) for u, p in zip([init] + segs, names) if not os.path.exists(p)]
    done = [len(names) - len(todo)]
    lock = threading.Lock()

    def one(job):
        get_bytes(*job)
        with lock:
            done[0] += 1
            status.progress(f"{label}: {done[0]}/{len(names)} segments (track {n_done}/{n_all})")

    with concurrent.futures.ThreadPoolExecutor(SEG_WORKERS) as pool:
        list(pool.map(one, todo))
    with open(dest + ".part", "wb") as out:
        for p in names:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out, 1 << 20)
    os.replace(dest + ".part", dest)
    shutil.rmtree(d)


def probe(path):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                        "format=duration:stream=index,codec_type,codec_name:stream_tags=language,DURATION",
                        "-of", "json", path], capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError(f"ffprobe {os.path.basename(path)}: {r.stderr.strip()[-300:]}")
    return json.loads(r.stdout)


def ffmpeg(args, dest):
    part = dest + ".part"
    fmt = "matroska"
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *args, "-f", fmt, part],
                       capture_output=True, text=True, timeout=3 * 3600)
    if r.returncode:
        raise RuntimeError(f"ffmpeg {os.path.basename(dest)}: {r.stderr.strip()[-500:]}")
    os.chmod(part, 0o664)
    os.replace(part, dest)


def lang3(code):
    return LANG3.get((code or "").lower(), (code or "und").lower())


def mux_args(inputs, audio, subs, video=True):
    """inputs: [path]; audio: [(input, stream, lang)] bel first; subs: [(input, stream, lang, title)]. Video from input 0."""
    args = []
    for p in inputs:
        args += ["-i", p]
    if video:
        args += ["-map", "0:v:0"]
    for i, s, _ in audio:
        args += ["-map", f"{i}:{s}"]
    for i, s, *_ in subs:
        args += ["-map", f"{i}:{s}"]
    args += ["-map_metadata", "-1", "-c", "copy"]
    for n, (_, _, lang) in enumerate(audio):
        args += [f"-metadata:s:a:{n}", f"language={lang}", f"-disposition:a:{n}", "default" if n == 0 else "0"]
    for n, (_, _, lang, title) in enumerate(subs):
        args += [f"-metadata:s:s:{n}", f"language={lang}"]
        if title:
            args += [f"-metadata:s:s:{n}", f"title={title}"]
        # надпісы = signs/songs only: forced, so players show it under the Belarusian dub
        args += [f"-disposition:s:{n}", "forced" if title == "надпісы" else "0"]
    return args


def episode_name(meta, n):
    if meta["kind"] == "film":
        # Radarr must parse a title, year and source from the name, or its manual import drops the file
        return f"{meta['slug']}.{meta['year']}.WEB-DL-anibel" if isinstance(meta.get("year"), int) else meta["slug"]
    return f"{meta['slug']} - {int(n):02d}" if n == int(n) else f"{meta['slug']} - {n}"


def free_ok():
    free = shutil.disk_usage(STAGING).free
    if free < MIN_FREE:
        raise RuntimeError(f"only {free / 2**30:.0f} GiB free on the media disk (need {MIN_FREE / 2**30:.0f}); stopped")


def fetch_hls(src, work, dest, audio_only, label, status):
    langs = [r["language"] for r in src["renditions"]]
    if "bel" not in langs and "be" not in langs:
        raise RuntimeError(f"{label}: no Belarusian audio rendition (audio: {','.join(map(str, langs))})")
    master = src["master"].rsplit("/", 1)[0] + "/"
    bel = [r for r in src["renditions"] if r["language"] in ("bel", "be")][:1]
    orig = [r for r in src["renditions"] if r["language"] not in ("bel", "be")]
    tracks = [] if audio_only else [("video", urllib.parse.urljoin(master, src["videoUri"]))]
    tracks += [(f"audio-{r['language']}", urllib.parse.urljoin(master, r["uri"])) for r in bel + orig]
    for k, (name, url) in enumerate(tracks, 1):
        fetch_track(url, os.path.join(work, name + ".mp4"), f"{label} {name}", status, k, len(tracks))
    subs = []
    if not audio_only:
        for k, url in enumerate(src.get("subtitles") or []):
            p = os.path.join(work, f"subs-{k}.ass")
            if not os.path.exists(p):
                u = urllib.parse.urlsplit(url)
                get_bytes(urllib.parse.urlunsplit(u._replace(path=urllib.parse.quote(u.path))), p)
            subs.append((p, os.path.splitext(urllib.parse.unquote(url.rsplit("/", 1)[-1]))[0]))
    status.progress(f"{label}: remux")
    inputs = [os.path.join(work, n + ".mp4") for n, _ in tracks] + [p for p, _ in subs]
    first = 0 if audio_only else 1  # input index of the bel audio (after the video, if any)
    audio = [(i, "a:0", lang3(r["language"])) for i, r in enumerate(bel + orig, first)]
    sub = [(len(tracks) + k, "s:0", "bel", title) for k, (_, title) in enumerate(subs)]
    ffmpeg(mux_args(inputs, audio, sub, video=not audio_only), dest)


def drive_raw(src, work, label, status):
    raw = os.path.join(work, "drive.mkv")
    if not os.path.exists(raw):
        status.progress(f"{label}: downloading Drive file {src.get('sourceName')} ({(src.get('size') or 0) / 1e9:.2f} GB)")
        get_bytes(DRIVE_DOWNLOAD.format(src["id"]), raw)
    size = os.path.getsize(raw)
    if src.get("size") and size != src["size"]:
        os.remove(raw)
        raise RuntimeError(f"{label}: Drive file size {size} != {src['size']}; removed, retry")
    return raw


def fetch_drive(src, work, dest, audio_only, label, status):
    raw = drive_raw(src, work, label, status)
    streams = probe(raw)["streams"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    tagged = [s for s in audio if lang3((s.get("tags") or {}).get("language")) == "bel"]
    if len(tagged) >= 1:
        bel = tagged[0]
    elif len(audio) == 1:
        bel = audio[0]  # anibel's Drive dubs: one untagged Belarusian track
    else:
        raise RuntimeError(f"{label}: {len(audio)} audio tracks, none tagged bel; can't tell which is the dub")
    status.progress(f"{label}: remux")
    rest = [(0, str(s["index"]), lang3((s.get("tags") or {}).get("language"))) for s in audio if s is not bel]
    if audio_only:
        ffmpeg(mux_args([raw], [(0, str(bel["index"]), "bel")] + rest, [], video=False), dest)
        return
    subs = [(0, str(s["index"]), lang3((s.get("tags") or {}).get("language")), None) for s in streams if s["codec_type"] == "subtitle"]
    args = mux_args([raw], [(0, str(bel["index"]), "bel")] + rest, subs)
    ffmpeg(args + ["-map", "0:t?"], dest)  # keep font attachments for .ass


def fetch_subs(src, work, dest, label, status):
    """A title anibel only subtitles: its Belarusian subtitle tracks (and fonts) plus the original audio, which
    langrepack syncs on to add the subtitles to a library file. No video."""
    if src["host"] == "hls":
        master = src["master"].rsplit("/", 1)[0] + "/"
        orig = [r for r in src["renditions"] if r["language"] not in ("bel", "be")][:1]
        if not orig:
            raise RuntimeError(f"{label}: no original audio rendition to sync on")
        fetch_track(urllib.parse.urljoin(master, orig[0]["uri"]), os.path.join(work, "audio.mp4"), f"{label} audio", status, 1, 1)
        subs = []
        for k, url in enumerate(src.get("subtitles") or []):
            p = os.path.join(work, f"subs-{k}.ass")
            if not os.path.exists(p):
                u = urllib.parse.urlsplit(url)
                get_bytes(urllib.parse.urlunsplit(u._replace(path=urllib.parse.quote(u.path))), p)
            subs.append((p, os.path.splitext(urllib.parse.unquote(url.rsplit("/", 1)[-1]))[0]))
        if not subs:
            raise RuntimeError(f"{label}: no subtitle files")
        status.progress(f"{label}: remux")
        ffmpeg(mux_args([os.path.join(work, "audio.mp4")] + [p for p, _ in subs], [(0, "a:0", lang3(orig[0]["language"]))],
                        [(1 + k, "s:0", "bel", t) for k, (_, t) in enumerate(subs)], video=False), dest)
        return
    raw = drive_raw(src, work, label, status)
    streams = probe(raw)["streams"]
    tag = lambda st: (st.get("tags") or {}).get("language")  # noqa: E731
    audio = [s for s in streams if s["codec_type"] == "audio"]
    subs = [s for s in streams if s["codec_type"] == "subtitle"]
    if not audio or not subs:
        hint = "; its subtitles are probably burned into the picture" if not subs else ""
        raise RuntimeError(f"{label}: the Drive file has {len(audio)} audio and {len(subs)} subtitle tracks{hint}")
    status.progress(f"{label}: remux")
    # untagged subtitles are anibel's own: Belarusian
    args = mux_args([raw], [(0, str(s["index"]), lang3(tag(s))) for s in audio],
                    [(0, str(s["index"]), "bel" if lang3(tag(s)) == "und" else lang3(tag(s)), (s.get("tags") or {}).get("title"))
                     for s in subs], video=False)
    ffmpeg(args + ["-map", "0:t?"], dest)


def check_subs(dest, label):
    streams = probe(dest)["streams"]
    if not any(s["codec_type"] == "audio" for s in streams) or not any(
            s["codec_type"] == "subtitle" and lang3((s.get("tags") or {}).get("language")) == "bel" for s in streams):
        raise RuntimeError(f"{label}: output lacks the audio or a bel subtitle track")
    return float(probe(dest)["format"].get("duration") or 0)


def check_output(dest, audio_only, want_duration, label):
    info = probe(dest)
    streams = info["streams"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if not audio or lang3((audio[0].get("tags") or {}).get("language")) != "bel":
        raise RuntimeError(f"{label}: output's first audio track is not bel")
    if not audio_only and not any(s["codec_type"] == "video" for s in streams):
        raise RuntimeError(f"{label}: output has no video")
    got = float(info["format"].get("duration") or 0)
    # Per track (mkv: the DURATION tag): none cut short. A dub may run past the video (Avatar: up to ~20 s of
    # tail), and the file lasts as long as its longest track, so only the shortfall is strict.
    for s in [s for s in streams if s["codec_type"] in ("video", "audio")] if want_duration else []:
        m = re.match(r"^(\d+):(\d+):(\d+(?:\.\d+)?)$", (s.get("tags") or {}).get("DURATION", ""))
        t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else got
        if not want_duration - 5 <= t <= want_duration + 60:
            raise RuntimeError(f"{label}: {s['codec_type']} track {s['index']} lasts {t:.0f} s, anibel says {want_duration:.0f} s")
    return got


def run_request(req, status):
    slug = req["slug"]
    meta = show(slug, parse_episodes(req["episodes"]))
    out = out_dir(slug, os.path.relpath(req["out"], STAGING))
    subs_only = req.get("subsOnly")
    ext = ".mka" if req["audioOnly"] or subs_only else ".mkv"
    has = "sub" if subs_only else "dub"
    eps = [e for e in meta["episodes"] if e[has]]
    skipped = [e["episode"] for e in meta["episodes"] if not e[has]]
    if skipped:
        status.line(f"no Belarusian {'subtitles' if subs_only else 'dub'}, skipped: episodes {','.join(map(str, skipped))}")
    if not eps:
        raise RuntimeError(f"nothing to fetch: no {'subtitled' if subs_only else 'dubbed'} episodes in the selection")
    os.makedirs(out, exist_ok=True)
    files, failed = [], []
    for i, e in enumerate(eps, 1):
        n = e["episode"]
        label = f"[{i}/{len(eps)}] ep {n}" if meta["kind"] == "series" else meta["slug"]
        dest = os.path.join(out, episode_name(meta, n) + (".bel-subs" if subs_only else "") + ext)
        work = os.path.join(WORK, f"{slug}-{n}-{'s' if subs_only else 'a' if req['audioOnly'] else 'f'}")
        if os.path.exists(dest) and not os.path.exists(work):  # work goes last: still there = dest was never checked
            status.line(f"{label}: already there: {os.path.basename(dest)}")
            files.append(dest)
            continue
        if subs_only:
            src = next((s for s in e["sources"] if s["type"] == "sub"), None) or next(s for s in e["sources"] if s.get("subtitles"))
        else:
            src = next(s for s in e["sources"] if s["type"] == "dub")
        try:
            free_ok()
            os.makedirs(work, exist_ok=True)
            t0 = time.time()
            if subs_only and src["host"] in ("hls", "drive"):
                fetch_subs(src, work, dest, label, status)
            elif src["host"] == "hls":
                fetch_hls(src, work, dest, req["audioOnly"], label, status)
            elif src["host"] == "drive":
                fetch_drive(src, work, dest, req["audioOnly"], label, status)
            else:
                raise ApiChanged(f"{label}: unknown host {src['host']} ({src.get('url')})")
            try:
                dur = check_subs(dest, label) if subs_only else check_output(dest, req["audioOnly"], src.get("duration"), label)
            except Exception:  # else a rerun finds it "already there", or builds it again from the same bad parts
                os.remove(dest)
                shutil.rmtree(work)
                raise
            shutil.rmtree(work)
            size = os.path.getsize(dest)
            status.line(f"{label}: ok {os.path.basename(dest)} ({size / 1e9:.2f} GB, {hms(dur)}, {time.time() - t0:.0f} s)")
            files.append(dest)
        except (ApiChanged, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:  # ValueError: a bad URL
            status.line(f"{label}: FAILED: {e}  (rerun the same fetch to resume)")
            failed.append(n)
            if isinstance(e, ApiChanged) or "free on the media disk" in str(e):
                break  # everything after would fail the same way
    return files, failed


RESUMES = 3  # an interrupted request goes back into the queue at most this often (one that kills the worker can't loop)
RESUME_WITHIN = 3600  # ... and only if it was still making progress this recently (a running status saves every 5 s)


def reap():
    """A request still "running" when the worker starts was interrupted (a deploy restarted the service, a crash,
    a reboot; one worker at a time). A recent one goes back into the queue and resumes from .work/; an old one
    is marked failed, so `anibel status` and watchers don't wait forever."""
    for name in sorted(os.listdir(STATUS)) if os.path.isdir(STATUS) else []:
        if not name.endswith(".json"):
            continue
        path = os.path.join(STATUS, name)
        try:
            st = read_json(path)
            if st.get("state") != "running":
                continue
            req = st.get("request") or {}
            if req.get("resumes", 0) < RESUMES and time.time() - os.path.getmtime(path) < RESUME_WITHIN:
                req["resumes"] = req.get("resumes", 0) + 1
                st["request"], st["state"], st["progress"] = req, "queued", None
                st["lines"].append(time.strftime("%H:%M:%S ") + "interrupted (the worker was stopped mid-request); resuming")
                write_json(path, st)
                write_json(os.path.join(QUEUE, req["id"] + ".json"), req)
                print(f"request {req['id']}: interrupted earlier; queued again", flush=True)
                continue
            app = req.get("app", "Sonarr")
            hint = (f"{app} keeps waiting for {req['sonarr']}: remove it from {app}'s queue and search again" if req.get("sonarr")
                    else "run the same command again (a fetch resumes from .work/)")
            st["lines"].append(time.strftime("%H:%M:%S ") + f"FAILED: interrupted (the worker was stopped mid-request); {hint}")
            st["state"], st["progress"] = "failed", None
            write_json(path, st)
            print(f"request {st.get('id')}: interrupted earlier; marked failed", flush=True)
        except (OSError, ValueError, AttributeError, KeyError, TypeError) as e:
            print(f"status {name}: unreadable: {e}", flush=True)


def work():
    """Service entry: run every queued request, oldest first; always take it out of the queue."""
    reap()
    for name in sorted(os.listdir(QUEUE)) if os.path.isdir(QUEUE) else []:
        if not name.endswith(".json"):
            continue
        path = os.path.join(QUEUE, name)
        try:
            req = read_json(path)
            rid = req["id"]
        except (OSError, ValueError, KeyError) as e:
            print(f"bad request {name}: {e}; dropped", flush=True)
            os.remove(path)
            continue
        os.remove(path)  # first: whatever happens next, this request can't re-trigger anibel-fetch.path
        try:
            status = Status(rid, req)
        except OSError as e:
            print(f"request {rid}: can't write its status file: {e}; dropped", flush=True)
            continue
        if req.get("op") == "rm":
            try:
                folder = rm_dir(os.path.relpath(req["out"], STAGING))
                shutil.rmtree(folder)
                status.line(f"removed {folder}")
                status.finish("done")
            except (OSError, SystemExit) as e:
                status.line(f"FAILED: rm: {e}")
                status.finish("failed")
            continue
        if req.get("sonarr"):
            status.line(f"resume: {req.get('app', 'Sonarr')} grab {req['sonarr']} = {req['slug']} episode {req['episodes']}")
            grab(req, status)
            continue
        status.line(f"start: {req['slug']} episodes {req['episodes'] or 'all'}{' audio only' if req['audioOnly'] else ''}{' subs only' if req.get('subsOnly') else ''} -> {req['out']}")
        try:
            files, failed = run_request(req, status)
        except (ApiChanged, NotFound, RuntimeError, OSError, SystemExit) as e:
            status.line(f"FAILED: {e}")
            status.finish("failed")
            continue
        status.line(f"{'done' if not failed else 'FAILED'}: {len(files)} file(s) in {req['out']}" + (f"; failed episodes {','.join(map(str, failed))}" if failed else ""))
        status.finish("failed" if failed else "done", files)
    blackhole()
    return 0


# ---- blackhole: Sonarr's and Radarr's "Usenet Blackhole" download clients -----
#
# Sonarr grabs an anibel release (newznab below) by writing its .nzb into BH_NZB. The worker takes it out,
# fetches the episode into BH_TMP/<release>/, then renames that folder into BH_DONE (Sonarr's watch folder) in
# one step, so Sonarr never sees a half-written file; Sonarr imports (moves) it and removes the folder.
# Radarr (films) the same, with its own pair under radarr/: each app would otherwise see the other's grabs.
# A failed fetch is invisible to the app (blackholes have no failed state): it waits; see `anibel status`.

BLACKHOLE = os.path.join(STAGING, "blackhole")
BH_NZB = os.path.join(BLACKHOLE, "nzb")
BH_DONE = os.path.join(BLACKHOLE, "done")
BH_RADARR = os.path.join(BLACKHOLE, "radarr")
BH_APPS = [("Sonarr", BH_NZB, BH_DONE), ("Radarr", os.path.join(BH_RADARR, "nzb"), os.path.join(BH_RADARR, "done"))]
BH_TMP = os.path.join(BLACKHOLE, ".incoming")
NZB_META = re.compile(r'<meta type="anibel-(slug|episode)">([^<]*)</meta>')


def blackhole():
    for d in (BLACKHOLE, BH_RADARR, BH_TMP, *(d for _, nzb, done in BH_APPS for d in (nzb, done))):
        os.makedirs(d, mode=0o2775, exist_ok=True)  # group media + setgid from repack/anibel (UMask 0002)
    for app, nzb, done in BH_APPS:
        blackhole_app(app, nzb, done)


def blackhole_app(app, nzb_dir, done):
    for name in sorted(os.listdir(nzb_dir)):
        path = os.path.join(nzb_dir, name)
        if not name.endswith(".nzb") or not os.path.isfile(path):
            continue
        if time.time() - os.path.getmtime(path) < 3:
            time.sleep(3)  # the app may still be writing it
        try:
            with open(path, encoding="utf-8") as f:
                meta = dict(NZB_META.findall(f.read(65536)))
        except (OSError, UnicodeDecodeError):
            meta = {}
        os.remove(path)  # first, as with the queue: it can't re-trigger anibel-fetch.path
        title, slug, ep = name[:-4], meta.get("slug", ""), meta.get("episode", "")
        if not SLUG.match(slug) or not ep.isdigit() or title.startswith(".") or "/" in title:
            print(f"blackhole: {name}: not an anibel nzb; dropped (remove it from {app}'s queue)", flush=True)
            continue
        rid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        tmp = os.path.join(BH_TMP, title)
        # "sonarr" = the release title, for either app (the key predates Radarr; resumed requests carry it)
        req = {"id": rid, "op": "fetch", "slug": slug, "episodes": ep, "audioOnly": False, "out": tmp,
               "requested": time.time(), "sonarr": title, "app": app, "done": done}
        try:
            status = Status(rid, req)
        except OSError as e:
            print(f"blackhole {title}: can't write its status file: {e}; dropped", flush=True)
            continue
        status.line(f"start: {app} grab {title} = {slug} episode {ep}")
        grab(req, status)


def grab(req, status):
    """Fetch a Sonarr/Radarr grab into BH_TMP/<release>/, then hand it over: one rename into the app's done/."""
    title, tmp, app = req["sonarr"], req["out"], req.get("app", "Sonarr")
    try:
        files, failed = run_request(req, status)
        if failed or len(files) != 1:
            raise RuntimeError(f"expected 1 file, got {len(files)} (failed: {failed})")
        os.rename(files[0], os.path.join(tmp, title + ".mkv"))
        final = os.path.join(req.get("done", BH_DONE), title)
        if os.path.exists(final):
            shutil.rmtree(final)  # a leftover from an earlier grab of the same release
        os.rename(tmp, final)
    except (ApiChanged, NotFound, RuntimeError, OSError, SystemExit) as e:
        status.line(f"FAILED: {e}. {app} keeps waiting for {title}: remove it from {app}'s queue (blocklist) and search again")
        status.finish("failed")
        return
    status.line(f"done: {final} ({app} imports it from there)")
    status.finish("done", [os.path.join(final, title + ".mkv")])


# ---- add: fetch, then import into Sonarr/Radarr via arr-tools (as the caller) ----
#
# Never replaces a library file: Sonarr/Radarr's ManualImport would overwrite an existing episode/movie
# file, so episodes that already have one are refused (adding bel to those is langrepack's job).

ARR_TOOLS = os.environ.get("ANIBEL_ARR_TOOLS", "arr-tools")
LANGREPACK = os.environ.get("ANIBEL_LANGREPACK", "langrepack")
SERIES_ROOTS = {"Kids": "/srv/media/Media/TV Shows/Kids", "Regular": "/srv/media/Media/TV Shows/Regular"}
DEFAULT_PROFILE = "HD - 720p/1080p"
IMPORT_WAIT = 600


class AddError(Exception):
    pass


def arr(op, *args):
    r = subprocess.run([ARR_TOOLS, op, *map(str, args)], capture_output=True, text=True, timeout=300)
    try:
        reply = json.loads(r.stdout)
    except ValueError:
        raise AddError(f"arr-tools {op}: no JSON reply (exit {r.returncode}): {(r.stderr or r.stdout).strip()[-300:]}") from None
    if not reply.get("ok"):
        raise AddError(f"arr-tools {op}: {reply.get('error')}")
    return reply["result"]


def wait_command(app, cid):
    t0 = time.time()
    while time.time() - t0 < IMPORT_WAIT:
        c = arr(f"{app}.command", "--id", cid)
        if c.get("status") in ("completed", "failed", "aborted", "cancelled"):
            if c["status"] != "completed":
                raise AddError(f"{app} import {c['status']}: {c.get('message')}")
            return c
        time.sleep(5)
    raise AddError(f"{app} import command {cid} not done after {IMPORT_WAIT} s; check `arr-tools {app}.command --id {cid}`")


def fetch_files(slug, episodes, say):
    """Fetch through the worker (fetch's own idempotency skips what is already staged); -> staged paths."""
    rid = enqueue(slug, episodes, False, None)
    say(f"fetch: queued {rid}")
    st = follow(rid)
    if st["state"] != "done":
        raise AddError(f"fetch {rid} failed (see above); nothing imported. Rerun `anibel add` to resume")
    return st["files"]


def scanned(app, folder, files):
    """Sonarr/Radarr's own scan of the staging folder must list each file (arr-tools imports only those)."""
    found = {os.path.normpath(c["path"]): c for c in arr(f"{app}.manual-import.scan", "--folder", folder)}
    missing = [f for f in files if os.path.normpath(f) not in found]
    if missing:
        raise AddError(f"{app} doesn't list these in its scan of {folder}: {missing}")
    return found


def add_series(slug, meta, args, say):
    if not args.tvdb:
        raise AddError("a series needs --tvdb (find it: arr-tools sonarr.lookup --term '<title>')")
    if args.root not in SERIES_ROOTS:
        raise AddError(f"--root must be one of {list(SERIES_ROOTS)}")
    dubbed = [e["episode"] for e in meta["episodes"] if e["dub"]]
    if not dubbed:
        raise AddError("no dubbed episodes in the selection")
    if any(n != int(n) for n in dubbed):
        raise AddError(f"fractional episodes {[n for n in dubbed if n != int(n)]}: pick --episodes without them")
    target = {n: (args.season, int(n) + args.offset) for n in dubbed}  # anibel ep -> Sonarr (season, episode)

    series = arr("sonarr.series", "--tvdb", args.tvdb)
    if not series:
        say(f"sonarr: adding tvdb {args.tvdb} under {SERIES_ROOTS[args.root]}, profile {args.profile}, no episode monitored")
        arr("sonarr.add-series", "--tvdb", args.tvdb, "--profile", args.profile, "--root", SERIES_ROOTS[args.root], "--monitor", "none")
        series = arr("sonarr.series", "--tvdb", args.tvdb)
        if not series:
            raise AddError(f"sonarr: tvdb {args.tvdb} still not there after add-series")
    s = series[0]
    sid, spath = s["id"], s["path"]
    if not spath.startswith(SERIES_ROOTS[args.root] + "/"):
        say(f"note: {s.get('title')} is already in Sonarr at {spath} (not under {args.root}); leaving it there")

    eps = {(e["seasonNumber"], e["episodeNumber"]): e for e in arr("sonarr.episodes", "--series", sid)}
    unknown = [f"S{t[0]:02d}E{t[1]:02d}" for t in target.values() if t not in eps]
    if unknown:
        raise AddError(f"sonarr has no {', '.join(unknown)} in {s.get('title')}: check --season/--offset (arr-tools sonarr.episodes --series {sid})")
    have = [n for n, t in target.items() if eps[t].get("hasFile")]
    if have:
        codes = ", ".join(f"S{target[n][0]:02d}E{target[n][1]:02d}" for n in have)
        say(f"already in the library, not replaced (adding bel to those is langrepack's job): {codes}")
    todo = [n for n in dubbed if n not in have]
    if not todo:
        return
    files = fetch_files(slug, ",".join(str(int(n)) for n in todo), say)
    by_ep = {}
    for f in files:
        m = re.search(r" - (\d+)\.mkv$", f)
        if m and float(m.group(1)) in todo:
            by_ep[float(m.group(1))] = f
    if len(by_ep) != len(todo):
        raise AddError(f"staged files don't cover episodes {sorted(set(todo) - set(by_ep))}: {files}")
    folder = os.path.dirname(next(iter(by_ep.values())))
    scanned("sonarr", folder, list(by_ep.values()))
    specs = [f"{by_ep[n]}=S{target[n][0]:02d}E{target[n][1]:02d}" for n in sorted(by_ep)]
    say(f"sonarr: importing {len(specs)} file(s) into {s.get('title')} (hardlinks)")
    cmd = arr("sonarr.manual-import", "--series", sid, "--folder", folder, *sum((["--file", x] for x in specs), []))
    wait_command("sonarr", cmd["id"])
    after = {(e["seasonNumber"], e["episodeNumber"]): e for e in arr("sonarr.episodes", "--series", sid)}
    bad = [f"S{target[n][0]:02d}E{target[n][1]:02d}" for n in by_ep if not after[target[n]].get("hasFile")]
    if bad:
        raise AddError(f"sonarr import finished but {bad} still have no file: check `arr-tools sonarr.queue` / the Sonarr UI")
    codes = [f"S{target[n][0]:02d}E{target[n][1]:02d}" for n in sorted(by_ep)]
    arr("sonarr.episodes.monitor", "--series", sid, *sum((["--episode", c] for c in codes), []), "--monitored", "true")
    say(f"sonarr: imported and monitored {', '.join(codes)}")
    arr("plex.scan", "--path", spath)
    say(f"plex: scanning {spath}")
    langrepack(["enqueue-series", spath], say)


def add_film(slug, meta, args, say):
    if not args.tmdb:
        raise AddError("a film needs --tmdb")
    movies = arr("radarr.movie", "--tmdb", args.tmdb)
    if not movies:
        raise AddError(f"tmdb {args.tmdb} isn't in Radarr, and adding movies isn't an arr-tools op yet: ask the user")
    mv = movies[0]
    if mv.get("hasFile"):
        raise AddError(f"{mv.get('title')} already has a library file: not replaced (adding bel to it is langrepack's job)")
    if not meta["episodes"] or not meta["episodes"][0]["dub"]:
        raise AddError("anibel has no Belarusian dub of this film")
    files = fetch_files(slug, None, say)
    folder = os.path.dirname(files[0])
    scanned("radarr", folder, files[:1])
    say(f"radarr: importing into {mv.get('title')} ({mv.get('year')}) (hardlink)")
    cmd = arr("radarr.manual-import", "--movie", mv["id"], "--folder", folder, "--file", files[0])
    wait_command("radarr", cmd["id"])
    mv = arr("radarr.movie", "--id", mv["id"])[0]
    mf = mv.get("movieFile") or {}
    if not mv.get("hasFile") or not mf.get("relativePath"):
        raise AddError("radarr import finished but the movie still has no file: check the Radarr UI")
    arr("plex.scan", "--path", mv["path"])
    say(f"plex: scanning {mv['path']}")
    langrepack(["enqueue", os.path.join(mv["path"], mf["relativePath"])], say)


def langrepack(args, say):
    r = subprocess.run([LANGREPACK, *args], capture_output=True, text=True, timeout=300)
    say(f"langrepack {args[0]}: " + ((r.stdout or r.stderr).strip() or f"exit {r.returncode}"))
    if r.returncode:
        raise AddError(f"langrepack {args[0]} failed (exit {r.returncode}); the import itself is done")


def add(args):
    def say(text):
        print(text, flush=True)
    meta = show(args.slug, parse_episodes(args.episodes))
    say(f"{meta['title'].get('en') or meta['slug']} [{meta['kind']}]: {sum(e['dub'] for e in meta['episodes'])} dubbed episode(s) selected")
    (add_film if meta["kind"] == "film" else add_series)(args.slug, meta, args, say)
    say("done")


# ---- local index (anibel-index.service) ---------------------------------------
#
# The whole catalogue (~850 titles: a few getMediaList pages) in a small SQLite DB, crawled hourly. The feed
# searches it (any word order, word prefixes, en/be/ru/alt; anibel's own search ranks badly) and lists the
# dubbed episodes/films that appeared since the previous crawl (RSS). Public catalogue data: world-readable.

INDEX = os.environ.get("ANIBEL_INDEX", "/var/lib/anibel-index/index.sqlite")
INDEX_PAGE = 200
INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (slug TEXT PRIMARY KEY, media_type TEXT, content_type TEXT, kind TEXT, year INT,
  title TEXT, dub TEXT, sub TEXT);
CREATE TABLE IF NOT EXISTS dubs (slug TEXT, episode INT, seen REAL, PRIMARY KEY (slug, episode));
CREATE TABLE IF NOT EXISTS subforms (slug TEXT PRIMARY KEY, form TEXT, note TEXT, checked REAL);
"""
SUBFORM_PER_RUN = 40  # hourly: the first pass over ~575 subs-only titles takes a day; Drive reads 4-8 MB each
SUBFORM_RETRY = 7 * 86400  # a dead link or an error is looked at again after a week
DRIVE_PEEK = 4 << 20
_ix = {"mtime": None, "titles": None}
_ix_lock = threading.Lock()


def episode_numbers(eps, typ):
    return sorted({int(e["episode"]) for e in eps if isinstance(e, dict) and e.get("type") == typ and isinstance(e.get("episode"), (int, float)) and e["episode"] == int(e["episode"])})


def crawl_list(media_type):
    docs = []
    while True:
        reply = gql(f"query($o:Int!,$n:Int!){{getMediaList(offset:$o,limit:$n,mediaType:{media_type})"
                    f"{{totalDocs docs{{{MEDIA_FIELDS} episodes{{type episode}}}}}}}}", o=len(docs), n=INDEX_PAGE)
        if reply.get("errors"):
            raise ApiChanged(f"getMediaList: {reply['errors'][0].get('message')}")
        page = need(reply["data"], "getMediaList", dict, "getMediaList")
        total = need(page, "totalDocs", int, "getMediaList")
        got = need(page, "docs", list, "getMediaList")
        docs += got
        if len(docs) >= total or not got:
            break
    if len(docs) != total:
        raise ApiChanged(f"getMediaList {media_type}: {len(docs)} titles of totalDocs {total}")
    return docs


def crawl_released():
    """{(slug, episode): seconds} from anibel's updates list (the latest dubbed episode per title, dated)."""
    reply = gql("query{getUpdatesList(offset:0,limit:500,type:DUB){docs{slug num released}}}")
    if reply.get("errors"):
        raise ApiChanged(f"getUpdatesList: {reply['errors'][0].get('message')}")
    docs = need(need(reply["data"], "getUpdatesList", dict, "getUpdatesList"), "docs", list, "getUpdatesList")
    return {(d.get("slug"), d.get("num")): (d.get("released") or 0) / 1000 for d in docs if isinstance(d, dict)}


def crawl():
    """Replace the catalogue; record each newly dubbed episode with the time it was first seen. The first crawl
    is a baseline: anibel's release date where its updates list has one, else 0 (never listed as new)."""
    rows = {}
    for t in MEDIA_TYPES:
        for m in crawl_list(t):
            slug = need(m, "slug", str, "getMediaList")
            if not SLUG.match(slug):  # a stray entry whose slug is a player URL: nothing can fetch it
                continue
            eps = need(m, "episodes", list, f"getMediaList {slug}")
            rows[slug] = (slug, t, m.get("contentType"), kind_of(m.get("contentType"), eps),
                          m.get("year") if isinstance(m.get("year"), int) else None,
                          json.dumps(m.get("title") or {}, ensure_ascii=False),
                          json.dumps(episode_numbers(eps, "dub")), json.dumps(episode_numbers(eps, "sub")))
    released = crawl_released()
    db = sqlite3.connect(INDEX)
    try:
        db.executescript(INDEX_SCHEMA)
        old = db.execute("SELECT count(*) FROM titles").fetchone()[0]
        if len(rows) < old // 2:
            raise ApiChanged(f"catalogue shrank from {old} to {len(rows)} titles; index kept as it was")
        now = time.time()
        with db:
            known = set(db.execute("SELECT slug, episode FROM dubs"))
            new = [(r[0], n, (now if old else released.get((r[0], n), 0))) for r in rows.values()
                   for n in json.loads(r[6]) if (r[0], n) not in known]
            db.execute("DELETE FROM titles")
            db.executemany("INSERT INTO titles VALUES (?,?,?,?,?,?,?,?)", list(rows.values()))
            db.executemany("INSERT INTO dubs VALUES (?,?,?)", new)
            db.execute("DELETE FROM dubs WHERE slug NOT IN (SELECT slug FROM titles)")
        subforms = check_subforms(rows, db)
    finally:
        db.close()
    kinds = {}
    for r in rows.values():
        kinds[r[3]] = kinds.get(r[3], 0) + 1
    return {"titles": len(rows), "kinds": kinds, "newDubbed": len(new) if old else 0, "baseline": not old, "subforms": subforms}


def mp4_tail(head, size):
    """Offset of the first top-level mp4 box past `head` (the moov after a big mdat), from the box sizes in head."""
    pos = 0
    while pos + 8 <= len(head):
        n = int.from_bytes(head[pos:pos + 4], "big")
        if n == 1 and pos + 16 <= len(head):
            n = int.from_bytes(head[pos + 8:pos + 16], "big")  # 64-bit size
        if n < 8:
            return None  # 0 = to the end of the file: nothing after it
        pos += n
    return pos if len(head) < pos < size else None


def drive_peek(file_id, size, name, tmp):
    """Subtitle streams of a Drive file from its first 4 MB (and, for an mp4 whose moov sits after the media, from
    there to the end) in a sparse file. None if ffprobe can't tell."""
    path = os.path.join(tmp, "peek")

    def get(a, b):
        req = urllib.request.Request(DRIVE_DOWNLOAD.format(file_id), headers={"User-Agent": UA, "Range": f"bytes={a}-{b}"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            if r.status != 206:
                raise ApiChanged(f"Drive {file_id}: no partial content (HTTP {r.status})")
            return r.read(b - a + 1)
    head = get(0, min(size, DRIVE_PEEK) - 1)
    with open(path, "wb") as f:
        f.truncate(size)
        f.write(head)
        tail = mp4_tail(head, size) if name.lower().endswith((".mp4", ".m4v", ".mov")) else None
        if tail is not None and size - tail <= 8 * DRIVE_PEEK:
            f.seek(tail)
            f.write(get(tail, size - 1))
    try:
        streams = probe(path)["streams"]
    except (RuntimeError, subprocess.TimeoutExpired, ValueError):
        return None
    return [s for s in streams if s["codec_type"] == "subtitle"] if any(s["codec_type"] == "video" for s in streams) else None


def subs_form(slug, episode):
    """How a subs-only title's subtitles come: ass (separate files on anibel's player), track (a subtitle track in the
    Drive file), burned (none separate: in the picture), dead (gone), unknown. From one episode."""
    m = show(slug, {float(episode)})
    srcs = m["episodes"][0]["sources"] if m["episodes"] else []
    src = next((x for x in srcs if x["type"] == "sub"), None) or next((x for x in srcs if x.get("subtitles")), None)
    if not src:
        return "unknown", "no sub source"
    if src["host"] == "hls":
        return ("ass", f"{len(src['subtitles'])} file(s)") if src.get("subtitles") else ("burned", "no subtitle files on the player")
    if src["host"] != "drive":
        return "unknown", src["host"]
    with tempfile.TemporaryDirectory() as tmp:
        subs = drive_peek(src["id"], src["size"], src.get("sourceName") or "", tmp)
    if subs is None:
        return "unknown", f"header not readable: {src.get('sourceName')}"
    return ("track", ",".join(lang3((x.get("tags") or {}).get("language")) for x in subs)) if subs else ("burned", src.get("sourceName"))


def check_subforms(rows, db):
    """Probe up to SUBFORM_PER_RUN subs-only titles not checked yet (dead/unknown again after SUBFORM_RETRY)."""
    have = {slug: (form, checked) for slug, form, checked in db.execute("SELECT slug, form, checked FROM subforms")}
    now, done = time.time(), {}

    def due(slug):
        return slug not in have or have[slug][0] in ("dead", "unknown") and now - have[slug][1] > SUBFORM_RETRY
    todo = [r for r in rows.values() if json.loads(r[7]) and not json.loads(r[6]) and due(r[0])]
    for r in todo[:SUBFORM_PER_RUN]:
        try:
            form, note = subs_form(r[0], json.loads(r[7])[0])
        except urllib.error.HTTPError as e:
            form, note = ("dead", f"HTTP {e.code}") if e.code in (403, 404, 410) else ("unknown", f"HTTP {e.code}")
        except (ApiChanged, NotFound, OSError, ValueError, KeyError) as e:
            form, note = "unknown", f"{type(e).__name__}: {e}"[:200]
        done[form] = done.get(form, 0) + 1
        with db:
            db.execute("INSERT OR REPLACE INTO subforms VALUES (?,?,?,?)", (r[0], form, note, now))
    return {"checked": done, "left": max(0, len(todo) - SUBFORM_PER_RUN)}


def index_titles():
    """The index as search()-like dicts (+ dub, names, seen {episode: time}), re-read when the file changes;
    None when there is none yet (the callers then ask anibel live)."""
    try:
        mtime = os.stat(INDEX).st_mtime
    except OSError:
        return None
    with _ix_lock:
        if _ix["mtime"] == mtime:
            return _ix["titles"]
    try:
        db = sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT slug, media_type, content_type, kind, year, title, dub, sub FROM titles").fetchall()
            seen = db.execute("SELECT slug, episode, seen FROM dubs").fetchall()
            try:
                forms = dict(db.execute("SELECT slug, form FROM subforms").fetchall())
            except sqlite3.OperationalError:  # an index from before the subforms table
                forms = {}
        finally:
            db.close()
    except sqlite3.Error as e:
        print(f"index: {e}", file=sys.stderr, flush=True)
        return None
    by_slug = {}
    for slug, ep, t in seen:
        by_slug.setdefault(slug, {})[ep] = t
    titles = []
    for slug, mt, ct, kind, year, title, dub, sub in rows:
        title, dub, sub = json.loads(title), json.loads(dub), json.loads(sub)
        names = {nz_norm(c) for c in [title.get("en"), title.get("be"), title.get("ru"), *(title.get("alt") or []), slug] if c} - {""}
        titles.append({"slug": slug, "mediaType": mt, "kind": kind, "contentType": ct, "year": year, "title": title,
                       "dubEpisodes": len(dub), "subEpisodes": len(sub), "dub": dub, "names": sorted(names),
                       "seen": by_slug.get(slug, {}), "subsForm": forms.get(slug)})
    with _ix_lock:
        _ix.update(mtime=mtime, titles=titles)
    return titles


def index_search(titles, q, limit):
    """Titles with a name (en/be/ru/alt/slug) that has a word starting with each word of q, in any order. Exact
    names first, then names starting with q, then the rest; more dubbed episodes first within each."""
    full = nz_norm(q)
    words = full.split()
    if not words:
        return []
    hits = []
    for t in titles:
        split = [n.split() for n in t["names"]]
        if any(all(any(w.startswith(x) for w in n) for x in words) for n in split):
            rank = 0 if full in t["names"] else 1 if any(n.startswith(full) for n in t["names"]) else 2
            hits.append((rank, -t["dubEpisodes"], t["slug"], t))
    hits.sort(key=lambda h: h[:3])
    return [h[3] for h in hits[:limit]]


def find(q, limit):
    """Title search for the feed: the local index when there is one, else anibel's own search."""
    titles = index_titles()
    return index_search(titles, q, limit) if titles else search(q, limit)


# ---- newznab: anibel as a Prowlarr indexer (anibel-newznab.service) -------------
#
# A read-only Newznab feed on 127.0.0.1, added to Prowlarr as "Generic Newznab" (declarr), which syncs it
# to Sonarr. One release per dubbed episode, titled so Sonarr's parser gets series, SxxEyy and quality,
# with the group "-anibel" (the arrs know no Belarusian; a custom format can match the group).
# Films too (category 2000, Prowlarr syncs those to Radarr): searched by title only, one release per dubbed film,
# 'Name.Year.1080p...-anibel'. Profiles never upgrade, so a film already in the library is never replaced.
# The .nzb behind each link only names slug + episode; the download side is a separate step.

NZ_CAT = 5000
NZ_MOVIES = 2000
NZ_CACHE = 6 * 3600  # per-title details (one media + one player call); anibel changes slowly
NZ_RSS = 50  # latest dub updates in the RSS feed
SEASON = re.compile(r"^(.*?)[\s:-]*(?:(\d+)(?:st|nd|rd|th)?[\s-]+season|(?:season|sezon)[\s-]+(\d+))\s*$", re.I)
_nz_cache = {}
_nz_lock = threading.Lock()


# A bare trailing season: 'One Punch Man 2', 'Overlord II'. Not 'Mob Psycho 100' (2-30 only), 'Spy x Family
# Part 2' (TVDB: same season), 'Kaiju No. 8'. V and X are left out (titles, not numerals, as often as not).
BARE_SEASON = re.compile(r"^(.*?\S)[\s:-]+(?:(\d{1,2})|(II|III|IV|VI|VII|VIII|IX))\s*$")
NOT_SEASON = re.compile(r"(?:\bpart|\bvol\.?|\bno\.?|\bmovie|\bepisode|\bep\.?|#)$", re.I)
PART = re.compile(r"\bpart[\s-]+\d+\s*$", re.I)
ROMAN = {"II": 2, "III": 3, "IV": 4, "VI": 6, "VII": 7, "VIII": 8, "IX": 9}


def _season_of(name):
    """name -> (name without its season suffix, season) or None."""
    m = SEASON.match(name)
    if m:
        return m.group(1).strip(), int(m.group(2) or m.group(3))
    m = BARE_SEASON.match(name)
    if m and not NOT_SEASON.search(m.group(1)):
        n = int(m.group(2)) if m.group(2) else ROMAN[m.group(3)]
        if 2 <= n <= 30:
            return m.group(1).strip(" :-"), n
    return None


def nz_name_season(title_en, slug, alts=()):
    """'Fallout 2 season' -> ('Fallout', 2); 'Kusuriya no Hitorigoto 3rd Season' -> (.., 3); 'One Punch Man 2' ->
    ('One Punch Man', 2). Else the first alt title that names a season ('Kaguya-sama: Love is War Season 2'),
    keeping the English name; else (title, 1). 'Part 2' stays season 1, alts unasked (TVDB: same season)."""
    name = (title_en or slug).strip()
    hit = _season_of(name)
    if hit:
        return hit
    if PART.search(name):
        return name, 1
    for alt in alts or ():
        hit = _season_of(str(alt).strip())
        if hit:
            return name, hit[1]
    return name, 1


def drive_video(file_id):
    """(height, codec) of a Drive file's video, from its header: ffprobe reads the first MBs over HTTP, not
    the whole file. (0, None) if that fails. Runs in anibel-newznab (sandboxed), not as the caller."""
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-rw_timeout", "20000000", "-user_agent", UA, "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,height", "-of", "json", DRIVE_DOWNLOAD.format(file_id)],
                           capture_output=True, text=True, timeout=60)
        s = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
        return int(s.get("height") or 0), s.get("codec_name")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0, None


def nz_title(slug):
    """slug -> {kind, name, season, year, dubbed: [int episode], res, size} (cached). A film: season 1, episode 1."""
    with _nz_lock:
        hit = _nz_cache.get(slug)
        if hit and time.time() - hit[0] < NZ_CACHE:
            return hit[1]
    m = media(slug)
    kind = kind_of(m.get("contentType"), m.get("episodes"))
    if kind not in ("series", "film"):
        info = None
    else:
        dub = [e for e in need(m, "episodes", list, f"media {slug}") if e.get("type") == "dub"]
        eps = sorted({int(e["episode"]) for e in dub if isinstance(e.get("episode"), (int, float)) and e["episode"] == int(e["episode"])})
        info = None
        if eps:
            src = source_of(next(e for e in dub if e["episode"] == eps[0]), slug)
            d = details(src)
            t = m.get("title") or {}
            # be/ru too: 'Магічная бітва 3' is the only place Jujutsu Kaisen: Shimetsu Kaiyuu says season 3
            name, season = nz_name_season(t.get("en"), slug, [*(t.get("alt") or []), t.get("be") or "", t.get("ru") or ""])
            height = int(d["video"].split("x")[1]) if d.get("video") else 0
            codec = "H.264"  # anibel's HLS
            if not height and src["host"] == "drive":  # Drive: anibel gives no resolution; Sonarr needs one
                height, vcodec = drive_video(src["id"])
                codec = "HEVC" if vcodec == "hevc" else codec
            m_res = re.search(r"\b(2160|1080|720|576|480)p\b", d.get("sourceName") or "")
            height = height or (int(m_res.group(1)) if m_res else 0)
            res = "2160p" if height >= 2000 else "1080p" if height >= 1000 else "720p" if height >= 700 else "480p"
            extra = 128_000 * max(len(d.get("audio") or [1]) - 1, 0)  # each further audio track, roughly
            size = d.get("size") or int((d.get("duration") or 1440) * ((d.get("bandwidth") or 1_500_000) + extra) / 8)
            if kind == "film":
                name, season = (t.get("en") or slug).strip(), 1
            info = {"kind": kind, "name": name, "season": season, "year": m.get("year"), "dubbed": eps, "res": res,
                    "codec": codec, "size": size}
    with _nz_lock:
        _nz_cache[slug] = (time.time(), info)
    return info


def nz_release(slug, info, ep):
    dotted = re.sub(r"[^\w]+", ".", info["name"]).strip(".")
    film = info.get("kind") == "film"
    where = f"{info['year']}" if film else f"S{info['season']:02d}E{ep:02d}"
    return {
        "id": f"{slug}|{ep}",
        "title": f"{dotted}.{where}.{info['res']}.WEB-DL.AAC.{info['codec']}-anibel",
        "size": info["size"],
        "cat": NZ_MOVIES if film else NZ_CAT,
    }


def nz_search(q, season, ep):
    out = []
    for hit in find(q, 20):
        if hit["kind"] != "series" or not hit["dubEpisodes"]:
            continue
        info = nz_title(hit["slug"])
        if not info or (season is not None and info["season"] != season):
            continue
        out += [nz_release(hit["slug"], info, n) for n in info["dubbed"] if ep is None or n == ep]
    return out


TRAILING_YEAR = re.compile(r"^(.*\S)\s+\(?((?:19|20)\d\d)\)?$")


def nz_film_search(q):
    """Radarr's search, by title (+ year): dubbed anibel films with a title (en/be/ru/alt) equal to it, not
    anibel's fuzzy hits. Releases are named after the searched title (anime films are under their romaji title
    on anibel: Kimi no Na wa. = Your Name), with its year when anibel's is within a year of it."""
    m = TRAILING_YEAR.match(q)
    name, year = (m.group(1), int(m.group(2))) if m else (q, None)
    want, out, seen = nz_norm(name), [], set()
    # 'Frozen 2': anibel's search ranks every '... 2' above it; 'Frozen' finds it
    bare = re.match(r"^(.*\S)\s+\d{1,2}$", name)
    for hit in find(name, 20) + (find(bare.group(1), 20) if bare else []):
        if hit["slug"] in seen or hit["kind"] != "film" or not hit["dubEpisodes"]:
            continue
        seen.add(hit["slug"])
        t = hit["title"]
        if want not in {nz_norm(c) for c in [t.get("en"), t.get("be"), t.get("ru"), *(t.get("alt") or [])] if c}:
            continue
        info = nz_title(hit["slug"])
        if not info or not isinstance(info["year"], int) or (year and abs(info["year"] - year) > 1):
            continue
        out += [nz_release(hit["slug"], {**info, "name": name, "year": year or info["year"]}, e) for e in info["dubbed"][:1]]
    return out


TVMAZE = "https://api.tvmaze.com"
_nz_names = {}


def nz_norm(s):
    return " ".join(re.findall(r"\w+", (s or "").lower()))


def nz_tvdb_names(tvdbid):
    """TVDB id -> (its English title, [title + aliases]) from TVmaze (public, no key); (None, []) if unknown."""
    with _nz_lock:
        hit = _nz_names.get(tvdbid)
        if hit and time.time() - hit[0] < NZ_CACHE:
            return hit[1]
    try:
        show = json.loads(request(f"{TVMAZE}/lookup/shows?thetvdb={tvdbid}")[0])
        akas = json.loads(request(f"{TVMAZE}/shows/{int(show['id'])}/akas")[0])
        names = (show["name"], [show["name"]] + [a["name"] for a in akas if isinstance(a, dict) and a.get("name")])
    except (ApiChanged, ValueError, KeyError, TypeError) as e:
        print(f"tvmaze: tvdb {tvdbid}: {e}", file=sys.stderr, flush=True)
        names = (None, [])
    with _nz_lock:
        _nz_names[tvdbid] = (time.time(), names)
    return names


def nz_by_tvdb(tvdbid, season, ep):
    """Sonarr's search by TVDB id: anibel titles whose name (season suffix stripped) equals the show's title or
    an alias (anime are usually under their romaji title on anibel, e.g. Nige Jouzu no Wakagimi = The Elusive
    Samurai). Releases are named after the TVDB title, so Sonarr maps them without its own alias lookup."""
    canon, names = nz_tvdb_names(tvdbid)
    if not names:
        return None
    want = {nz_norm(n) for n in names} - {""}
    seen, out = set(), []
    for n in names:
        for hit in find(n, 20):
            if hit["slug"] in seen or hit["kind"] != "series" or not hit["dubEpisodes"]:
                continue
            seen.add(hit["slug"])
            t = hit["title"]
            if not any(nz_norm(nz_name_season(c, hit["slug"])[0]) in want for c in [t.get("en"), t.get("be"), t.get("ru"), *(t.get("alt") or [])] if c):
                continue
            info = nz_title(hit["slug"])
            if not info or (season is not None and info["season"] != season):
                continue
            out += [{**nz_release(hit["slug"], {**info, "name": canon}, e), "tvdbid": tvdbid} for e in info["dubbed"] if ep is None or e == ep]
    return out


def nz_index_recent(kind, n):
    """RSS from the local index: releases for the newest dubbed episodes (films: the film) of this kind, dated when
    the index first saw them (the first crawl's baseline: anibel's release date, where it has one). None without
    an index or with nothing dated yet (then anibel's updates list, as before)."""
    titles = index_titles()
    rows = sorted(((t["seen"][e], t["slug"], e) for t in titles or () if t["kind"] == kind
                   for e in t["dub"] if t["seen"].get(e)), reverse=True)[:n]
    if not rows:
        return None

    def details(slug):
        try:
            return nz_title(slug)
        except (ApiChanged, NotFound) as e:  # gone from anibel since the crawl
            print(f"rss: {slug}: {e}", file=sys.stderr, flush=True)
            return None
    slugs = sorted({s for _, s, _ in rows})
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as ex:
        info = dict(zip(slugs, ex.map(details, slugs)))
    out = []
    for seen, slug, e in rows:
        i = info[slug]
        if i and i["kind"] == kind and e in i["dubbed"] and (kind == "series" or isinstance(i["year"], int)):
            out.append({**nz_release(slug, i, e), "date": seen})
    return out


def nz_recent():
    rss = nz_index_recent("series", NZ_RSS)
    if rss is not None:
        return rss
    reply = gql("query($n:Int!){getUpdatesList(offset:0,limit:$n,type:DUB){docs{slug mediaType contentType num released}}}", n=NZ_RSS)
    if reply.get("errors"):
        raise ApiChanged(f"getUpdatesList: {reply['errors'][0].get('message')}")
    docs = need(need(reply["data"], "getUpdatesList", dict, "getUpdatesList"), "docs", list, "getUpdatesList")
    out = []
    for d in docs:
        if d.get("mediaType") not in MEDIA_TYPES or kind_of(d.get("contentType")) != "series" or not isinstance(d.get("num"), int):
            continue
        info = nz_title(d["slug"])
        if info and info["kind"] == "series" and d["num"] in info["dubbed"]:  # kind: a one-episode cartoon is a film
            out.append({**nz_release(d["slug"], info, d["num"]), "date": (d.get("released") or 0) / 1000})
    return out


def nz_recent_films(n=5):
    """A film query without a title: Radarr's RSS, and its indexer test (it refuses an indexer
    that returns nothing). From the local index; without one, a few dubbed films from the top of anibel's cinema list."""
    rss = nz_index_recent("film", NZ_RSS)
    if rss is not None:
        return rss
    reply = gql("query{getMediaList(offset:0,limit:40,mediaType:cinema){docs{slug contentType episodes{type episode}}}}")
    if reply.get("errors"):
        raise ApiChanged(f"getMediaList: {reply['errors'][0].get('message')}")
    docs = need(need(reply["data"], "getMediaList", dict, "getMediaList"), "docs", list, "getMediaList")
    out = []
    for d in docs:
        eps = d.get("episodes") or []
        if kind_of(d.get("contentType"), eps) != "film" or not any(e.get("type") == "dub" for e in eps):
            continue
        info = nz_title(d["slug"])
        if info and info["kind"] == "film" and isinstance(info["year"], int):
            out.append(nz_release(d["slug"], info, info["dubbed"][0]))
        if len(out) >= n:
            break
    return out


def nz_caps():
    return ('<?xml version="1.0" encoding="UTF-8"?><caps><server title="anibel"/><limits max="100" default="100"/>'
            '<searching><search available="yes" supportedParams="q"/><tv-search available="yes" supportedParams="q,season,ep,tvdbid"/>'
            '<movie-search available="yes" supportedParams="q"/></searching>'
            f'<categories><category id="{NZ_MOVIES}" name="Movies"/><category id="{NZ_CAT}" name="TV"/></categories></caps>')


def nz_feed(items, base):
    from email.utils import formatdate
    from xml.sax.saxutils import escape, quoteattr
    rows = []
    for it in items:
        link = f"{base}/api?t=get&id={urllib.parse.quote(it['id'], safe='')}"
        tvdb = f"<newznab:attr name=\"tvdbid\" value=\"{it['tvdbid']}\"/>" if it.get("tvdbid") else ""
        rows.append(
            f"<item><title>{escape(it['title'])}</title><guid isPermaLink=\"false\">anibel-{escape(it['id'])}</guid>"
            f"<link>{escape(link)}</link><pubDate>{formatdate(it.get('date') or time.time())}</pubDate>"
            f"<enclosure url={quoteattr(link)} length=\"{it['size']}\" type=\"application/x-nzb\"/>"
            f"<newznab:attr name=\"category\" value=\"{it.get('cat', NZ_CAT)}\"/><newznab:attr name=\"size\" value=\"{it['size']}\"/>{tvdb}</item>")
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">'
            f'<channel><title>anibel</title><newznab:response offset="0" total="{len(items)}"/>{"".join(rows)}</channel></rss>')


def nz_nzb(rid):
    """The 'download': a minimal valid NZB that names the anibel slug + episode for the download client."""
    from xml.sax.saxutils import escape
    slug, _, ep = rid.partition("|")
    if not SLUG.match(slug) or not ep.isdigit():
        raise NotFound(f"bad release id {rid!r}")
    info = nz_title(slug)
    if not info or int(ep) not in info["dubbed"]:
        raise NotFound(f"{slug} has no dubbed episode {ep}")
    title = nz_release(slug, info, int(ep))["title"]
    return ('<?xml version="1.0" encoding="UTF-8"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><head>'
            f'<meta type="name">{escape(title)}</meta><meta type="anibel-slug">{escape(slug)}</meta><meta type="anibel-episode">{ep}</meta></head>'
            f'<file poster="anibel" date="0" subject="{escape(title)}"><groups><group>anibel</group></groups>'
            f'<segments><segment bytes="1" number="1">{escape(slug)}-{ep}@anibel</segment></segments></file></nzb>')


def serve_newznab(port):
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # path only: Prowlarr may put an apikey in the query
            print(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}", file=sys.stderr, flush=True)

        def reply(self, code, body, ctype="application/xml"):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def error(self, code, text):
            from xml.sax.saxutils import quoteattr
            self.reply(200, f'<?xml version="1.0" encoding="UTF-8"?><error code="{code}" description={quoteattr(text[:300])}/>')

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path.rstrip("/") not in ("/api", ""):
                return self.reply(404, "not found", "text/plain")
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            t = qs.get("t", "")
            base = f"http://{self.headers.get('Host') or f'127.0.0.1:{port}'}"
            try:
                cat = {int(c) for c in qs.get("cat", "").split(",") if c.isdigit()}
                if t == "caps":
                    return self.reply(200, nz_caps())
                if t == "get":
                    return self.reply(200, nz_nzb(qs.get("id", "")), "application/x-nzb")
                if t not in ("search", "tvsearch", "movie"):
                    return self.error(202, f"function {t!r} not available")
                films = not cat or any(c // 1000 == NZ_MOVIES // 1000 for c in cat)
                tv = not cat or any(c // 1000 == NZ_CAT // 1000 for c in cat)
                q = qs.get("q", "").strip()
                if t == "movie" or (t == "search" and films and not tv):  # films: by title; no title: a few recent
                    return self.reply(200, nz_feed((nz_film_search(q) if q else nz_recent_films()) if films else [], base))
                if not tv:
                    return self.reply(200, nz_feed([], base))
                if t == "search" and q and films:  # no category: series and films
                    return self.reply(200, nz_feed((nz_search(q, None, None) + nz_film_search(q))[:100], base))
                season = int(qs["season"]) if qs.get("season", "").isdigit() else None
                ep = int(qs["ep"]) if qs.get("ep", "").isdigit() else None
                tvdbid = int(qs["tvdbid"]) if qs.get("tvdbid", "").isdigit() else None
                items = nz_by_tvdb(tvdbid, season, ep) if tvdbid else None
                if items is None:  # no TVDB id, or TVmaze doesn't know it: by title (Sonarr sends q too), else RSS
                    items = nz_search(q, season, ep) if q else [] if tvdbid else nz_recent()
                off, lim = int(qs.get("offset") or 0), min(int(qs.get("limit") or 100), 100)
                self.reply(200, nz_feed(items[off:off + lim], base))
            except NotFound as e:
                self.error(300, str(e))
            except (ApiChanged, ValueError) as e:
                self.error(900, f"anibel: {e}")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"anibel newznab on 127.0.0.1:{port}", file=sys.stderr, flush=True)
    srv.serve_forever()


# ---- output ---------------------------------------------------------------


def hms(sec):
    if sec is None:
        return "?"
    sec = int(round(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def print_search(hits):
    if not hits:
        print("no anime or cinema found")
        return
    for h in hits:
        t = h["title"]
        form = f" (subs: {h['subsForm']})" if h.get("subsForm") else ""
        print(f"{h['slug']}  [{h['mediaType']}/{h['kind']}, {h['year']}]  dub {h['dubEpisodes']} / sub {h['subEpisodes']} eps{form}")
        print(f"    {t.get('en') or '-'} | {t.get('be') or '-'}" + (f" | alt: {'; '.join(t['alt'])}" if t.get("alt") else ""))


def print_show(s):
    t = s["title"]
    print(f"{t.get('en') or s['slug']} | {t.get('be')}  [{s['mediaType']}/{s['kind']}, {s['year']}, {s['status']}]  slug {s['slug']}")
    if t.get("alt"):
        print(f"alt: {'; '.join(t['alt'])}")
    eps = s["episodes"]
    print(f"episodes: {len(eps)} (dub {sum(e['dub'] for e in eps)}, sub {sum(e['sub'] for e in eps)})")
    print(f"{'ep':>4}  {'dub':3} {'sub':3} {'host':5} {'audio':11} {'subs':4} {'duration':>8}  source")
    for e in eps:
        s0 = e["sources"][0]  # the dub source when there is one
        audio = ",".join(s0["audio"]) if s0.get("audio") else ("bel?" if s0["host"] == "drive" and e["dub"] else "?")
        subs = "ass" if any(x.get("subtitles") for x in e["sources"]) else ("file" if any(x["type"] == "sub" and x["host"] == "drive" for x in e["sources"]) else "-")
        name = s0.get("sourceName") or s0.get("url") or ""
        if s0.get("size"):
            name += f" ({s0['size'] / 1e9:.2f} GB)"
        print(f"{e['episode']:>4}  {'yes' if e['dub'] else '-':3} {'yes' if e['sub'] else '-':3} {s0['host'][:5]:5} {audio:11} {subs:4} {hms(s0.get('duration')):>8}  {name}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="anibel", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("search", help="find anime/cinema by title (en, be, ru, alt)")
    a.add_argument("query", nargs="+")
    a.add_argument("--limit", type=int, default=20)
    a.add_argument("--local", action="store_true", help="search the local index (any word order, word prefixes) instead of anibel's search")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("show", help="one title: episodes, dub/sub, host, audio languages, durations")
    a.add_argument("slug")
    a.add_argument("--episodes", help="e.g. 1-3,5 (default: all)")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("fetch", help="download dubbed episodes/film into the staging dir (runs in anibel-fetch.service)")
    a.add_argument("slug")
    a.add_argument("--episodes", help="e.g. 1-3,5 (default: all dubbed)")
    a.add_argument("--audio-only", action="store_true", help="one .mka per episode: bel audio first (default), then the original audio; no video or subs")
    a.add_argument("--subs", action="store_true", help="titles anibel only subtitles: one <name>.bel-subs.mka per episode, "
                   "the Belarusian subtitles (+fonts) and the original audio (langrepack syncs on it); no video")
    a.add_argument("--out", help=f"folder under {STAGING} (default: <slug>)")
    a.add_argument("--no-wait", action="store_true", help="queue and return; follow with `anibel status`")
    a = sub.add_parser("status", help="recent fetch requests, or follow one")
    a.add_argument("id", nargs="?")
    a.add_argument("--limit", type=int, default=10)
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("add", help="fetch, then import into Sonarr/Radarr (never replaces a library file), Plex scan, langrepack enqueue")
    a.add_argument("slug")
    a.add_argument("--episodes", help="e.g. 1-4 (default: all dubbed)")
    a.add_argument("--root", choices=sorted(SERIES_ROOTS), help="series: Sonarr root if it has to be added (ask the user)")
    a.add_argument("--tvdb", type=int, help="series: TVDB id (arr-tools sonarr.lookup --term ...)")
    a.add_argument("--season", type=int, default=1, help="series: Sonarr season of this anibel slug (default 1)")
    a.add_argument("--offset", type=int, default=0, help="series: Sonarr episode = anibel episode + offset")
    a.add_argument("--profile", default=DEFAULT_PROFILE, help=f"series: Sonarr profile if it has to be added (default {DEFAULT_PROFILE})")
    a.add_argument("--tmdb", type=int, help="film: TMDB id (must already be in Radarr)")
    a = sub.add_parser("rm", help="delete a folder under the staging dir (done by the worker, which owns the files)")
    a.add_argument("folder", help=f"folder name under {STAGING}, e.g. a slug, or .work/<name> (segments kept for a resume)")
    a = sub.add_parser("index", help=f"(anibel-index.service only) crawl the catalogue into {INDEX}")
    a.add_argument("--json", action="store_true")
    sub.add_parser("work", help="(anibel-fetch.service only) run the queued fetch requests")
    a = sub.add_parser("serve-newznab", help="(anibel-newznab.service only) Newznab feed for Prowlarr on 127.0.0.1")
    a.add_argument("--port", type=int, default=9697)
    args = p.parse_args(argv)
    try:
        if args.cmd == "search":
            q = " ".join(args.query)
            if args.local:
                titles = index_titles()
                if titles is None:
                    raise NotFound(f"no local index at {INDEX} yet (anibel-index.timer crawls hourly)")
                res = [{k: v for k, v in t.items() if k not in ("dub", "names", "seen")} for t in index_search(titles, q, args.limit)]
            else:
                res = search(q, args.limit)
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_search(res)
        elif args.cmd == "show":
            res = show(args.slug, parse_episodes(args.episodes))
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_show(res)
        elif args.cmd == "fetch":
            if args.subs and args.audio_only:
                raise SystemExit("anibel fetch: --subs or --audio-only, not both")
            rid = enqueue(args.slug, args.episodes, args.audio_only, args.out, subs_only=args.subs)
            print(f"queued {rid}" + ("; follow: anibel status " + rid if args.no_wait else ""), flush=True)
            if not args.no_wait:
                return 0 if follow(rid)["state"] == "done" else 1
        elif args.cmd == "add":
            if not args.tmdb and not args.root:
                raise SystemExit("anibel add: series need --root Kids|Regular (ask the user), films --tmdb")
            add(args)
        elif args.cmd == "rm":
            rid = enqueue(None, None, False, args.folder, op="rm")
            return 0 if follow(rid, quiet=True)["state"] == "done" else 1
        elif args.cmd == "status":
            if args.id:
                return 0 if follow(args.id)["state"] == "done" else 1
            res = status_list(args.limit)
            if args.json:
                json.dump(res, sys.stdout, ensure_ascii=False, indent=1)
            for r in [] if args.json else res:
                print(f"{r['id']}  {r['state']:7} {r.get('op') or 'fetch'} {r['slug']} eps {r['episodes'] or 'all'}{' audio-only' if r['audioOnly'] else ''}  {len(r['files'])} file(s)")
                print(f"    {r['progress'] or r['last'] or ''}")
        elif args.cmd == "index":
            res = crawl()
            forms = f"; subs forms checked {json.dumps(res['subforms']['checked'])}, {res['subforms']['left']} left"
            json.dump(res, sys.stdout, indent=1) if args.json else print(f"index: {res['titles']} titles " + json.dumps(res["kinds"]) + (" (baseline)" if res["baseline"] else f", {res['newDubbed']} newly dubbed episode(s)") + forms)
        elif args.cmd == "serve-newznab":
            serve_newznab(args.port)
        elif args.cmd == "work":
            return work()
        if getattr(args, "json", False):
            print()
    except AddError as e:
        print(f"anibel add: {e}", file=sys.stderr)
        return 1
    except NotFound as e:
        print(f"anibel: {e}", file=sys.stderr)
        return 1
    except ApiChanged as e:
        print(f"anibel: unexpected answer from anibel (site/API changed or down): {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
