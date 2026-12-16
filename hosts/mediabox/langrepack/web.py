"""langrepack-web: a phone page over the langrepack queue, behind `tailscale serve` (tailnet only).

Listens on a unix socket that only tailscaled (root) can reach; serve adds Tailscale-User-Login, and only the
node owner's login (resolved at start into ALLOWED, never in the repo) gets the page. Everything else gets 403.
Buttons POST (same-origin + token + identity) and run the langrepack CLI, which takes the queue lock: the page
never writes job files itself, and nothing here deletes files or touches the library.
"""
import hmac
import html
import json
import os
import re
import secrets
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlsplit

JOBS = os.environ.get("LANGREPACK_JOBS", "/srv/media/Transmission/repack/jobs")
LOGS = os.environ.get("LANGREPACK_LOGS", "/srv/media/Transmission/repack/logs")
OUT = os.environ.get("LANGREPACK_OUT", "/srv/media/Transmission/repack/out")  # dub clips: out/<id>/samples/<n>.mp3
ALLOWED = os.environ.get("LANGREPACK_WEB_ALLOWED", "/run/langrepack-web/allowed")
SOCKET = os.environ.get("LANGREPACK_WEB_SOCKET", "/run/langrepack-web/web.sock")
CLI = os.environ.get("LANGREPACK_BIN", "langrepack")
TOKEN = secrets.token_urlsafe(32)  # CSRF token, per process (a restart just needs a page reload)
FLASH = []  # one owner: results of actions (a click's, or a queued one's when it ends), shown once on the next page
# Actions that met a busy queue (exit 75: a merge holds the lock for minutes) wait here, by the id they were posted
# for, and a thread retries them every RETRY s for up to 40 tries (20 min); the card shows them as queued. A restart
# forgets them: the card then no longer shows "queued".
PENDING = {}
LOCK = threading.Lock()
RETRY = float(os.environ.get("LANGREPACK_WEB_RETRY", "30"))  # tests make it short

ORDERED = ("need_rus", "donor_download", "ready", "retag")  # states the queue order matters for
EXEMPTABLE = ("need_rus", "review", "confirm_lang", "rus_only")  # langrepack exempt allows more; keep it to these
INVESTIGABLE = ("review", "confirm_lang", "donor_download", "need_rus")  # stuck or failed: an agent can look

# each state's pill text and what it means (the key at the top of the page)
STATES = {
    "donor_download": ("downloading Russian audio", "a release with Russian audio (the donor) is downloading"),
    "ready": ("ready to merge", "the Russian audio is here; the timer merges one per 15 min, 09:00-20:00"),
    "retag": ("fixing track labels", "has Belarusian and Russian already; only the track order or labels get fixed"),
    "merging": ("merging", "the Russian audio is being lined up and added to the file"),
    "verified": ("merged", "the merged file passed its check; it goes into the library next"),
    "swapped": ("in the library", "the new file is in the library; the donor download gets removed"),
    "review": ("needs a look", "no donor worked, or the merge failed its check: decide, or start an investigation"),
    "confirm_lang": ("languages unknown", "the audio tracks have no language tags: say which is Belarusian"),
    "need_rus": ("looking for Russian audio", "the timer searches for a donor (3 downloads at a time, in queue order)"),
    "done": ("done", "finished: the library file has the Russian audio"),
    "exempt": ("skipped", "on the exceptions list (e.g. no Russian dub exists): never touched"),
    "rus_only": ("Russian only", "has Russian but no Belarusian: waits for a Belarusian release"),
}


def label(st):
    return STATES.get(st, (st.replace("_", " "),))[0]


# pill colour per state; active work first, then what needs a human, then waiting, then finished
# tabs, and their sections in page order: (section, tab, states, one-line note)
TABS = [("working", "Working"), ("todo", "To-do"), ("done", "Done"), ("skipped", "Skipped")]
SECTIONS = [
    ("In progress", "working", ["merging", "verified", "swapped", "donor_download"],
     "downloading Russian audio, merging, or going into the library right now"),
    ("Needs you", "todo", ["review", "confirm_lang"], "stuck: your decision, or an investigation agent"),
    ("Next to merge", "todo", ["ready", "retag"], "Russian audio is here; merged one per 15 min, 09:00-20:00, in this order"),
    ("Waiting for a donor", "todo", ["need_rus"], "no Russian audio found yet; the timer keeps searching"),
    ("Finished", "done", ["done"], "the library files have the Russian audio (series: every episode)"),
    ("Skipped", "skipped", ["exempt"], "on the exceptions list"),
    ("Russian only", "skipped", ["rus_only"], "has Russian but no Belarusian: waits for a Belarusian release"),
]
# a season goes to its most urgent episode's section; it is Finished only when every episode is done
PRECEDENCE = ["Needs you", "In progress", "Next to merge", "Waiting for a donor", "Russian only", "Skipped", "Finished"]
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


