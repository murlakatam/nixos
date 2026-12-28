"""baravik-index: a local catalogue of baravik.org release topics, because the forum's own search misses words.

Slice 1: crawl the media forums' listings and topic pages into SQLite + FTS5; search it from the CLI.
Slice 2: enrich: a language model normalises each new or retitled topic (English / original / Russian /
Belarusian titles, kind, year, season); the names are searchable too.
Slice 3: serve: a Torznab feed on 127.0.0.1 for Prowlarr, next to the Cardigann "Baravik" indexer (a fallback
for when the forum search misses). One item per topic, its newest magnet; titles end in " Baravik".
crawl walks each forum newest-first (listings are ordered by last post) and stops at the first page with
nothing new; a topic is (re)fetched when its last post changed. Every 7 days the walk covers all pages and
marks topics that vanished from the listings as gone. Resumable: an interrupted crawl continues next run.
Magnets on baravik carry public trackers only (checked 2026-12-12); the info hash is stored, and a tracker
URL with a query string (a passkey) is never stored.
"""
import argparse
import base64
import datetime
import email.utils
import http.server
import json
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape, quoteattr

from bs4 import BeautifulSoup

BASE = "https://baravik.org"
DB = os.environ.get("BARAVIK_INDEX_DB", "/var/lib/baravik-index/index.sqlite")
DELAY = float(os.environ.get("BARAVIK_INDEX_DELAY", "10"))  # seconds between requests: stay gentle
FULL_EVERY_DAYS = 7
FORUMS = {  # the media forums, as in prowlarr-definitions/baravik.yml
    8: "Фільмы на роднай мове",
    9: "Беларусьфільм",
    11: "Дакументалістыка",
    21: "Мультфільмы",
    26: "Серыялы",
    30: "Тэатр",
    31: "Беларускія субтытры",
}
AI_SOCKET = "/run/ai-ask.sock"  # ai-ask.nix holds the provider, model and credential
BATCH = 25  # topics per model call
MAX_CALLS = 100  # per enrich run: a cap on cost (~$0.01 per call), the backfill fits in one run
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
TRANSLIT = {
    "щ": "shch", "ё": "yo", "ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "ю": "yu", "я": "ya",
    "є": "ye", "ї": "yi", "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "з": "z",
    "і": "i", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ў": "u", "ф": "f", "ы": "y", "э": "e", "ъ": "", "ь": "", "’": "", "ʼ": "",
    "́": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
  id INTEGER PRIMARY KEY,
  forum INTEGER NOT NULL,
  title TEXT NOT NULL,
  lastpost TEXT NOT NULL,          -- from the listing (forum time, Minsk)
  fetched_lastpost TEXT,           -- lastpost when the topic pages were last read; NULL = never
  listed_at TEXT NOT NULL,         -- when a listing last showed it (UTC)
  gone INTEGER NOT NULL DEFAULT 0, -- vanished from the listings at the last full walk
  body TEXT,                       -- first post, plain text
  imdb TEXT                        -- tt ids linked from the first post, space-separated
);
CREATE TABLE IF NOT EXISTS magnets (
  topic INTEGER NOT NULL,
  post INTEGER NOT NULL,
  btih TEXT NOT NULL,              -- hex info hash
  trackers TEXT NOT NULL,          -- JSON list of tracker URLs without a query string
  PRIMARY KEY (topic, post)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS titles (  -- the model's reading of a topic title (slice 2)
  topic INTEGER PRIMARY KEY,
  title_src TEXT NOT NULL,         -- the forum title it was made from; a retitled topic is redone
  kind TEXT,                       -- movie | series | other
  year INTEGER,
  season INTEGER,
  title_en TEXT, title_orig TEXT, title_ru TEXT, title_be TEXT,
  alt TEXT,                        -- JSON list of other known names
  at TEXT NOT NULL
);
"""
FTS = 'CREATE VIRTUAL TABLE topics_fts USING fts5(title, title_lat, names, tokenize="unicode61 remove_diacritics 2")'
NAME_COLS = ("title_en", "title_orig", "title_ru", "title_be")
ENRICH_SCHEMA = {
    "type": "object",
    "required": ["items"],
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "required": ["topic", "kind", "year", "season", "title_en", "title_orig", "title_ru", "title_be", "alt"],
        "properties": {
            "topic": {"type": "integer"},
            "kind": {"type": "string", "enum": ["movie", "series", "other"]},
            "year": {"type": ["integer", "null"]},
            "season": {"type": ["integer", "null"]},
            "title_en": {"type": "string"},
            "title_orig": {"type": "string"},
            "title_ru": {"type": "string"},
            "title_be": {"type": "string"},
            "alt": {"type": "array", "items": {"type": "string"}},
        },
    }}},
}
ENRICH_PROMPT = """These are release topics from baravik.org, a Belarusian torrent forum of films, series, cartoons,
documentaries and theatre dubbed or subtitled in Belarusian. For each topic, from its forum title and the start
of its first post, identify the work and give:
- kind: movie (a single film, cartoon, documentary or play), series (a TV/web series or a season of one), other
- year: the work's (first) release year, or null
- season: the season number when the topic is one season of a series, else null
- title_en: the official English title (e.g. "Nausicaä of the Valley of the Wind" for "Kaze no Tani no Naushika")
- title_orig: the title in the original language, in its own script (for Japanese, the kanji/kana title;
  romaji goes into alt), or the English title for English-language works
- title_ru: the Russian release title
- title_be: the Belarusian title as the topic gives it
- alt: other well-known names (romanised original, earlier English titles, the Russian title transliterated)
Use the empty string (or null, [] ) when you don't know; never guess a title you are not sure of.
Strip quality, codec, year and season words from the titles.

"""


def log(msg):
    print(msg, flush=True)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def translit(s):
    return "".join(TRANSLIT.get(c, c) for c in s.lower())


class Site:
    def __init__(self, delay):
        self.delay, self.last, self.count = delay, 0.0, 0

    def get(self, path):
        for attempt in range(4):
            wait = self.last + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            self.count += 1
            try:
                req = urllib.request.Request(BASE + path, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                err = f"HTTP {e.code}"
            except (urllib.error.URLError, TimeoutError) as e:
                err = type(e).__name__
            log(f"  {path}: {err}, retry {attempt + 1}")
            time.sleep(60 * (attempt + 1))
        raise RuntimeError(f"{path}: giving up")


MINSK = datetime.timezone(datetime.timedelta(hours=3))  # the forum's times
RELATIVE_DAY = re.compile(r"(сёння|сегодня|учора|вчера)\s+(\d{1,2}:\d{2}(?::\d{2})?)", re.I)


def absolute_lastpost(text, now=None):
    """'сёння 17:58:01' / 'учора ...' (the forum's recent posts) -> '2026-12-14 17:58:01'; anything else as is."""
    m = RELATIVE_DAY.fullmatch(text)
    if not m:
        return text
    day = (now or datetime.datetime.now(MINSK)).date()
    if m.group(1).lower() in ("учора", "вчера"):
        day -= datetime.timedelta(days=1)
    hms = m.group(2) + (":00" if m.group(2).count(":") == 1 else "")
    return f"{day:%Y-%m-%d} {hms:0>8}"


def parse_listing(html):
    """[(topic id, title, lastpost)] and the last page number."""
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for div in soup.select("div.main-item"):
        a = div.select_one("div.item-subject h3 a[href*='/topic/']")
        lp = div.select_one("li.info-lastpost strong a")
        m = a and re.search(r"/topic/(\d+)/", a["href"])
        if m and lp:
            items.append((int(m.group(1)), a.get_text(" ", strip=True), absolute_lastpost(lp.get_text(strip=True))))
    pages = [int(n) for n in re.findall(r"/forum/\d+/page/(\d+)/", html)]
    return items, max(pages, default=1)


def btih_hex(xt):
    h = xt.rsplit(":", 1)[-1]
    if len(h) == 32:
        h = base64.b32decode(h.upper()).hex()
    return h.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", h) else None


def parse_magnet(magnet):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(magnet).query)
    hashes = [btih_hex(x) for x in q.get("xt", []) if x.startswith("urn:btih:")]
    trackers = [t for t in q.get("tr", []) if not urllib.parse.urlsplit(t).query]
    return (hashes[0] if hashes and hashes[0] else None), trackers


def parse_topic(html):
    """first post text, imdb ids, [(post id, btih, trackers)], last page number."""
    soup = BeautifulSoup(html, "html.parser")
    first = soup.select_one("div.entry-content")
    body = first.get_text("\n", strip=True) if first else ""
    imdb = sorted(set(re.findall(r"imdb\.com/title/(tt\d+)", str(first)))) if first else []
    mags = []
    for post, magnet in re.findall(r"getElementById\('mag-(\d+)'\)\.setAttribute\('href', '(magnet:\?[^']+)'\)", html):
        h, trackers = parse_magnet(magnet)
        if h:
            mags.append((int(post), h, trackers))
    pages = [int(n) for n in re.findall(r"/topic/\d+/page/(\d+)/", html)]
    return body, imdb, mags, max(pages, default=1)


def connect(readonly=False):
    if readonly:
        return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    cols = [r[1] for r in db.execute("PRAGMA table_info(topics_fts)")]
    if cols != ["title", "title_lat", "names"]:  # new, or slice 1's two columns: (re)build it
        db.execute("DROP TABLE IF EXISTS topics_fts")
        db.execute(FTS)
        for (tid,) in db.execute("SELECT id FROM topics").fetchall():
            fts_put(db, tid)
        db.commit()
    return db


def fts_put(db, tid):
    """(Re)index one topic: the forum title, its transliteration and the model's names."""
    title = db.execute("SELECT title FROM topics WHERE id = ?", (tid,)).fetchone()[0]
    names = []
    row = db.execute("SELECT %s, alt FROM titles WHERE topic = ?" % ", ".join(NAME_COLS), (tid,)).fetchone()
    if row:
        names = [n for n in row[:-1] if n] + json.loads(row[-1] or "[]")
    names = " | ".join(names)
    db.execute("DELETE FROM topics_fts WHERE rowid = ?", (tid,))
    db.execute(
        "INSERT INTO topics_fts (rowid, title, title_lat, names) VALUES (?, ?, ?, ?)",
        (tid, title, translit(title), names + " | " + translit(names) if names else ""),
    )


def walk_forum(db, site, forum, full, stamp):
    """Upsert listing rows; stop at the first page with nothing new unless full. Returns rows seen."""
    page, last, seen = 1, 1, 0
    while page <= last:
        html = site.get(f"/forum/{forum}/" if page == 1 else f"/forum/{forum}/page/{page}/")
        if html is None:
            break
        items, last = parse_listing(html)
        fresh = 0
        for tid, title, lastpost in items:
            row = db.execute("SELECT title, lastpost, forum, gone FROM topics WHERE id = ?", (tid,)).fetchone()
            if row != (title, lastpost, forum, 0):
                fresh += 1
            db.execute(
                "INSERT INTO topics (id, forum, title, lastpost, listed_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET forum = excluded.forum, title = excluded.title, "
                "lastpost = excluded.lastpost, listed_at = excluded.listed_at, gone = 0",
                (tid, forum, title, lastpost, stamp),
            )
            if not row or row[0] != title:
                fts_put(db, tid)
        db.commit()
        seen += len(items)
        if not full and not fresh:
            break
        page += 1
    return seen


def fetch_topic(db, site, tid, lastpost):
    html = site.get(f"/topic/{tid}/")
    if html is None:
        db.execute("UPDATE topics SET gone = 1 WHERE id = ?", (tid,))
        return 0
    body, imdb, mags, pages = parse_topic(html)
    for p in range(2, pages + 1):
        more = site.get(f"/topic/{tid}/page/{p}/")
        if more:
            mags += parse_topic(more)[2]
    db.execute("DELETE FROM magnets WHERE topic = ?", (tid,))
    db.executemany(
        "INSERT OR REPLACE INTO magnets (topic, post, btih, trackers) VALUES (?, ?, ?, ?)",
        [(tid, post, h, json.dumps(tr)) for post, h, tr in mags],
    )
    db.execute(
        "UPDATE topics SET body = ?, imdb = ?, fetched_lastpost = ? WHERE id = ?",
        (body, " ".join(imdb), lastpost, tid),
    )
    return len(mags)


def cmd_crawl(a):
    db = connect()
    site = Site(a.delay)
    last_full = (db.execute("SELECT value FROM meta WHERE key = 'last_full'").fetchone() or [None])[0]
    due = not last_full or datetime.datetime.fromisoformat(last_full) < datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=FULL_EVERY_DAYS)
    full = a.full or (due and not a.forum)
    forums = a.forum or list(FORUMS)
    stamp = now()
    log(f"crawl: {'full' if full else 'incremental'} walk of forums {forums}")
    for f in forums:
        log(f"  forum {f}: {walk_forum(db, site, f, full, stamp)} topics listed")
    if full and not a.forum:
        n = db.execute("UPDATE topics SET gone = 1 WHERE listed_at < ? AND gone = 0", (stamp,)).rowcount
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_full', ?)", (stamp,))
        db.commit()
        log(f"  {n} topics gone from the listings")
    todo = db.execute(
        "SELECT id, lastpost FROM topics WHERE gone = 0 AND fetched_lastpost IS NOT lastpost "
        "AND forum IN (%s) ORDER BY id DESC" % ",".join("?" * len(forums)),
        forums,
    ).fetchall()
    log(f"crawl: {len(todo)} topics to read")
    nmag = 0
    for i, (tid, lastpost) in enumerate(todo, 1):
        nmag += fetch_topic(db, site, tid, lastpost)
        db.commit()
        if i % 50 == 0:
            log(f"  {i}/{len(todo)} topics read")
    log(f"crawl: done, {len(todo)} topics read ({nmag} magnets), {site.count} requests")


