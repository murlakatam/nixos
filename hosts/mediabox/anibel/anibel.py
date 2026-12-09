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
import json
import re
import sys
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
STREAM_LINE = re.compile(r"^#EXT-X-STREAM-INF:(.*)$", re.M)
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
    for line in STREAM_LINE.findall(master):
        a = {k: val.strip('"') for k, val in ATTR.findall(line)}
        if "RESOLUTION" in a:
            video.append(a["RESOLUTION"])
    if not audio or not video:
        raise ApiChanged(f"{master_url}: no audio renditions or video streams found")
    return {
        "duration": meta.get("duraction"),  # sic, the API's spelling
        "sourceName": v.get("title"),
        "master": master_url,
        "audio": [a["language"] for a in audio],
        "renditions": audio,
        "video": max(video, key=lambda r: int(r.split("x")[1]) if "x" in r else 0),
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
    args = p.parse_args(argv)
    try:
        if args.cmd == "search":
            res = search(" ".join(args.query), args.limit)
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_search(res)
        elif args.cmd == "show":
            res = show(args.slug, parse_episodes(args.episodes))
            json.dump(res, sys.stdout, ensure_ascii=False, indent=1) if args.json else print_show(res)
        if args.json:
            print()
    except NotFound as e:
        print(f"anibel: {e}", file=sys.stderr)
        return 1
    except ApiChanged as e:
        print(f"anibel: unexpected answer from anibel (site/API changed or down): {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