FAILED = {  # langrepack's needs-review verdicts, in plain words
    "too few good windows": "too few moments where the two audio tracks could be matched",
    "too few windows agree": "the matched moments disagree on the shift",
    "different cut (offset clusters)": "the donor seems to be a different cut of the film",
}
HOW = {"constant": "a fixed shift", "pal": "a PAL speed fix", "drift-corrected": "a slow-drift fix"}


def sync_text(r):
    """The last merge's sync in plain words: how the Russian audio was lined up, how well, and the check."""
    if not r:
        return ""
    if r.get("error"):
        return "the last merge attempt crashed"
    verdict = r.get("verdict") or ""
    if verdict.startswith("needs-review: "):
        why = verdict.removeprefix("needs-review: ")
        return "could not line up the Russian audio: " + FAILED.get(why, why)
    bits = [f"lined up with {HOW[verdict]}" if verdict in HOW else verdict]
    v = r.get("verify_2") or r.get("verify_1") or {}
    if r.get("sync_quality") == "tight":
        bits.append("tight match")
    elif r.get("sync_quality") == "loose":
        bits.append(f"loose match (spread {v['spread_ms']:.0f} ms)" if v.get("spread_ms") is not None else "loose match")
    if "verified" in r:
        bits.append({True: "checked after merging", False: "failed the check after merging"}.get(r["verified"], "not checked yet"))
    return ", ".join(b for b in bits if b)


def card(j, now, ep=False):
    """One job's card; ep: an episode inside its season's card (titled SxxEyy, priority set on the season)."""
    e = html.escape
    d = j.get("donor") or {}
    h = (j.get("history") or [{}])[-1]
    tone = TONE.get(j["state"], "mute")
    title = f"{j.get('title') or j['id']}" + (f" ({j['year']})" if j.get("year") else "")
    if ep:
        title = f"S{j['season']:02}E{j['episode']:02}"
    prio = f'<span class="prio">#{e(str(j["priority"]))}</span>' if j.get("priority") and not ep else ""
    if j.get("investigation"):
        prio += f'<span class="pill act">investigating · {e(str(j["investigation"].get("terminal") or ""))}</span>'
    elif j.get("investigate_request"):
        prio += '<span class="pill wait">investigation requested</span>'
    if j["id"] in PENDING:
        prio += f'<span class="pill wait">queued: {e(PENDING[j["id"]]["a"])} (queue busy, retrying)</span>'
    rows = [f'<div class="top"><span class="pill {tone}">{e(label(j["state"]))}</span>{prio}'
            f'<h2>{e(title)}</h2></div>']
    m = re.match(r"(\d+(?:\.\d+)?)%", str(d.get("progress") or ""))
    if j["state"] == "donor_download" and d:
        pct = float(m.group(1)) if m else 0.0
        rows.append(f'<div class="bar"><i style="width:{pct:.0f}%"></i></div>'
                    f'<p class="sub">donor {e(str(d.get("progress") or "waiting for metadata"))} · {e(d.get("name") or d.get("title") or "")}</p>')
    s = sync_text(last_report(j)) if j["state"] not in ("need_rus", "donor_download") else ""
    if s:
        rows.append(f'<p class="sub">sync: {e(s)}</p>')
    q = j.get("question")
    if q:
        rows.append(f'<p class="q">Question: {e(q.get("q") or "")}</p>')
        if q.get("answer"):
            rows.append(f'<p class="sub">answered: {e(q["answer"]["text"])} (passing it to the agent)</p>')
    rows.append(f'<p class="note">{e(h.get("note") or "")}</p>'
                f'<p class="when">{e(ago(h.get("t") or j.get("updated") or now, now))}</p>')
    if j["state"] == "review" and j.get("candidates"):
        rows.append(f'<p class="acts"><a class=btn href="/langrepack/dubs?id={quote(j["id"], safe="")}&tab=todo">'
                    f'Pick the Russian dub by ear ({len(j["candidates"])}) →</a></p>')
    elif j["state"] == "review" and j.get("samples_wanted"):
        rows.append('<p class="sub">dub clips requested: they appear here after the next timer run (within 15 min)</p>')
    rows.append(actions(j, ep))
    return '<article class="card">' + "".join(rows) + "</article>"


def season_of(j):
    return (j["series"], j["season"]) if j.get("series") and isinstance(j.get("season"), int) else None


