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
import stat
import subprocess
import sys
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


def kind_of(content_type):
    return "film" if (content_type or "").lower() in FILM_CONTENT_TYPES else "series"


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
            "kind": kind_of(m.get("contentType")),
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
    if res == 2 and m:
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
    subs = [s.get("path") for s in (v.get("subtitles") or []) if isinstance(s, dict) and s.get("path")]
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
            video.append((int(a["RESOLUTION"].split("x")[1]), a["RESOLUTION"], uri.strip()))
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
        "kind": kind_of(m.get("contentType")),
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


def enqueue(slug, episodes, audio_only, out, op="fetch"):
    """op fetch: download; op rm: the worker deletes folder `out` (the caller can't: its files are the worker's)."""
    if op == "rm":
        folder = out_dir("-", out)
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
            if st.st_mode & 0o2070 != 0o2070 or st.st_gid != grp.getgrnam(GROUP).gr_gid:
                raise SystemExit(f"{d}: must be group {GROUP}, mode 2775 (setgid, group-writable) so the worker can write; "
                                 f"is {grp.getgrgid(st.st_gid).gr_name} {stat.S_IMODE(st.st_mode):o}. Fix by hand, or ask the user.")
    finally:
        os.umask(old)
    rid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    req = {"id": rid, "op": op, "slug": slug, "episodes": episodes, "audioOnly": audio_only,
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
        self.st = {"id": rid, "request": req, "state": "running", "lines": [], "files": [], "progress": None}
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
                        "format=duration:stream=index,codec_type,codec_name:stream_tags=language",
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


def mux_args(inputs, audio, subs):
    """inputs: [path]; audio: [(input, stream, lang)] bel first; subs: [(input, stream, lang, title)]. Video from input 0."""
    args = []
    for p in inputs:
        args += ["-i", p]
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
        return meta["slug"]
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
    orig = [] if audio_only else [r for r in src["renditions"] if r["language"] not in ("bel", "be")]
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
    if audio_only:
        ffmpeg(["-i", os.path.join(work, tracks[0][0] + ".mp4"), "-map", "0:a:0", "-map_metadata", "-1", "-c", "copy",
                "-metadata:s:a:0", "language=bel", "-disposition:a:0", "default"], dest)
        return
    inputs = [os.path.join(work, n + ".mp4") for n, _ in tracks] + [p for p, _ in subs]
    audio = [(i, "a:0", lang3(r["language"])) for i, r in enumerate(bel + orig, 1)]
    sub = [(len(tracks) + k, "s:0", "bel", title) for k, (_, title) in enumerate(subs)]
    ffmpeg(mux_args(inputs, audio, sub), dest)


def fetch_drive(src, work, dest, audio_only, label, status):
    raw = os.path.join(work, "drive.mkv")
    if not os.path.exists(raw):
        status.progress(f"{label}: downloading Drive file {src.get('sourceName')} ({(src.get('size') or 0) / 1e9:.2f} GB)")
        get_bytes(DRIVE_DOWNLOAD.format(src["id"]), raw)
    if src.get("size") and os.path.getsize(raw) != src["size"]:
        os.remove(raw)
        raise RuntimeError(f"{label}: Drive file size {os.path.getsize(raw)} != {src['size']}; removed, retry")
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
    if audio_only:
        ffmpeg(["-i", raw, "-map", f"0:{bel['index']}", "-map_metadata", "-1", "-c", "copy",
                "-metadata:s:a:0", "language=bel", "-disposition:a:0", "default"], dest)
        return
    rest = [(0, str(s["index"]), lang3((s.get("tags") or {}).get("language"))) for s in audio if s is not bel]
    subs = [(0, str(s["index"]), lang3((s.get("tags") or {}).get("language")), None) for s in streams if s["codec_type"] == "subtitle"]
    args = mux_args([raw], [(0, str(bel["index"]), "bel")] + rest, subs)
    ffmpeg(args + ["-map", "0:t?"], dest)  # keep font attachments for .ass


def check_output(dest, audio_only, want_duration, label):
    info = probe(dest)
    streams = info["streams"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if not audio or lang3((audio[0].get("tags") or {}).get("language")) != "bel":
        raise RuntimeError(f"{label}: output's first audio track is not bel")
    if not audio_only and not any(s["codec_type"] == "video" for s in streams):
        raise RuntimeError(f"{label}: output has no video")
    got = float(info["format"].get("duration") or 0)
    if want_duration and abs(got - want_duration) > 5:
        raise RuntimeError(f"{label}: duration {got:.0f} s, anibel says {want_duration:.0f} s")
    return got


def run_request(req, status):
    slug = req["slug"]
    meta = show(slug, parse_episodes(req["episodes"]))
    out = out_dir(slug, os.path.relpath(req["out"], STAGING))
    ext = ".mka" if req["audioOnly"] else ".mkv"
    eps = [e for e in meta["episodes"] if e["dub"]]
    skipped = [e["episode"] for e in meta["episodes"] if not e["dub"]]
    if skipped:
        status.line(f"no Belarusian dub, skipped: episodes {','.join(map(str, skipped))}")
    if not eps:
        raise RuntimeError("nothing to fetch: no dubbed episodes in the selection")
    os.makedirs(out, exist_ok=True)
    files, failed = [], []
    for i, e in enumerate(eps, 1):
        n = e["episode"]
        label = f"[{i}/{len(eps)}] ep {n}" if meta["kind"] == "series" else meta["slug"]
        dest = os.path.join(out, episode_name(meta, n) + ext)
        if os.path.exists(dest):
            status.line(f"{label}: already there: {os.path.basename(dest)}")
            files.append(dest)
            continue
        src = next(s for s in e["sources"] if s["type"] == "dub")
        work = os.path.join(WORK, f"{slug}-{n}-{'a' if req['audioOnly'] else 'f'}")
        try:
            free_ok()
            os.makedirs(work, exist_ok=True)
            t0 = time.time()
            if src["host"] == "hls":
                fetch_hls(src, work, dest, req["audioOnly"], label, status)
            elif src["host"] == "drive":
                fetch_drive(src, work, dest, req["audioOnly"], label, status)
            else:
                raise ApiChanged(f"{label}: unknown host {src['host']} ({src.get('url')})")
            dur = check_output(dest, req["audioOnly"], src.get("duration"), label)
            shutil.rmtree(work)
            size = os.path.getsize(dest)
            status.line(f"{label}: ok {os.path.basename(dest)} ({size / 1e9:.2f} GB, {hms(dur)}, {time.time() - t0:.0f} s)")
            files.append(dest)
        except (ApiChanged, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            status.line(f"{label}: FAILED: {e}  (rerun the same fetch to resume)")
            failed.append(n)
            if isinstance(e, ApiChanged) or "free on the media disk" in str(e):
                break  # everything after would fail the same way
    return files, failed


def work():
    """Service entry: run every queued request, oldest first; always take it out of the queue."""
    if not os.path.isdir(QUEUE):
        return 0
    for name in sorted(os.listdir(QUEUE)):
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
                folder = out_dir("-", os.path.relpath(req["out"], STAGING))
                shutil.rmtree(folder)
                status.line(f"removed {folder}")
                status.finish("done")
            except (OSError, SystemExit) as e:
                status.line(f"FAILED: rm: {e}")
                status.finish("failed")
            continue
        status.line(f"start: {req['slug']} episodes {req['episodes'] or 'all'}{' audio only' if req['audioOnly'] else ''} -> {req['out']}")
        try:
            files, failed = run_request(req, status)
        except (ApiChanged, NotFound, RuntimeError, OSError, SystemExit) as e:
            status.line(f"FAILED: {e}")
            status.finish("failed")
            continue
        status.line(f"{'done' if not failed else 'FAILED'}: {len(files)} file(s) in {req['out']}" + (f"; failed episodes {','.join(map(str, failed))}" if failed else ""))
        status.finish("failed" if failed else "done", files)
    return 0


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
        print(f"{h['slug']}  [{h['mediaType']}/{h['kind']}, {h['year']}]  dub {h['dubEpisodes']} / sub {h['subEpisodes']} eps")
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
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("show", help="one title: episodes, dub/sub, host, audio languages, durations")
    a.add_argument("slug")
    a.add_argument("--episodes", help="e.g. 1-3,5 (default: all)")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("fetch", help="download dubbed episodes/film into the staging dir (runs in anibel-fetch.service)")
    a.add_argument("slug")
    a.add_argument("--episodes", help="e.g. 1-3,5 (default: all dubbed)")
    a.add_argument("--audio-only", action="store_true", help="one .mka per episode with just the bel track")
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
    a.add_argument("folder", help=f"folder name under {STAGING}, e.g. a slug")
    sub.add_parser("work", help="(anibel-fetch.service only) run the queued fetch requests")
    args = p.parse_args(argv)
    try:
        if args.cmd == "search":
            res = search(" ".join(args.query), args.limit)
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_search(res)
        elif args.cmd == "show":
            res = show(args.slug, parse_episodes(args.episodes))
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_show(res)
        elif args.cmd == "fetch":
            rid = enqueue(args.slug, args.episodes, args.audio_only, args.out)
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