def ask(prompt):
    """One ai-ask request -> the model's JSON (untrusted)."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(700)  # ai-ask gives up after 660
        s.connect(AI_SOCKET)
        s.sendall(json.dumps({"prompt": prompt, "schema": ENRICH_SCHEMA}).encode())
        s.shutdown(socket.SHUT_WR)
        with s.makefile("rb") as f:
            raw = f.read()
    try:
        out = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"ai-ask: no JSON in the reply ({len(raw)} bytes)") from None
    if "error" in out:
        raise RuntimeError(f"ai-ask: {out['error']}")
    return out["json"]


def valid(v, schema):
    """Does v match the schema? Only the JSON Schema words ENRICH_SCHEMA uses."""
    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    name = {dict: "object", list: "array", str: "string", int: "integer", type(None): "null"}.get(type(v))
    if name not in types or v not in schema.get("enum", [v]):
        return False
    if name == "object":
        return all(k in v for k in schema["required"]) and all(valid(v[k], p) for k, p in schema["properties"].items() if k in v)
    return name != "array" or all(valid(x, schema["items"]) for x in v)


def clean(it):
    """The names end up in a terminal, SQLite and the Torznab XML: no control characters or surrogates, sane sizes."""
    def text(s):
        return " ".join("".join(c if c.isprintable() else " " for c in s).split())[:300]
    return {
        **it, **{k: text(it[k]) for k in NAME_COLS}, "alt": [text(s) for s in it["alt"][:20]],
        "year": it["year"] if 1800 <= (it["year"] or 0) <= 2200 else None,
        "season": it["season"] if 0 <= (it["season"] or 0) <= 999 else None,
    }


def name_topics(batch):
    """One model call for up to BATCH topics -> {topic: item}. The titles are forum text, so the reply is
    untrusted: an item that breaks the schema is dropped (its topic retries next run)."""
    lines = []
    for tid, title, body in batch:
        excerpt = re.sub(r"\s+", " ", body or "")[:400]
        lines.append(json.dumps({"topic": tid, "title": title, "first_post": excerpt}, ensure_ascii=False))
    reply = ask(ENRICH_PROMPT + "\n".join(lines))
    items = reply.get("items") if isinstance(reply, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("the reply has no list of items")
    want = {tid for tid, _, _ in batch}
    item_schema = ENRICH_SCHEMA["properties"]["items"]["items"]
    return {i["topic"]: clean(i) for i in items if valid(i, item_schema) and i["topic"] in want}


def cmd_enrich(a):
    db = connect()
    todo = db.execute(
        "SELECT t.id, t.title, t.body FROM topics t LEFT JOIN titles n ON n.topic = t.id "
        "WHERE t.gone = 0 AND t.fetched_lastpost IS NOT NULL AND (n.topic IS NULL OR n.title_src != t.title) "
        "ORDER BY t.id DESC LIMIT ?",
        (a.max_calls * BATCH,),
    ).fetchall()
    log(f"enrich: {len(todo)} topics to read ({(len(todo) + BATCH - 1) // BATCH} model calls)")
    done = failed = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            items = name_topics(batch)
        except (RuntimeError, OSError) as e:
            failed += 1
            log(f"  batch {i // BATCH + 1}: {e}")
            if failed >= 3:
                break
            continue
        stamp = now()
        for tid, title, _ in batch:
            it = items.get(tid)
            if not it:
                continue
            db.execute(
                "INSERT OR REPLACE INTO titles (topic, title_src, kind, year, season, title_en, title_orig, title_ru, "
                "title_be, alt, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, title, it["kind"], it["year"], it["season"], it["title_en"].strip(), it["title_orig"].strip(),
                 it["title_ru"].strip(), it["title_be"].strip(),
                 json.dumps([s.strip() for s in it["alt"] if s.strip()], ensure_ascii=False), stamp),
            )
            fts_put(db, tid)
            done += 1
        db.commit()
    # never a failed unit: the index is stored either way; un-named topics are retried next run
    log(f"enrich: done, {done} topics named, {failed} calls failed")


def fts_query(q):
    words = re.findall(r"\w+", q.lower())
    return " ".join(f'"{w}"*' for w in words)


def cmd_search(a):
    db = connect(readonly=True)
    q = fts_query(a.query)
    if not q:
        sys.exit("search: no words in the query")
    rows = db.execute(
        "SELECT t.id, t.forum, t.lastpost, t.title, t.imdb, (SELECT count(*) FROM magnets m WHERE m.topic = t.id), "
        "n.kind, n.year, n.season, n.title_en "
        "FROM topics_fts f JOIN topics t ON t.id = f.rowid LEFT JOIN titles n ON n.topic = t.id "
        "WHERE topics_fts MATCH ? AND (t.gone = 0 OR ?) ORDER BY bm25(topics_fts) LIMIT ?",
        (q, a.all, a.limit),
    ).fetchall()
    out = [
        {"topic": r[0], "forum": r[1], "lastpost": r[2], "title": r[3], "imdb": r[4] or "", "magnets": r[5],
         "kind": r[6] or "", "year": r[7], "season": r[8], "title_en": r[9] or "", "url": f"{BASE}/topic/{r[0]}/"}
        for r in rows
    ]
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    for r in out:
        en = f"  [{r['title_en']}]" if r["title_en"] else ""
        print(f"{r['topic']:>5}  f{r['forum']:<3} {r['lastpost'][:10]}  {r['magnets']}m  {r['title']}{en}")
    if not out:
        print("no matches")


def cmd_show(a):
    db = connect(readonly=True)
    r = db.execute("SELECT id, forum, title, lastpost, fetched_lastpost, gone, imdb, body FROM topics WHERE id = ?", (a.topic,)).fetchone()
    if not r:
        sys.exit(f"topic {a.topic} is not in the index")
    mags = db.execute("SELECT post, btih FROM magnets WHERE topic = ? ORDER BY post", (a.topic,)).fetchall()
    out = {
        "topic": r[0], "forum": r[1], "forum_name": FORUMS.get(r[1], ""), "title": r[2], "lastpost": r[3],
        "read": r[4] == r[3], "gone": bool(r[5]), "imdb": r[6] or "", "url": f"{BASE}/topic/{r[0]}/",
        "magnets": [{"post": p, "btih": h} for p, h in mags],
    }
    n = db.execute("SELECT kind, year, season, %s, alt, at FROM titles WHERE topic = ?" % ", ".join(NAME_COLS), (a.topic,)).fetchone()
    if n:
        out["names"] = dict(zip(("kind", "year", "season") + NAME_COLS, n[:7]), alt=json.loads(n[7] or "[]"), at=n[8])
    if a.body:
        out["body"] = r[7] or ""
    print(json.dumps(out, ensure_ascii=False, indent=1))


# --- Torznab (slice 3) ----------------------------------------------------------------------------------------
CAT_MOVIE, CAT_TV = 2000, 5000
RSS_ITEMS = 50
QUALITY = [  # (pattern in the forum title or the first post's "Якасць", release-name token)
    (r"\bBD-?Remux|\bRemux", "BDRemux"), (r"\bBlu-?Ray\b(?!-?Rip)", "BluRay"), (r"\bBD-?Rip|\bBlu-?Ray-?Rip", "BDRip"),
    (r"\bWEB-?DL", "WEB-DL"), (r"\bWEB-?Rip", "WEBRip"), (r"\b(?:HDTV|SAT|TV)-?Rip|\bHDTV\b", "HDTV"),
    (r"\bHD-?Rip", "HDRip"), (r"\bDVD-?Rip", "DVDRip"), (r"\bDVD(?:-?[59])?\b", "DVD"),
]
RES = [(r"\b(?:2160p|4k|uhd)\b", "2160p"), (r"\b1080[pi]\b", "1080p"), (r"\b720p\b", "720p"), (r"\b(?:576|480)p\b", "480p")]


def release_quality(title, body):
    """('WEB-DL', '1080p', size bytes) from the forum title, else the first post (as baravik.yml does)."""
    qline = re.search(r"Якас(?:ьць|ць)(?:\s+відэа)?\s*:\s*([^\n]{1,60})", body)
    src = next((tok for pat, tok in QUALITY if re.search(pat, title, re.I)), None)
    if not src and qline:
        src = next((tok for pat, tok in QUALITY if re.search(pat, qline.group(1), re.I)), None)
    res = next((tok for pat, tok in RES if re.search(pat, title, re.I)), None)
    m = re.search(r"Відэа\s*:[^:\n]{0,60}?\b(\d{3,4})\s*[xх×]\s*(\d{3,4})", body)
    if not res and m:
        w = int(m.group(1))
        res = "2160p" if w >= 3600 else "1080p" if w >= 1700 else "720p" if w >= 1100 else None
    size = 0
    m = re.search(r"Памер\s*:\s*~?\s*(\d+(?:[.,]\d+)?)\s*([kmgt])[iі]?[bб]|Памер\s*:\s*~?\s*(\d+(?:[.,]\d+)?)\s*([кмгт])[iі]?[бb]",
                  body, re.I)
    if m and not re.match(r"\s*-\s*(?:\d|сер|эп)", body[m.end():]):
        num, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        unit = {"к": "k", "м": "m", "г": "g", "т": "t"}.get(unit.lower(), unit.lower())
        size = int(float(num.replace(",", ".")) * 1024 ** "kmgt".index(unit) * 1024)
    return src, res, size


def latin(s):
    return bool(s) and not re.search(r"[^\x00-ɏ]", s)


def release_title(row):
    """A name the Radarr/Sonarr parser reads: 'Name Year [S01] Quality Res Baravik'."""
    title, body, kind, year, season, en, orig, alts = row
    alts = json.loads(alts or "[]")
    name = en or (orig if latin(orig) else "") or next((a for a in alts if latin(a)), "")
    if not name:  # not named yet: the forum title's Latin segment, else its transliteration
        segs = [x.strip() for x in title.split("/")]
        name = next((x for x in segs if latin(x) and re.search(r"[A-Za-z]{2}", x)), "") or translit(segs[0])
    name = re.sub(r"[\[\](){}/,;+|«»\"]", " ", name)
    if not season and kind != "movie":
        m = re.search(r"(?i)\b(?:сезон|season)\s*(\d{1,2})\b|\b(\d{1,2})(?:-?[йі])?\s*(?:сезон|season)\b|\bS(\d{1,2})\b", title)
        season = int(next(g for g in m.groups() if g)) if m else None
        if season is None and kind == "series":
            season = 1  # a series topic without a season number is nearly always a miniseries
    year = year or (int(m.group(0)) if (m := re.search(r"\b(?:19|20)\d\d\b", title)) else None)
    src, res, size = release_quality(title, body or "")
    parts = [name]
    if season and kind != "movie":
        parts.append(f"S{season:02d}")
    elif year:
        parts.append(str(year))
    parts += [src or "", res or "", "Baravik"]
    return re.sub(r"\s{2,}", " ", " ".join(parts)).strip(), size, kind


def torznab_query(q):
    """Radarr/Sonarr text -> (FTS words, year or None): S01E02 dropped as baravik.yml does, a year kept apart."""
    q = re.sub(r"(?i)\b(?:[SE]\d{1,4}){1,2}\b", " ", q)
    years = re.findall(r"\b(?:19|20)\d\d\b", q)
    words = q
    if years and len(re.findall(r"\w+", q)) > 1:
        words = re.sub(r"\b%s\b" % years[-1], " ", q)
    return fts_query(words), (int(years[-1]) if years else None)


ROW = ("SELECT t.id, t.forum, t.lastpost, t.title, t.body, n.kind, n.year, n.season, n.title_en, n.title_orig, n.alt, "
       "(SELECT m.btih FROM magnets m WHERE m.topic = t.id ORDER BY m.post DESC LIMIT 1), "
       "(SELECT m.trackers FROM magnets m WHERE m.topic = t.id ORDER BY m.post DESC LIMIT 1) "
       "FROM topics t LEFT JOIN titles n ON n.topic = t.id ")


def torznab_items(db, q, season, cats, limit):
    if q:
        fq, year = torznab_query(q)
        if not fq:
            return []
        rows = db.execute(ROW + "JOIN topics_fts f ON f.rowid = t.id WHERE topics_fts MATCH ? AND t.gone = 0 "
                          "ORDER BY bm25(topics_fts) LIMIT 200", (fq,)).fetchall()
    else:  # RSS / Prowlarr's test: the newest topics
        year, rows = None, db.execute(ROW + "WHERE t.gone = 0 ORDER BY t.lastpost DESC LIMIT ?", (RSS_ITEMS,)).fetchall()
    items = []
    for tid, forum, lastpost, title, body, kind, nyear, nseason, en, orig, alt, btih, trackers in rows:
        if not btih:
            continue
        if year and nyear and abs(nyear - year) > 1:
            continue
        if season is not None and nseason is not None and nseason != season:
            continue
        name, size, kind = release_title((title, body, kind, nyear, nseason, en, orig, alt))
        cat = CAT_TV if kind == "series" or forum == 26 else CAT_MOVIE
        if cats and not any(c // 1000 == cat // 1000 for c in cats):
            continue
        try:
            dt = datetime.datetime.strptime(absolute_lastpost(lastpost), "%Y-%m-%d %H:%M:%S").replace(tzinfo=MINSK)
        except ValueError:  # an odd forum date: the item still counts, dated now
            dt = datetime.datetime.now(MINSK)
        magnet = f"magnet:?xt=urn:btih:{btih}&dn={urllib.parse.quote(name)}" + "".join(
            "&tr=" + urllib.parse.quote(t, safe="") for t in json.loads(trackers or "[]"))
        items.append({"topic": tid, "title": name, "size": size, "cat": cat, "date": dt, "btih": btih, "magnet": magnet})
        if len(items) >= limit:
            break
    return items


def torznab_caps():
    return ('<?xml version="1.0" encoding="UTF-8"?><caps><server title="baravik-index"/><limits max="100" default="100"/>'
            '<searching><search available="yes" supportedParams="q"/><tv-search available="yes" supportedParams="q,season,ep"/>'
            '<movie-search available="yes" supportedParams="q"/></searching>'
            f'<categories><category id="{CAT_MOVIE}" name="Movies"/><category id="{CAT_TV}" name="TV"/></categories></caps>')


def torznab_feed(items):
    rows = []
    for it in items:
        url = f"{BASE}/topic/{it['topic']}/"
        attrs = {"category": it["cat"], "size": it["size"], "seeders": 1, "peers": 1, "infohash": it["btih"],
                 "magneturl": it["magnet"], "downloadvolumefactor": 0, "uploadvolumefactor": 1}
        tz = "".join(f"<torznab:attr name=\"{k}\" value={quoteattr(str(v))}/>" for k, v in attrs.items())
        rows.append(
            f"<item><title>{escape(it['title'])}</title><guid isPermaLink=\"true\">{escape(url)}</guid>"
            f"<comments>{escape(url)}</comments><link>{escape(it['magnet'])}</link><size>{it['size']}</size>"
            f"<pubDate>{email.utils.format_datetime(it['date'])}</pubDate><category>{it['cat']}</category>"
            f"<enclosure url={quoteattr(it['magnet'])} length=\"{it['size']}\" type=\"application/x-bittorrent\"/>"
            f"{tz}</item>")
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
            f'<channel><title>baravik-index</title>{"".join(rows)}</channel></rss>')


def cmd_serve(a):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # path only: Prowlarr puts an apikey in the query
            print(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}", file=sys.stderr, flush=True)

        def reply(self, code, body, ctype="application/xml"):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def error(self, code, text):
            self.reply(200, f'<?xml version="1.0" encoding="UTF-8"?><error code="{code}" description={quoteattr(text[:300])}/>')

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path.rstrip("/") not in ("/api", ""):
                return self.reply(404, "not found", "text/plain")
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            t = qs.get("t", "")
            if t == "caps":
                return self.reply(200, torznab_caps())
            if t not in ("search", "movie", "tvsearch"):
                return self.error(202, f"function {t!r} not available")
            try:
                cats = {int(c) for c in qs.get("cat", "").split(",") if c.isdigit()}
                season = int(qs["season"]) if qs.get("season", "").isdigit() else None
                off, lim = int(qs.get("offset") or 0), min(int(qs.get("limit") or 100), 100)
                db = connect(readonly=True)
                try:
                    items = torznab_items(db, qs.get("q", "").strip(), season, cats, off + lim)
                finally:
                    db.close()
                self.reply(200, torznab_feed(items[off:]))
            except sqlite3.Error as e:  # no index yet (before the first crawl) or mid-migration
                self.error(900, f"index unavailable: {type(e).__name__}")
            except ValueError as e:
                self.error(201, f"bad parameter: {e}")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    log(f"baravik-index torznab on 127.0.0.1:{a.port}")
    srv.serve_forever()


def cmd_stats(a):
    db = connect(readonly=True)
    one = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
    print(json.dumps({
        "topics": one("SELECT count(*) FROM topics WHERE gone = 0"),
        "gone": one("SELECT count(*) FROM topics WHERE gone = 1"),
        "unread": one("SELECT count(*) FROM topics WHERE gone = 0 AND fetched_lastpost IS NOT lastpost"),
        "named": one("SELECT count(*) FROM titles n JOIN topics t ON t.id = n.topic WHERE t.gone = 0 AND n.title_src = t.title"),
        "with_magnet": one("SELECT count(DISTINCT topic) FROM magnets"),
        "magnets": one("SELECT count(*) FROM magnets"),
        "per_forum": dict(db.execute("SELECT forum, count(*) FROM topics WHERE gone = 0 GROUP BY forum").fetchall()),
        "last_full": (db.execute("SELECT value FROM meta WHERE key = 'last_full'").fetchone() or [None])[0],
    }, indent=1))


def main():
    p = argparse.ArgumentParser(prog="baravik-index", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crawl", help="update the index from baravik.org (the daily timer runs this)")
    c.add_argument("--full", action="store_true", help="walk every listing page (automatic every 7 days)")
    c.add_argument("--forum", type=int, action="append", choices=sorted(FORUMS), help="only this forum (repeatable)")
    c.add_argument("--delay", type=float, default=DELAY, help=f"seconds between requests (default {DELAY:g})")
    e = sub.add_parser("enrich", help="a language model names new or retitled topics (the daily timer runs this after crawl)")
    e.add_argument("--max-calls", type=int, default=MAX_CALLS, help=f"cap on model calls of {BATCH} topics (default {MAX_CALLS})")
    s = sub.add_parser("search", help="search topic titles (any word order, prefixes, Cyrillic or Latin)")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--all", action="store_true", help="include topics gone from the forum")
    s.add_argument("--json", action="store_true")
    w = sub.add_parser("show", help="one topic: title, imdb, info hashes")
    w.add_argument("topic", type=int)
    w.add_argument("--body", action="store_true", help="include the first post's text")
    sub.add_parser("stats", help="index counts")
    v = sub.add_parser("serve", help="Torznab feed for Prowlarr on 127.0.0.1 (baravik-index-torznab.service)")
    v.add_argument("--port", type=int, default=9698)
    a = p.parse_args()
    {"crawl": cmd_crawl, "enrich": cmd_enrich, "search": cmd_search, "show": cmd_show, "stats": cmd_stats, "serve": cmd_serve}[a.cmd](a)


if __name__ == "__main__":
    main()