def season_prefix(eps, jobs):
    """The id prefix that `langrepack priority` sets the whole season with; None if it would catch other jobs."""
    p = os.path.commonprefix([j["id"] for j in eps])
    mine = {j["id"] for j in eps}
    return p if p and all(j["id"] in mine for j in jobs if j["id"].startswith(p)) else None


def section_of(js):
    """The section for a film (one job) or a season (its episodes); a question puts it under Needs you."""
    if any(j.get("question") and not j["question"].get("answer") for j in js):
        return "Needs you"
    states = {name: ss for name, _, ss, _ in SECTIONS}
    for name in PRECEDENCE:
        if any(j["state"] in states[name] for j in js):
            return name
    return None


def season_card(eps, jobs, now):
    """One card per season: episode counts per state, season priority buttons, the episodes' own cards inside."""
    e = html.escape
    j0 = eps[0]
    counts = {}
    for j in eps:
        counts[j["state"]] = counts.get(j["state"], 0) + 1
    order = [s for _, _, ss, _ in SECTIONS for s in ss]
    pills = "".join(f'<span class="pill {TONE.get(s, "mute")}">{n} {e(label(s))}</span>'
                    for s, n in sorted(counts.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99))
    prio = max(j.get("priority", 0) for j in eps)
    if prio:
        pills += f'<span class="prio">#{prio}</span>'
    queued = [PENDING[j["id"]]["a"] for j in eps if j["id"] in PENDING]
    if queued:
        pills += f'<span class="pill wait">queued: {e(", ".join(queued))} (queue busy, retrying)</span>'
    busy = sum(1 for j in eps if j.get("investigation") or j.get("investigate_request"))
    if busy:
        pills += f'<span class="pill act">{busy} investigating</span>'
    title = f"{j0.get('series')}" + (f" ({j0['year']})" if j0.get("year") else "") + f" · Season {j0['season']}"
    rows = [f'<div class="top">{pills}<h2>{e(title)}</h2></div>']
    dl = next((j for j in eps if j["state"] == "donor_download" and j.get("donor")), None)
    if dl:
        m = re.match(r"(\d+(?:\.\d+)?)%", str(dl["donor"].get("progress") or ""))
        rows.append(f'<div class="bar"><i style="width:{float(m.group(1)) if m else 0.0:.0f}%"></i></div>'
                    f'<p class="sub">season donor {e(str(dl["donor"].get("progress") or "waiting for metadata"))}</p>')
    last = max(eps, key=lambda j: (j.get("history") or [{}])[-1].get("t") or 0)
    h = (last.get("history") or [{}])[-1]
    rows.append(f'<p class="note">E{last["episode"]:02}: {e(h.get("note") or "")}</p>'
                f'<p class="when">{e(ago(h.get("t") or last.get("updated") or now, now))}</p>')
    pre = season_prefix(eps, jobs)
    if pre and any(j["state"] in ORDERED for j in eps):
        btn = '<button name=a value=snext>Do season next</button><button name=a value=sup aria-label="season priority up">▲</button>'
        if prio:
            btn += '<button name=a value=sdown aria-label="season priority down">▼</button>'
        rows.append(f'<form method=post class=acts><input type=hidden name=t value="{TOKEN}">'
                    f'<input type=hidden name=id value="{e(pre)}">{btn}</form>')
    rows.append(group_exempt(j0, eps, jobs))
    urgent = any(j["state"] in ("review", "confirm_lang") or j.get("question") for j in eps)
    inner = "".join(card(j, now, ep=True) for j in sorted(eps, key=lambda j: j["episode"]))
    rows.append(f'<details class=ex{" open" if urgent else ""}><summary>Episodes · {len(eps)}</summary>{inner}</details>')
    return '<article class="card">' + "".join(rows) + "</article>"


def series_of(j):
    return (j.get("series"), j.get("year"))


def group(a, job, jobs):
    """The episodes a season (s...) or series (r...) exempt button acts on: the job's season, or every season of its show."""
    if not season_of(job):
        return []
    if a[0] == "r":
        return [j for j in jobs if season_of(j) and series_of(j) == series_of(job)]
    return [j for j in jobs if season_of(j) == season_of(job)]


def group_commands(a, job, jobs, why):
    """One `langrepack exempt|unexempt` per episode that can take it (finished or busy episodes are left as they are)."""
    eps = group(a, job, jobs)
    if a in ("sexempt", "rexempt") and why:
        return [["exempt", "--", j["id"], f"{why} (user, web)"] for j in eps if j["state"] in EXEMPTABLE]
    if a in ("sunexempt", "runexempt"):
        return [["unexempt", "--", j["id"], "user, web"] for j in eps if j["state"] == "exempt"]
    return []


