"""baravik-index: a local catalogue of baravik.org release topics, because the forum's own search misses words.

Slice 1: crawl the media forums' listings and topic pages into SQLite + FTS5; search it from the CLI.
crawl walks each forum newest-first (listings are ordered by last post) and stops at the first page with
nothing new; a topic is (re)fetched when its last post changed. Every 7 days the walk covers all pages and
marks topics that vanished from the listings as gone. Resumable: an interrupted crawl continues next run.
Magnets on baravik carry public trackers only (checked 2026-12-12); the info hash is stored, and a tracker
URL with a query string (a passkey) is never stored.
"""
import argparse
import base64
import datetime
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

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
CREATE VIRTUAL TABLE IF NOT EXISTS topics_fts USING fts5(title, title_lat, tokenize="unicode61 remove_diacritics 2");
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


def parse_listing(html):
    """[(topic id, title, lastpost)] and the last page number."""
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for div in soup.select("div.main-item"):
        a = div.select_one("div.item-subject h3 a[href*='/topic/']")
        lp = div.select_one("li.info-lastpost strong a")
        m = a and re.search(r"/topic/(\d+)/", a["href"])
        if m and lp:
            items.append((int(m.group(1)), a.get_text(" ", strip=True), lp.get_text(strip=True)))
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
    return db


def fts_put(db, tid, title):
    db.execute("DELETE FROM topics_fts WHERE rowid = ?", (tid,))
    db.execute("INSERT INTO topics_fts (rowid, title, title_lat) VALUES (?, ?, ?)", (tid, title, translit(title)))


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
                fts_put(db, tid, title)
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


def fts_query(q):
    words = re.findall(r"\w+", q.lower())
    return " ".join(f'"{w}"*' for w in words)


def cmd_search(a):
    db = connect(readonly=True)
    q = fts_query(a.query)
    if not q:
        sys.exit("search: no words in the query")
    rows = db.execute(
        "SELECT t.id, t.forum, t.lastpost, t.title, t.imdb, (SELECT count(*) FROM magnets m WHERE m.topic = t.id) "
        "FROM topics_fts f JOIN topics t ON t.id = f.rowid "
        "WHERE topics_fts MATCH ? AND (t.gone = 0 OR ?) ORDER BY bm25(topics_fts) LIMIT ?",
        (q, a.all, a.limit),
    ).fetchall()
    out = [
        {"topic": r[0], "forum": r[1], "lastpost": r[2], "title": r[3], "imdb": r[4] or "", "magnets": r[5],
         "url": f"{BASE}/topic/{r[0]}/"}
        for r in rows
    ]
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    for r in out:
        print(f"{r['topic']:>5}  f{r['forum']:<3} {r['lastpost'][:10]}  {r['magnets']}m  {r['title']}")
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
    if a.body:
        out["body"] = r[7] or ""
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_stats(a):
    db = connect(readonly=True)
    one = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
    print(json.dumps({
        "topics": one("SELECT count(*) FROM topics WHERE gone = 0"),
        "gone": one("SELECT count(*) FROM topics WHERE gone = 1"),
        "unread": one("SELECT count(*) FROM topics WHERE gone = 0 AND fetched_lastpost IS NOT lastpost"),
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
    s = sub.add_parser("search", help="search topic titles (any word order, prefixes, Cyrillic or Latin)")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--all", action="store_true", help="include topics gone from the forum")
    s.add_argument("--json", action="store_true")
    w = sub.add_parser("show", help="one topic: title, imdb, info hashes")
    w.add_argument("topic", type=int)
    w.add_argument("--body", action="store_true", help="include the first post's text")
    sub.add_parser("stats", help="index counts")
    a = p.parse_args()
    {"crawl": cmd_crawl, "search": cmd_search, "show": cmd_show, "stats": cmd_stats}[a.cmd](a)


if __name__ == "__main__":
    main()
