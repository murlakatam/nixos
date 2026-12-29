"""trip-planner: build a photo-first trip page from a few text files, and publish it to the artifactory.

A trip is a folder: trip.json, routes.txt, photos.txt + photos/*.webp, more.html, changes.txt (formats: SKILL.md).
Only the standard library; ffmpeg does the images. The edit key stays in art.json (0600) and is never printed.
"""
import argparse
import base64
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ASSETS = Path(os.environ.get("TRIP_PLANNER_ASSETS", Path(__file__).parent))
FFMPEG = os.environ.get("TRIP_PLANNER_FFMPEG", "ffmpeg")
ARTIFACTORY = os.environ.get("TRIP_PLANNER_ARTIFACTORY", "http://mediabox.tail328048.ts.net:8090")
COMMONS = "https://commons.wikimedia.org/w/api.php"
OPENVERSE = "https://api.openverse.org/v1/images/"
AGENT = {"User-Agent": "photo-lookup/1.0"}  # generic on purpose: nothing about the user or the trip
MAX_PAGE = 10_000_000  # the artifactory's limit


class Fail(Exception):
    pass


# ---- reading a trip ----

def lines(path):
    return [s for s in path.read_text().splitlines() if s.strip()] if path.exists() else []


def load_photos(trip):
    """photos.txt: id|caption|artist|licence|page url"""
    out = {}
    for s in lines(trip / "photos.txt"):
        parts = s.split("|")
        if len(parts) != 5:
            raise Fail(f"photos.txt needs 5 fields: {s}")
        out[parts[0]] = dict(zip(("caption", "artist", "licence", "url"), parts[1:]))
        if not (trip / "photos" / f"{parts[0]}.webp").exists():
            raise Fail(f"photos/{parts[0]}.webp is missing")
    return out


def load_days(trip, modes):
    days = []
    for n, s in enumerate(lines(trip / "routes.txt"), 1):
        kind, _, rest = s.partition("|")
        try:
            if kind == "#":
                continue
            if kind == "D":
                label, title, word, photo, note = rest.split("|", 4)
                days.append({"label": label, "title": title, "word": word, "photo": photo, "note": note, "routes": []})
            elif kind == "R":
                mode, title, summary, photos, stops, *origin = rest.split("|")
                if mode not in modes:
                    raise Fail(f"mode {mode} is not in trip.json")
                days[-1]["routes"].append({"mode": mode, "title": title, "summary": summary, "photos": photos.split(),
                                           "stops": stops.split(";"), "from": origin[0] if origin else "", "steps": []})
            elif kind == "S":
                days[-1]["routes"][-1]["steps"].append(rest.split("|", 1))
                if "|" not in rest:
                    raise ValueError
            else:
                raise ValueError
        except (ValueError, IndexError):
            raise Fail(f"routes.txt, entry {n}: can't read {s[:80]!r}") from None
    if not days:
        raise Fail("routes.txt has no days")
    return days


# ---- HTML pieces ----

def esc(s):
    return html.escape(s, quote=True)


def link(url, text, cls):
    if not url.startswith("https://") and not url.startswith("http://"):
        raise Fail(f"not a web link: {url}")
    return f'<a class="{cls}" href="{esc(url)}" target="_blank" rel="noopener">{esc(text)}</a>'


def q(s):
    return urllib.parse.quote(s, safe="")


def rich(text, escape=True):
    """[[Name|Maps query]] -> Maps link, {{https://...}} -> (website), **bold**"""
    out, pos = [], 0
    for m in re.finditer(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]|\{\{(\S+?)\}\}|\*\*(.+?)\*\*", text):
        out.append(esc(text[pos:m.start()]) if escape else text[pos:m.start()])
        pos = m.end()
        if m[1]:
            out.append(link("https://www.google.com/maps/search/?api=1&query=" + q(m[2] or m[1]), m[1], "m"))
        elif m[3]:
            out.append('<span class="web">(' + link(m[3], "website", "w") + ")</span>")
        else:
            out.append(f"<b>{esc(m[4])}</b>")
    out.append(esc(text[pos:]) if escape else text[pos:])
    return "".join(out)