def group_exempt(j0, eps, jobs):
    """Season card: exempt (or unexempt) the season, or the whole show when it has more than one season."""
    e = html.escape
    hidden = f'<input type=hidden name=t value="{TOKEN}"><input type=hidden name=id value="{e(j0["id"])}">'
    show = group("rexempt", j0, jobs)
    many = len({season_of(j) for j in show}) > 1
    out = ""
    n, ns = (sum(1 for j in js if j["state"] in EXEMPTABLE) for js in (eps, show))
    if n or (many and ns):
        btn = f'<button name=a value=sexempt>Exempt season ({n})</button>' if n else ""
        if many and ns:
            btn += f'<button name=a value=rexempt>Exempt whole series ({ns})</button>'
        out += (f'<details class=ex><summary>Exempt…</summary><form method=post class=acts>{hidden}'
                '<input name=why maxlength=200 placeholder="why (e.g. no Russian dub exists)" required>'
                f'{btn}</form><p class="sub">Counts are the episodes waiting or in review;'
                ' finished or busy ones stay as they are.</p></details>')
    n, ns = (sum(1 for j in js if j["state"] == "exempt") for js in (eps, show))
    btn = f'<button name=a value=sunexempt>Unexempt season ({n})</button>' if n else ""
    if many and ns > n:
        btn += f'<button name=a value=runexempt>Unexempt whole series ({ns})</button>'
    if btn:
        out += f'<form method=post class=acts>{hidden}{btn}</form>'
    return out


def items(jobs, now):
    """(section, render) in queue order: a film's card, or a season's card at its first episode's place.
    Rendered on demand: the page only draws the open tab."""
    seasons = {}
    for j in jobs:
        k = season_of(j)
        if k:
            seasons.setdefault(k, []).append(j)
    out, seen = [], set()
    for j in jobs:
        k = season_of(j)
        if not k:
            out.append((section_of([j]), lambda j=j: card(j, now)))
        elif k not in seen:
            seen.add(k)
            out.append((section_of(seasons[k]), lambda k=k: season_card(seasons[k], jobs, now)))
    return out


def actions(j, ep=False):
    """Buttons for this job; each posts {t, id, a} back to this page. An episode's priority is set on its season."""
    e = html.escape
    hidden = f'<input type=hidden name=t value="{TOKEN}"><input type=hidden name=id value="{e(j["id"])}">'
    btn = []
    if j["state"] in ORDERED and not ep:
        btn.append('<button name=a value=next>Do next</button><button name=a value=up aria-label="priority up">▲</button>')
        if j.get("priority"):
            btn.append('<button name=a value=down aria-label="priority down">▼</button>')
    if j["state"] == "donor_download":
        btn.append('<button name=a value=nudge>Nudge donor</button>')
    if j["state"] == "exempt":
        btn.append('<button name=a value=unexempt>Unexempt</button>')
    if may_sample(j):
        btn.append('<button name=a value=samples>Make dub clips to listen to</button>')
    out = f'<form method=post class=acts>{hidden}{"".join(btn)}</form>' if btn else ""
    if j["state"] in EXEMPTABLE:  # behind a disclosure: a reason to type is the confirmation
        out += (f'<details class=ex><summary>Exempt…</summary><form method=post class=acts>{hidden}'
                '<input name=why maxlength=200 placeholder="why (e.g. no Russian dub exists)" required>'
                '<button name=a value=exempt>Exempt</button></form></details>')
    q = j.get("question")
    if q and not q.get("answer"):  # option buttons carry their text as `why`; the free-text form below is the fallback
        opts = "".join(f'<button name=why value="{e(o)}">{e(o)}</button>' for o in q.get("options") or [])
        if opts:
            out += f'<form method=post class=acts>{hidden}<input type=hidden name=a value=answer>{opts}</form>'
        out += (f'<form method=post class=acts>{hidden}'
                '<input name=why maxlength=500 placeholder="your answer" required>'
                '<button name=a value=answer>Answer</button></form>')
    if investigable(j):
        out += (f'<details class=ex><summary>Investigate…</summary><form method=post class=acts>{hidden}'
                '<input name=why maxlength=200 placeholder="what to look at (optional)">'
                '<button name=a value=investigate>Start an agent</button></form></details>')
    return out


def may_sample(j):
    """A review job whose donor has several Russian files or tracks and no clips yet (`langrepack samples` checks it)."""
    note = ((j.get("history") or [{}])[-1].get("note") or "")
    unclear = "none clearly the dub" in note or "none titled as the dub" in note
    return j["state"] == "review" and not j.get("candidates") and not j.get("samples_wanted") and unclear


def clip_of(j, n):
    """Candidate n's clip, only if it is a file inside out/<id>/samples/ (the job file names it)."""
    cs = j.get("candidates") or []
    if j["state"] != "review" or not 0 <= n < len(cs) or not cs[n].get("clip"):
        return None
    d = os.path.realpath(os.path.join(OUT, j["id"], "samples"))
    f = os.path.realpath(cs[n]["clip"])
    return f if os.path.dirname(f) == d and os.path.isfile(f) else None


def dubs_page(j):
    """The dub candidates of one review job: a player and a "Use this" button each. Its own page: the queue page
    reloads every 30 s, which would stop a clip mid-way."""
    e = html.escape
    hidden = f'<input type=hidden name=t value="{TOKEN}"><input type=hidden name=id value="{e(j["id"])}">'
    at = j.get("sample_at")
    title = f"{j.get('title') or j['id']}" + (f" ({j['year']})" if j.get("year") else "")
    if j.get("episode") is not None:
        title = f"{j.get('series') or title} S{j['season']:02}E{j['episode']:02}"
    rows = []
    for n, c in enumerate(j.get("candidates") or []):
        src = f"/langrepack/sample?id={quote(j['id'], safe='')}&n={n}"
        player = (f'<audio controls preload=none src="{e(src)}"></audio>' if clip_of(j, n)
                  else '<p class="sub">no clip (it could not be cut)</p>')
        rows.append(f'<article class="card"><h2>{n + 1}. {e(c.get("label") or os.path.basename(c["file"]))}</h2>'
                    f'<p class="sub">{e(os.path.basename(c["file"]))}</p>{player}'
                    f'<form method=post class=acts>{hidden}<input type=hidden name=a value=pick>'
                    f'<button name=why value={n}>Use this one</button></form></article>')
    when = f"{int(at // 60)}:{int(at % 60):02}" if isinstance(at, (int, float)) else "the same moment"
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'><title>langrepack · dubs</title>"
            f"<style>{CSS}</style></head><body><main><header><h1>Pick the dub</h1>"
            '<a class=stamp href="/langrepack?tab=todo">← back</a></header>'
            f'<p class="intro">{e(title)}: the donor has several Russian audio tracks and none is clearly the dub. '
            f"Each clip is the same minute of the film (from {when}). Listen, then pick one: it merges at the next "
            f"timer run in the window.</p>{''.join(rows)}</main></body></html>")


def investigable(j):
    return j["state"] in INVESTIGABLE and not j.get("investigation") and not j.get("investigate_request")


def season_command(a, pre, jobs):
    """Season priority buttons: `langrepack priority <prefix> [N]` sets every episode of the season."""
    eps = [j for j in jobs if j["id"].startswith(pre)]
    keys = {season_of(j) for j in eps}
    if len(keys) != 1 or None in keys or season_prefix(eps, jobs) != pre:
        return None
    if not any(j["state"] in ORDERED for j in eps):
        return None
    p = max(j.get("priority", 0) for j in eps)
    if a == "snext":
        return ["priority", "--", pre]
    if a == "sup":
        return ["priority", "--", pre, str(p + 1)]
    if a == "sdown" and p > 0:
        return ["priority", "--", pre, str(p - 1)]
    return None