def directions(stops, origin):
    *via, last = stops
    url = f"https://www.google.com/maps/dir/?api=1&origin={q(origin)}&destination={q(last)}"
    if via:
        url += "&waypoints=" + "%7C".join(q(s) for s in via)
    return link(url + "&travelmode=driving", "Route in Google Maps", "go")


class Page:
    def __init__(self, trip):
        self.trip = trip
        self.cfg = json.loads((trip / "trip.json").read_text())
        self.modes = {m["id"]: m["label"] for m in self.cfg["modes"]}
        self.photos = load_photos(trip)
        self.days = load_days(trip, self.modes)
        self.used = {}

    def bg(self, pid):
        """The class that shows a photo. Each image is embedded once, however often it's used."""
        if not pid:
            return "ph"
        if pid not in self.photos:
            raise Fail(f"photo {pid} is not in photos.txt")
        self.used[pid] = True
        return f"ph p-{pid}"

    def pic(self, pid, extra=""):
        cap = esc(self.photos[pid]["caption"]) if pid in self.photos else ""
        label = f' role="img" aria-label="{cap}"' if cap else ""
        return f'<span class="{self.bg(pid)}"{label}>{extra}' + (f"<small>{cap}</small>" if cap else "") + "</span>"

    def route(self, n, r, alt):
        title, tag = r["title"], ""
        m = re.match(r"\[(.+?)\] *(.+)", title)
        if m:
            tag, title = f"<em>{esc(m[1])}</em>", m[2]
        first, *rest = r["summary"].split(" · ")
        icon = "\U0001F6B2" if re.search(r"\bride\b", first) else "\U0001F6B6" if re.search(r"\bwalk\b", first) else "\U0001F697"
        photo, *more = r["photos"] or [""]
        rest = " · ".join(rest)
        return "".join([
            f'<details class="{"alt" if alt else "std"}"><summary>{self.pic(photo, f"<i>{n}</i>{tag}")}<b>{esc(title)}</b>',
            f'<span class="sum">{icon} {esc(first)}</span></summary>\n',
            f'<div class="strip">{"".join(self.pic(p) for p in more)}</div>\n' if more else "",
            f'<p class="rest">{esc(rest[0].upper() + rest[1:])}</p>\n' if rest else "",
            f'<p>{directions(r["stops"], r["from"] or self.cfg["base"])}</p><dl>\n',
            *(f"<dt>{esc(t)}</dt><dd>{rich(x)}</dd>\n" for t, x in r["steps"]),
            "</dl></details>\n"])

    def day(self, i, d, wx):
        out = [f'<section class="day" id="d{i}" data-comment="{esc(d["label"])}"><h3>{esc(d["label"])} · {esc(d["title"])}</h3>'
               f'<p>{rich(d["note"])}</p>\n{wx}']
        for k, (mode, label) in enumerate(self.modes.items()):
            routes = [r for r in d["routes"] if r["mode"] == mode]
            if routes:
                out.append(f'<h4>{esc(label)}</h4>\n<div class="grid{"" if k else " on"}" data-mode="{esc(mode)}">\n')
                out += [self.route(n, r, k % 2) for n, r in enumerate(routes, 1)]
                out.append("</div>\n")
        return "".join(out) + "</section>\n"

    def build(self):
        c = self.cfg
        wx = forecast(self.trip, c, len(self.days))
        days = "".join(self.day(i, d, wx[i - 1][1] if wx else "") for i, d in enumerate(self.days, 1))
        tiles = "".join(f'<a class="{self.bg(d["photo"])}" href="#d{i}"><b>{esc(d["label"])}</b><span class="word">{esc(d["word"])}</span>'
                        + (f"<span>{wx[i - 1][0]}</span>" if wx else "") + "</a>" for i, d in enumerate(self.days, 1))
        switch = "".join(f'<button type="button" data-mode="{esc(m)}" aria-pressed="{"false" if k else "true"}">{esc(t)}</button>'
                         for k, (m, t) in enumerate(self.modes.items()))
        header = f'<header class="{self.bg(c.get("hero", ""))}"><div><h1>{esc(c["title"])}</h1><p>{esc(c["dates"])}</p></div></header>'
        # more.html: trusted HTML by the agent, one folded line per <h2>
        blocks = re.split(r"<h2>(.*?)</h2>", rich((self.trip / "more.html").read_text(), escape=False)) if (self.trip / "more.html").exists() else [""]
        more = "".join(fold(t, b) for t, b in zip(blocks[1::2], blocks[2::2]))
        if changes := [s.partition("|") for s in reversed(lines(self.trip / "changes.txt"))]:
            more += fold("\U0001F195 Latest changes", "<ul>" + "".join(f"<li><b>{esc(a)}:</b> {esc(b)}</li>\n" for a, _, b in changes) + "</ul>")
        if self.used:
            credit = sorted((self.photos[p] for p in self.used), key=lambda p: p["caption"])
            more += fold("\U0001F4F7 Photo credits", "<p>Cropped and made smaller. Seasons and crowds will differ.</p><ul>\n" + "".join(
                "<li>" + (link(p["url"], p["caption"], "w") if p["url"] else esc(p["caption"])) + f': {esc(p["artist"])}, {esc(p["licence"])}</li>\n'
                for p in credit) + "</ul>")
        css = (ASSETS / "style.css").read_text() + "".join(
            f".p-{p}{{background-image:url(data:image/webp;base64,{base64.b64encode((self.trip / 'photos' / f'{p}.webp').read_bytes()).decode()})}}\n"
            for p in self.used)
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(c["title"])} · {esc(c["dates"])}</title>
<style>
{css}</style></head><body><main>
{header}
<div class="tiles">{tiles}</div>
{f'<div class="bar"><div class="seg">{switch}</div></div>' if len(self.modes) > 1 else ""}
<p class="hint">Tap a photo for the plan. <span id="how"></span></p>
{days}{"<h2>Good to know</h2>" if more else ""}
{more}</main>
<script>{SCRIPT.replace("FEEDBACK", "true" if self.feedback() else "false")}</script>
</body></html>
"""
        if len(page.encode()) > MAX_PAGE:
            raise Fail(f"the page is {len(page.encode())} bytes, over the artifactory's 10 MB: use fewer photos")
        (self.trip / "page.html").write_text(page)
        return page

    def feedback(self):
        art = self.trip / "art.json"
        return art.exists() and "comment_url" in json.loads(art.read_text())


# The comment box is the artifactory's, around the page: only visitors of the comment link have it.
SCRIPT = """
(function(){var r=document.documentElement;r.classList.add('js');
if(FEEDBACK)document.getElementById('how').textContent=window.parent===window?
'This link is view only. To ask for changes, open the private comment link.':
'Want a change? Pick the day in the box below and write it there.';
var bs=document.querySelectorAll('.seg button');
bs.forEach(function(b){b.addEventListener('click',function(){
bs.forEach(function(x){x.setAttribute('aria-pressed',x===b)});
document.querySelectorAll('.grid').forEach(function(g){g.classList.toggle('on',g.dataset.mode===b.dataset.mode)});
})});})();
"""


def fold(title, body):
    return f'<details class="more"><summary>{title}</summary>\n{body.strip()}\n</details>\n'


# ---- forecast (Open-Meteo, no key) ----

SKY = {0: "Sunny", 1: "Mostly sunny", 2: "Partly cloudy", 3: "Cloudy", 45: "Fog", 48: "Fog", 51: "Light drizzle", 53: "Drizzle",
       55: "Heavy drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
       80: "Light showers", 81: "Showers", 82: "Heavy showers", 95: "Thunderstorms", 96: "Thunderstorms, hail", 99: "Thunderstorms, hail"}


def sky(code, night=False):
    s = SKY.get(code, "Mixed")
    return s.replace("Sunny", "Clear").replace("sunny", "clear") if night else s


def icon(code):
    for top, i in ((1, "☀️"), (2, "⛅"), (48, "☁️"), (67, "\U0001F327️"), (77, "❄️"), (94, "\U0001F327️")):
        if code <= top:
            return i
    return "⛈️"


def compass(deg):
    return "" if deg is None else ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[int((deg + 22.5) // 45) % 8]


def clock(iso):
    h, m = int(iso[11:13]), iso[14:16]
    return f"{h % 12 or 12}{'' if m == '00' else ':' + m}{'am' if h < 12 else 'pm'}"


def num(x):
    return "–" if x is None else f"{x:.0f}"


def forecast(trip, cfg, days):
    """[(tile text, card html)] per day, or [] without a saved forecast."""
    f = trip / "weather.json"
    if not f.exists():
        return []
    w = json.loads(f.read_text())
    sea = json.loads((trip / "marine.json").read_text()) if (trip / "marine.json").exists() else None
    d, h, out = w["daily"], w["hourly"], []
    first = dt.date.fromisoformat(cfg["start"])
    if d["time"] != [str(first + dt.timedelta(i)) for i in range(days)]:
        raise Fail("weather.json is for other dates than trip.json and routes.txt: run `trip-planner weather` again")
    at = dt.datetime.fromtimestamp(f.stat().st_mtime).strftime("%a %d %b, %H:%M")
    for i in range(days):
        hour = {k: v[i * 24:i * 24 + 24] for k, v in h.items()}
        day = {k: v[i] for k, v in d.items()}
        # The most common daytime sky: the daily code is the worst hour, even one at night.
        codes = [c for c in hour["weather_code"][9:18] if c is not None] or [day["weather_code"] or 0]
        code = max(sorted(set(codes)), key=codes.count)
        hi, wind, mm, pop, uv = (day[k] or 0 for k in ("temperature_2m_max", "wind_speed_10m_max", "precipitation_sum", "precipitation_probability_max", "uv_index_max"))
        tips = [t for t in (hi >= 31 and "Hot: do active things early.", wind >= 28 and "Windy: call before boats, and expect choppy water.",
                            (pop >= 50 or mm >= 5) and "Rain likely: have an indoor stop ready.") if t]
        flags = "".join(" · ⚠️ " + re.split("[: ]", t)[0].lower() for t in tips)
        facts = [f"Rain: {num(pop)}% chance" + (f", about {mm:.1f} mm" if mm >= 0.1 else ""),
                 f"Wind: {compass(day['wind_direction_10m_dominant'])} up to {num(wind)} km/h, gusts {num(day['wind_gusts_10m_max'])} km/h"]
        if sea:
            wave, temp = sea["daily"]["wave_height_max"][i], sea["hourly"]["sea_surface_temperature"][i * 24 + 12]
            facts.append("Sea: " + (", ".join(filter(None, [wave is not None and f"waves up to {wave:.1f} m", temp is not None and f"{num(temp)}° water"])) or "not available yet"))
        facts.append(f"UV up to {num(uv)}" + (" (very high)" if uv >= 8 else "") + f". Sunrise {clock(day['sunrise'])}, sunset {clock(day['sunset'])}")
        rows = "".join(f"<tr><td>{clock(hour['time'][x])}</td><td>{num(hour['temperature_2m'][x])}°</td><td>{sky(hour['weather_code'][x], x >= 21)}</td>"
                       f"<td>{num(hour['precipitation_probability'][x])}%</td><td>{compass(hour['wind_direction_10m'][x])} {num(hour['wind_speed_10m'][x])}</td></tr>\n"
                       for x in (6, 9, 12, 15, 18, 21))
        out.append((f"{icon(code)} {num(hi)}°", f"""<details class="wx"><summary>{icon(code)} {num(hi)}° · {sky(code)} · \U0001F4A8 {compass(day['wind_direction_10m_dominant'])} {num(wind)} km/h{flags}</summary>