def command(a, job, why):
    """The langrepack argv for a button, or None. Ids go after `--`, never through a shell."""
    p = job.get("priority", 0)
    st = job["state"]
    if a == "next" and st in ORDERED:
        return ["priority", "--", job["id"]]
    if a == "up" and st in ORDERED:
        return ["priority", "--", job["id"], str(p + 1)]
    if a == "down" and st in ORDERED and p > 0:
        return ["priority", "--", job["id"], str(p - 1)]
    cs = job.get("candidates") or []
    if a == "pick" and st == "review" and why.isdigit() and int(why) < len(cs):
        c = cs[int(why)]  # options before `--`: after it argparse takes everything as a positional
        return ["choose"] + [str(x) for x in c.get("args") or []] + ["--", job["id"], c["file"]]
    if a == "samples" and may_sample(job):
        return ["samples", "--", job["id"]]
    if a == "nudge" and st == "donor_download":
        return ["nudge", "--", job["id"]]
    if a == "exempt" and st in EXEMPTABLE and why:
        return ["exempt", "--", job["id"], f"{why} (user, web)"]
    if a == "unexempt" and st == "exempt":
        return ["unexempt", "--", job["id"], "user, web"]
    q = job.get("question")
    if a == "answer" and q and not q.get("answer") and why:  # eugene's path unit types it into the agent's tab
        return ["ask", "--answer", "--", job["id"], why]
    if a == "investigate" and investigable(job):  # only recorded here; eugene's path unit starts the agent
        return ["investigating", "--request", "--", job["id"]] + ([why] if why else [])
    return None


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
.q{margin:8px 0 0;font-weight:600;color:var(--warn)}
.acts{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0 0}
.acts button{font:inherit;font-size:14px;min-height:40px;min-width:44px;padding:6px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
.btn{display:inline-block;font-size:14px;padding:9px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--act);text-decoration:none}
audio{width:100%;margin:10px 0 0}
.acts input{font:inherit;font-size:14px;flex:1 1 200px;min-height:40px;padding:6px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg)}
.card .card{margin:8px 0 0;padding:10px 12px;border-radius:10px}
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 8px}
.tabs a{font-size:14px;padding:6px 12px;border-radius:999px;border:1px solid var(--line);color:var(--fg);text-decoration:none}
.tabs a[aria-current]{background:var(--fg);color:var(--bg);border-color:var(--fg)}.tabs a[aria-current] .warn{color:inherit}
.intro{margin:-4px 0 8px;font-size:13px;color:var(--mute)}
.key ul{margin:0 0 8px;padding:0 0 0 4px;list-style:none;font-size:14px}.key li{margin:0 0 8px}
.key>summary{margin:8px 0}
.ex>summary{margin:10px 0 0;text-transform:none;letter-spacing:0;font-size:14px}
.flash{background:var(--card);border:1px solid var(--act);border-radius:12px;padding:10px 14px;margin:8px 0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px}
.flash.bad{border-color:var(--warn)}
details>summary{cursor:pointer;color:var(--mute);margin:20px 0 8px;font-size:13px;text-transform:uppercase;letter-spacing:.06em}
"""


def key():
    """What the labels and buttons mean, folded at the top."""
    rows = "".join(f'<li><span class="pill {TONE.get(s, "mute")}">{label(s)}</span> {m}</li>' for s, (_, m) in STATES.items())
    rows += ('<li><b>#3</b> priority: higher goes first (no number = 0). <b>Do next</b> puts it above all;'
             ' <b>▲ ▼</b> one step up or down. A season card sets all its episodes.</li>'
             '<li><b>Sync</b>: how the Russian audio was lined up with the film (a fixed shift, a PAL speed fix or a'
             ' slow-drift fix), how well (tight: within 5 ms), and whether the merged file passed its check.</li>'
             '<li><b>Nudge donor</b>: restart a download that is stuck. <b>Exempt</b>: put on the exceptions list.'
             ' <b>Investigate</b>: start an agent that finds out why it is stuck (it may ask you a question here).</li>')
    return f'<details class=key><summary>What the labels mean</summary><ul>{rows}</ul></details>'


def page(jobs, now, flash=None, tab="working"):
    its = items(jobs, now)
    tab_of = {name: t for name, t, _, _ in SECTIONS}
    count = {t: sum(1 for sec, _ in its if tab_of.get(sec, "todo") == t) for t, _ in TABS}
    need = sum(1 for sec, _ in its if sec == "Needs you")
    nav = ""
    for t, name in TABS:
        extra = f' <b class="warn">· {need} need you</b>' if t == "todo" and need else ""
        nav += f'<a href="/langrepack?tab={t}"{" aria-current=page" if t == tab else ""}>{name} · {count[t]}{extra}</a>'
    parts = [f"<nav class=tabs>{nav}</nav>"]
    if flash:
        ok, text = flash
        parts.append(f'<div class="flash{"" if ok else " bad"}">{html.escape(text)}</div>')
    parts.append(key())
    for name, t, _, note in SECTIONS:
        cards = [render() for sec, render in its if sec == name] if t == tab else []
        if cards:
            parts.append(f'<h3>{name} · {len(cards)}</h3><p class="intro">{note}</p>' + "".join(cards))
    other = [render() for sec, render in its if sec is None] if tab == "todo" else []
    if other:
        parts.append(f"<h3>Other · {len(other)}</h3>" + "".join(other))
    if not count[tab]:
        parts.append('<p class="intro">Nothing here.</p>')
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<meta http-equiv=refresh content=30><title>langrepack</title>"
            f"<style>{CSS}</style></head><body><main><header><h1>langrepack</h1>"
            f"<span class=stamp>{time.strftime('%H:%M', time.localtime(now))} · refreshes every 30 s</span></header>"
            f"{''.join(parts)}</main></body></html>")


class Handler(BaseHTTPRequestHandler):
    server_version = "langrepack-web"
    sys_version = ""

    def send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; media-src 'self'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on the forms' POSTs, which same_origin refuses
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def identity_ok(self):
        want = allowed_login()
        return bool(want) and self.headers.get("Tailscale-User-Login", "") == want

    def do_GET(self):
        if not self.identity_ok():
            return self.send(403, "forbidden\n", "text/plain; charset=utf-8")
        u = urlsplit(self.path)
        if u.path in ("/dubs", "/sample"):
            return self.dubs(u)
        with LOCK:
            msgs, FLASH[:] = FLASH[:], []
        flash = (all(ok for ok, _ in msgs), "\n\n".join(t for _, t in msgs)) if msgs else None
        try:
            body = page(load_jobs(), time.time(), flash, tab_in(self.path))
        except Exception as e:  # show the error type, never a page half-rendered
            return self.send(500, f"error: {type(e).__name__}\n", "text/plain; charset=utf-8")
        self.send(200, body)

    do_HEAD = do_GET

    def dubs(self, u):
        """/dubs?id=: the dub candidates page; /sample?id=&n=: one clip (Range requests: Safari plays only with them)."""
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        j = next((j for j in load_jobs() if j["id"] == q.get("id")), None)
        if u.path == "/dubs":
            if not j or j["state"] != "review" or not j.get("candidates"):
                return self.send(404, "no dubs to pick for this job (any more)\n", "text/plain; charset=utf-8")
            return self.send(200, dubs_page(j))
        f = clip_of(j, int(q["n"])) if j and q.get("n", "").isdigit() else None
        if not f:
            return self.send(404, "no such clip\n", "text/plain; charset=utf-8")
        size = os.path.getsize(f)
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start, end = int(m.group(1)), min(int(m.group(2) or end), end)
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                b = fh.read(min(65536, left))
                if not b:
                    break
                self.wfile.write(b)
                left -= len(b)

    def same_origin(self):
        """The Origin must be this page's host (serve forwards Host); Sec-Fetch-Site, if sent, must agree."""
        origin = urlsplit(self.headers.get("Origin", ""))
        hosts = {h for h in (self.headers.get("Host"), self.headers.get("X-Forwarded-Host")) if h}
        site = self.headers.get("Sec-Fetch-Site")
        return bool(origin.netloc) and origin.netloc in hosts and site in (None, "same-origin")

    def do_POST(self):
        if not self.identity_ok():
            return self.send(403, "forbidden\n", "text/plain; charset=utf-8")
        if not self.same_origin():
            audit("refused", "-", f"cross-origin (Origin {self.headers.get('Origin')!r}, Sec-Fetch-Site {self.headers.get('Sec-Fetch-Site')!r})")
            return self.send(403, "cross-origin request refused\n", "text/plain; charset=utf-8")
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= 4096 or not self.headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
            return self.send(400, "bad request\n", "text/plain; charset=utf-8")
        f = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
        if not hmac.compare_digest(f.get("t", ""), TOKEN):
            audit("refused", f.get("id", "-"), "bad token")
            flash(False, "The page was stale (server restarted): it is reloaded now, press again.")
            return self.back()
        a, jid, why = f.get("a", ""), f.get("id", ""), " ".join(f.get("why", "").split())[:500]
        jobs = load_jobs()
        job = next((j for j in jobs if j["id"] == jid), None)
        if a in GROUP:
            cmds = group_commands(a, job, jobs, why) if job else []
        else:
            argv = season_command(a, jid, jobs) if a in ("snext", "sup", "sdown") else command(a, job, why) if job else None
            cmds = [argv] if argv else []
        if jid in PENDING:
            audit(a, jid, "refused: an earlier action is queued")
            flash(False, f"{a}: an earlier action on this card ({PENDING[jid]['a']}) is still queued; it runs by itself")
            return self.back()
        if not cmds:
            audit(a, jid, "refused: not allowed in this state")
            flash(False, f"{a}: not possible here any more (page was out of date?)")
            return self.back()
        name = (job or {}).get("title") or jid
        if a in GROUP:
            name = f"{job.get('series')} · " + ("whole series" if a[0] == "r" else f"Season {job['season']}")
        p = {"a": a, "name": name, "cmds": cmds, "done": 0, "group": a in GROUP, "tries": 1}
        rc, out = attempt(p)
        audit(a, jid, f"rc={rc}" + (f" {p['done']}/{p['done'] + len(p['cmds'])}" if p["group"] else ""))
        if rc == 75:
            with LOCK:
                PENDING[jid] = p
            flash(False, f"{progress(p)}NOT done yet: the queue is busy (a merge can hold it for minutes). It is queued: "
                  f"retried every {RETRY:.0f} s for up to {TRIES * RETRY / 60:.0f} min, the card shows 'queued', "
                  "and the result appears here.")
        else:
            flash(*outcome(p, rc, out))
        self.back()

    def back(self):
        """Post/redirect/get, to the tab the button was on (the Referer: same-origin only).
        serve strips its /langrepack prefix from our path, so the browser path is fixed."""
        tab = tab_in(self.headers.get("Referer") or "")
        self.send_response(303)
        self.send_header("Location", "/langrepack" + ("" if tab == "working" else f"?tab={tab}"))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):  # unix socket: no client address; journald adds the time
        sys.stderr.write((fmt % args) + "\n")


def flash(ok, text):
    with LOCK:
        FLASH.append((ok, text))


def run(argv):
    try:
        r = subprocess.run([CLI] + argv, capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "timed out"


def attempt(p):
    """Run p's remaining CLI calls in order (a season: one per episode); stop at the first failure."""
    rc, out = 0, ""
    while p["cmds"]:
        rc, out = run(p["cmds"][0])
        if rc:
            break
        p["cmds"].pop(0)
        p["done"] += 1
    return rc, out


def progress(p):
    total = p["done"] + len(p["cmds"])
    return f"{p['name']}: " + (f"{p['done']} of {total} episodes done; " if p["group"] and p["done"] else "")


def outcome(p, rc, out):
    """(ok, message) for an action that ended (rc 75 here: it stayed busy until the retries ran out)."""
    total = p["done"] + len(p["cmds"])
    did = DONE.get(p["a"][1:] if p["group"] else p["a"], p["a"] + " done")
    if rc == 0:
        return True, f"{p['name']}: " + (f"{total} episodes {did}" if p["group"] else did)
    if rc == 75:
        return False, (f"{progress(p)}{p['a']} gave up: the queue stayed busy for {p['tries'] * RETRY / 60:.0f} min."
                       " Nothing more was changed: press again.")
    return False, f"{progress(p)}{p['a']} failed" + (f"\n{out[-600:]}" if out else "")


def retry_loop():
    """Retries the queued actions every RETRY s; an action ends at success, another error, or after TRIES tries."""
    while True:
        time.sleep(RETRY)
        with LOCK:
            todo = list(PENDING.items())
        for jid, p in todo:
            p["tries"] += 1
            rc, out = attempt(p)
            if rc == 75 and p["tries"] < TRIES:
                continue
            with LOCK:
                PENDING.pop(jid, None)
            audit(p["a"], jid, f"retried {p['tries']}x rc={rc}")
            flash(*outcome(p, rc, out))


TRIES = 40  # x RETRY (30 s) = 20 min
GROUP = ("sexempt", "rexempt", "sunexempt", "runexempt")  # season/series buttons: one CLI call per episode
DONE = {  # what a button did, for the message after it
    "next": "now first in the queue",
    "up": "moved up one place in the queue",
    "down": "moved down one place in the queue",
    "snext": "season now first in the queue",
    "sup": "season moved up one place in the queue",
    "sdown": "season moved down one place in the queue",
    "nudge": "the stuck download gets restarted at the next timer run (within 15 min)",
    "exempt": "put on the exceptions list",
    "unexempt": "taken off the exceptions list",
    "pick": "dub chosen: it merges at the next timer run in the window (09:00-20:00)",
    "samples": "dub clips requested: a link to listen appears on the card after the next timer run (within 15 min)",
    "answer": "answer sent; it reaches the agent's tab in a few seconds",
    "investigate": ("investigation requested. An agent starts within a minute in a tab of Herdr's 'investigations'"
                    " space; this card then shows 'investigating · tN'. It may ask you a question here."),
}


def tab_in(url):
    """?tab=... of a request path or URL, if it is one of TABS; else the first tab."""
    t = parse_qs(urlsplit(url).query).get("tab", [""])[0]
    return t if t in dict(TABS) else TABS[0][0]


def audit(action, jid, result):
    """One journal line per action. The identity is always the node owner (else 403), so it is not logged."""
    sys.stderr.write(f"audit action={action!r} id={jid!r} {result}\n")
    sys.stderr.flush()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if os.path.exists(SOCKET):
        os.remove(SOCKET)
    old = os.umask(0o177)  # socket 0600: only this user and root (tailscaled) can connect
    srv = Server(SOCKET, Handler)
    os.umask(old)
    print(f"langrepack-web on {SOCKET}", file=sys.stderr)
    threading.Thread(target=retry_loop, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