<p>{num(day['temperature_2m_min'])}–{num(hi)}°, feels like {num(day['apparent_temperature_max'])}°</p>
<ul>{"".join(f"<li>{x}</li>" for x in facts)}</ul>
{"".join(f'<p class="tip">{t}</p>' for t in tips)}
<details class="hours"><summary>Through the day</summary><div class="scroll"><table><tr><th>Time</th><th>Temp</th><th>Sky</th><th>Rain</th><th>Wind km/h</th></tr>
{rows}</table></div></details>
<p class="small">{esc(cfg["base"])}, updated {at}. Forecast: Open-Meteo.</p></details>
"""))
    return out


def fetch_weather(trip):
    page = Page(trip)
    c, n = page.cfg, len(page.days)
    start = dt.date.fromisoformat(c["start"])
    end = start + dt.timedelta(n - 1)
    today = dt.date.today()
    if end < today:
        return "the trip is over: delete the forecast automation"
    if (end - today).days > 15:
        return f"no forecast yet: it covers 16 days, try from {end - dt.timedelta(15)}"
    common = {"timezone": c["timezone"], "start_date": str(start), "end_date": str(end)}

    def get(base, lat, lon, **kw):
        return json.loads(http(base + "?" + urllib.parse.urlencode({"latitude": lat, "longitude": lon, **common, **kw})))
    w = get("https://api.open-meteo.com/v1/forecast", c["lat"], c["lon"],
            daily="weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,precipitation_sum,precipitation_probability_max,"
                  "wind_speed_10m_max,wind_gusts_10m_max,wind_direction_10m_dominant,uv_index_max,sunrise,sunset",
            hourly="temperature_2m,precipitation_probability,weather_code,wind_speed_10m,wind_direction_10m")
    if len(w["daily"]["time"]) != n or len(w["hourly"]["time"]) != 24 * n or None in w["daily"]["temperature_2m_max"]:
        raise Fail("Open-Meteo sent an incomplete forecast; the last one stays")
    (trip / "weather.json").write_text(json.dumps(w))
    if "sea" in c:
        try:
            m = get("https://marine-api.open-meteo.com/v1/marine", *c["sea"], daily="wave_height_max", hourly="sea_surface_temperature")
            if len(m["daily"]["time"]) == n:
                (trip / "marine.json").write_text(json.dumps(m))
        except (Fail, KeyError, ValueError) as e:
            print(f"sea forecast skipped: {e}", file=sys.stderr)
    return f"forecast saved for {start} to {end}"


# ---- network ----

def http(url, method="GET", data=None, headers=None, tries=4):
    for n in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, {**AGENT, **(headers or {})}, method=method), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            wait = int(e.headers.get("Retry-After") or 0) if (e.headers.get("Retry-After") or "0").isdigit() else 0
            if e.code not in (429, 502, 503) or wait > 60 or n == tries - 1:
                raise Fail(f"{urllib.parse.urlsplit(url).hostname}: HTTP {e.code}" + (f", retry after {wait} s" if wait else "")) from None
            time.sleep(max(wait, 5 * (n + 1)))
        except OSError as e:
            if n == tries - 1 or method != "GET":
                raise Fail(f"{urllib.parse.urlsplit(url).hostname}: {e}") from None
            time.sleep(3)


# ---- photos: Wikimedia Commons and Openverse, free licences only ----

def commons(**params):
    p = {"action": "query", "format": "json", "prop": "imageinfo", "iiprop": "size|extmetadata|url|mime",
         "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription", "iiurlwidth": 960, **params}
    for n in range(5):
        r = json.loads(http(COMMONS + "?" + urllib.parse.urlencode(p)))
        if "error" not in r:
            break
        time.sleep(5 * (n + 1))  # "search is too busy" comes as HTTP 200
    else:
        raise Fail("Commons: " + r["error"]["info"][:120])
    out = []
    for x in sorted(r.get("query", {}).get("pages", {}).values(), key=lambda x: x.get("index", 0)):
        i = (x.get("imageinfo") or [{}])[0]
        if i.get("mime", "").startswith("image/") and i.get("width", 0) >= 700:
            meta = {k: " ".join(html.unescape(re.sub("<[^>]*>", "", v["value"])).split()).replace("|", "/") for k, v in i["extmetadata"].items()}
            out.append({"ref": x["title"], "img": i["thumburl"], "url": i["descriptionurl"], "licence": meta.get("LicenseShortName", "?"),
                        "artist": meta.get("Artist", "unknown")[:60], "about": meta.get("ImageDescription", "")[:140]})
    return out


def openverse_item(x):
    return {"ref": "openverse:" + x["id"], "img": f"{OPENVERSE}{x['id']}/thumb/", "url": x.get("foreign_landing_url") or "",
            "licence": f"CC {x['license'].upper()} {x.get('license_version') or ''}".strip(), "artist": (x.get("creator") or "unknown").replace("|", "/")[:60],
            "about": " ".join((x.get("title") or "").split()) + " [" + ", ".join(t["name"] for t in (x.get("tags") or [])[:8]) + "]"}


def ffmpeg(*args):
    r = subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        raise Fail("ffmpeg: " + r.stderr.strip()[-200:])


def crop(src, dst, w, h, *codec):
    ffmpeg("-i", src, "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},format=rgb24", "-frames:v", 1, *codec, dst)


def find(a):
    if a.near:
        items = commons(generator="geosearch", ggsnamespace=6, ggslimit=40, ggsradius=a.radius, ggscoord="{}|{}".format(*a.near))
    elif a.openverse:  # searches are limited to about 10 a day; Flickr photos live here
        items = [openverse_item(x) for x in json.loads(http(OPENVERSE + "?" + urllib.parse.urlencode(
            {"q": a.text, "page_size": 20, "license": "by,by-sa,by-nc,by-nc-sa,cc0,pdm"})))["results"]]
    else:
        items = commons(generator="search", gsrnamespace=6, gsrlimit=24, gsrsearch=a.text + " filetype:bitmap")
    if not items:
        print("nothing found")
        return
    d = Path(tempfile.mkdtemp(prefix="trip-photos-", dir=os.environ.get("TMPDIR") or None))
    shown = 0
    for i in items[:24]:
        try:
            (d / "in").write_bytes(http(i["img"]))
            crop(d / "in", d / f"{shown + 1:02}.png", 240, 160)
        except Fail as e:
            print(f"skipped {i['ref']}: {e}", file=sys.stderr)
            continue
        shown += 1
        print(f"{shown:2} {i['ref']} | {i['licence']} | {i['about']}")
        time.sleep(0.5)
    if shown:
        ffmpeg("-i", d / "%02d.png", "-vf", f"tile=6x{(shown + 5) // 6}:padding=4", "-frames:v", 1, d / "sheet.png")
        print(f"look at them, left to right, 6 a row: {d / 'sheet.png'}")


def photo(a):
    trip = Path(a.trip)
    if not re.fullmatch(r"[a-z][a-z0-9]*", a.id):
        raise Fail("a photo id is lowercase letters and digits, e.g. pier1")
    if "|" in a.caption + a.artist + a.licence:
        raise Fail("no | in a caption or credit")
    if a.source.startswith("File:"):
        found = commons(titles=a.source)
        if not found:
            raise Fail("not on Commons, or narrower than 700 px")
        i = found[0]
    elif a.source.startswith("openverse:"):
        i = openverse_item(json.loads(http(OPENVERSE + a.source.removeprefix("openverse:") + "/")))
    else:
        if not a.artist:
            raise Fail("a local file needs --artist (and --licence unless it's the user's own)")
        i = {"artist": a.artist, "licence": a.licence, "url": ""}
    if "ND" in re.split("[ -]", i["licence"].upper()):
        raise Fail(f"{i['licence']}: no derivatives, so it can't be cropped")
    (trip / "photos").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        src = Path(a.source).resolve() if "img" not in i else Path(t) / "in"
        if "img" in i:
            src.write_bytes(http(i["img"]))
        crop(src, trip / "photos" / f"{a.id}.webp", 640, 427, "-c:v", "libwebp", "-quality", 60)
    keep = [s for s in lines(trip / "photos.txt") if s.split("|")[0] != a.id]
    (trip / "photos.txt").write_text("\n".join([*keep, "|".join([a.id, a.caption, i["artist"], i["licence"], i["url"]])]) + "\n")
    print(f"{a.id}: {a.caption} ({i['artist']}, {i['licence']})")


# ---- artifactory ----

def art(trip):
    f = trip / "art.json"
    if not f.exists():
        raise Fail("not published yet: trip-planner publish DIR (add --feedback if the user wants comments)")
    a = json.loads(f.read_text())
    return a, {"Authorization": "Bearer " + a["edit_key"]}


def publish(a):
    trip = Path(a.trip)
    f = trip / "art.json"
    if not f.exists():
        data = Page(trip).build().encode()
        r = json.loads(http(ARTIFACTORY + ("/?feedback" if a.feedback else "/"), "POST", data, {"Content-Type": "text/html"}, tries=1))
        with open(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as o:
            json.dump(r, o)
        if not a.feedback:
            print("published:", r["url"])
            return
        # fall through: the hint on the page depends on art.json, so build it again
    elif a.feedback and "comment_url" not in json.loads(f.read_text()):
        raise Fail("this page was published without comments and can't get them later: move art.json away and publish anew")
    info, key = art(trip)
    http(info["url"], "PUT", Page(trip).build().encode(), {"Content-Type": "text/html", **key})
    print("published:", info["url"])
    if "comment_url" in info:
        print("comment link (private, for the user only):", info["comment_url"])


def wait(a):
    info, key = art(Path(a.trip))
    while not (c := http(f"{info['url']}/comments?after={a.after}", headers=key, tries=30).decode().strip()):
        time.sleep(10)
    print(c)


def reply(a):
    info, key = art(Path(a.trip))
    http(f"{info['url']}/comments/{a.n}?status={a.status}", "PUT", a.text.encode(), key)
    print("replied")


def init(a):
    trip = Path(a.trip)
    if trip.exists() and any(trip.iterdir()):
        raise Fail(f"{trip} is not empty")
    trip.mkdir(parents=True, exist_ok=True)
    for f in (ASSETS / "example").iterdir():
        shutil.copyfile(f, trip / f.name)
    print(f"example trip in {trip}: edit trip.json, routes.txt and more.html")


def build(a):
    n = len(Page(Path(a.trip)).build().encode())
    print(f"{Path(a.trip) / 'page.html'}: {n} bytes")


def weather(a):
    print(fetch_weather(Path(a.trip)))
    if a.publish:
        publish(argparse.Namespace(trip=a.trip, feedback=False))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trip-planner", description="Photo-first trip pages on the artifactory.")
    sub = ap.add_subparsers(required=True)

    def cmd(name, fn, text, trip=True):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(fn=fn)
        if trip:
            p.add_argument("trip", metavar="DIR")
        return p
    cmd("init", init, "copy the example trip into an empty DIR")
    p = cmd("find", find, "search free photos and make a contact sheet", trip=False)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("text", nargs="?")
    g.add_argument("--near", nargs=2, type=float, metavar=("LAT", "LON"))
    p.add_argument("--radius", type=int, default=1500, help="metres, with --near")
    p.add_argument("--openverse", action="store_true", help="search Openverse (Flickr) instead of Commons; about 10 searches a day")
    p = cmd("photo", photo, "add a photo, cropped and credited")
    p.add_argument("id")
    p.add_argument("source", help="'File:...' or 'openverse:...' from find, or a local file")
    p.add_argument("caption", help="what is really in the picture")
    p.add_argument("--artist", default="")
    p.add_argument("--licence", default="own photo")
    cmd("build", build, "write DIR/page.html")
    p = cmd("publish", publish, "build, then publish or replace the page at the same URL")
    p.add_argument("--feedback", action="store_true", help="first time only, and only if the user asked for comments")
    p = cmd("weather", weather, "fetch the forecast")
    p.add_argument("--publish", action="store_true")
    p = cmd("wait", wait, "wait for a comment newer than AFTER and print it")
    p.add_argument("after", type=int)
    p = cmd("reply", reply, "answer comment N")
    p.add_argument("n", type=int)
    p.add_argument("status", choices=["working", "done", "question"])
    p.add_argument("text")
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except (Fail, FileNotFoundError, json.JSONDecodeError) as e:
        sys.exit(f"trip-planner: {e}")


if __name__ == "__main__":
    main()
