"""langrepack: add audio tracks from a donor release to a base release, in sync.

Slice 1 (sync proof): `probe FILE` and `merge BASE DONOR --out DIR`.
Slice 4a: `enqueue FILE`, `status`, `step` (job files; donor search, add, audio-only fetch).
Slice 3: `search TITLE [--alt T] [--year Y]` ranks baravik/RuTracker candidates (handles, no URLs).
Design: ~/migration/docs/lang-repack-design.md, section 3.1.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback

import numpy as np

FFMPEG = os.environ.get("LANGREPACK_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("LANGREPACK_FFPROBE", "ffprobe")
MKVMERGE = os.environ.get("LANGREPACK_MKVMERGE", "mkvmerge")

SR = 8000          # analysis sample rate
HOP = 80           # envelope hop: 100 Hz
SEARCH = 90.0      # +/- lag search, seconds
TOL = 0.040        # inlier tolerance around the fit, seconds
PSR_MIN = 8.0      # min peak-to-sidelobe ratio for a window to count
GOOD_SHARE = 0.75  # share of good windows needed for a constant/ratio verdict
MAX_DRIFT = 0.015  # max offset change over the whole film (s) for a straight mux; more gets a tempo fix
PAL = 25025 / 24000  # donor (25 fps) slowed back to film speed: times stretch by this
OK = ("constant", "pal", "drift-corrected")  # verdicts that get muxed


LOG_DIR = os.environ.get("LANGREPACK_LOG_DIR", "/srv/media/Transmission/repack/logs")
_log = None  # the current job's job.log, opened by start_job


def log(msg):
    if _log:
        _log.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        _log.flush()


def start_job(base):
    """One folder per merge run: job.log (timeline) + report.json (all measurements, verdict)."""
    global _log
    stem = re.sub(r"[^\w.-]+", "_", os.path.splitext(os.path.basename(base))[0])[:80]
    d = os.path.join(LOG_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{stem}")
    os.makedirs(d, exist_ok=True)
    _log = open(os.path.join(d, "job.log"), "a", encoding="utf-8")
    log(f"langrepack {os.path.realpath(sys.argv[0])}")
    log(f"argv {json.dumps(sys.argv[1:], ensure_ascii=False)}")
    return d


def run(cmd, logged=False):
    """Run a tool; `logged` steps (probe, mux) go to the job log. Any failure logs the tool's stderr tail."""
    if logged:
        log("run " + " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode:
        log(f"FAILED exit {p.returncode}: {' '.join(cmd)}\n{p.stderr.decode(errors='replace')[-2000:]}")
        raise subprocess.CalledProcessError(p.returncode, cmd, p.stdout, p.stderr)
    return p.stdout


def probe(path):
    out = run([FFPROBE, "-v", "error", "-show_entries",
               "format=duration:stream=index,codec_type,codec_name,channels,sample_rate,"
               "avg_frame_rate,width,height,start_time:stream_tags=language,title:stream_disposition=default",
               "-of", "json", path], logged=True)
    j = json.loads(out)
    streams = []
    for s in j["streams"]:
        if s["codec_type"] not in ("video", "audio"):
            continue
        if s["codec_type"] == "video" and s.get("avg_frame_rate") in (None, "0/0"):
            continue  # cover art
        streams.append({
            "index": s["index"], "type": s["codec_type"], "codec": s["codec_name"],
            "channels": s.get("channels"), "sample_rate": int(s.get("sample_rate", 0)) or None,
            "fps": s.get("avg_frame_rate"), "size": f'{s.get("width")}x{s.get("height")}' if s.get("width") else None,
            "language": s.get("tags", {}).get("language"), "title": s.get("tags", {}).get("title"),
            "default": bool(s.get("disposition", {}).get("default")),
        })
    return {"path": path, "duration": float(j["format"]["duration"]), "streams": streams}


def audio(p):
    return [s for s in p["streams"] if s["type"] == "audio"]


def speed_filter(stretch, sr):
    """ffmpeg filter that makes audio last `stretch` times longer. PAL (~4%): asetrate, which also
    restores the pitch. Small drift (Howl's RU dubs: 30 ppm): atempo, since asetrate's integer rate
    can't express it (48000/1.00003 rounds to a 10 ppm error)."""
    if abs(stretch - 1) > 0.01:
        return f"aresample={sr},asetrate={round(sr / stretch)},aresample={sr}"
    return f"atempo={1 / stretch:.9f}"


def extract(path, aidx, start, dur, stretch=1.0, pad=False):
    """Mono 8 kHz float32 of audio stream #aidx (audio-relative), full downmix.
    stretch > 1 slows the audio so its timeline matches the base; start/dur are in the
    stretched timeline. pad=True fills a container start delay with silence (verify step)."""
    filters = []
    if pad:
        filters.append("aresample=async=1:first_pts=0")
    if stretch != 1.0:
        filters.append(speed_filter(stretch, 48000))
    # Full downmix (-ac 1), centre included: two dubs are lip-synced to the same picture, so their
    # speech onsets line up too. Puss in Boots BE vs RU: 11/11 windows right with the centre, 4/11 without.
    filters.append(f"aresample={SR}")
    # Input seek (fast, and it honours a track's container delay); pad then fills any gap before the
    # track's first sample, so a delay that covers the window start is measured, not dropped.
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-ss", f"{max(0.0, start) / stretch:.3f}", "-i", path,
           "-t", f"{dur / stretch:.3f}", "-map", f"0:a:{aidx}", "-af", ",".join(filters), "-ac", "1", "-f", "f32le", "-"]
    x = np.frombuffer(run(cmd), dtype=np.float32)
    if start < 0:  # window starts before the file: pad the front
        x = np.concatenate([np.zeros(int(-start * SR), np.float32), x])
    return x


def envelope(x, hop=HOP):
    """Positive spectral-flux-like onset envelope (100 Hz by default): robust to different mixes and levels."""
    x = x[: len(x) // hop * hop]
    x = x - np.convolve(x, np.ones(8) / 8, mode="same")  # crude high-pass
    e = np.abs(x).reshape(-1, hop).mean(axis=1)
    return np.maximum(np.diff(np.log1p(e * 100), prepend=0), 0)


def xcorr(win, seg):
    """Normalised cross-correlation of win against every position in seg; returns (best_pos, peak, psr)."""
    L = len(win)
    if len(seg) <= L or win.std() == 0:
        return None
    w = (win - win.mean()) / win.std()
    n = len(seg) + L
    c = np.fft.irfft(np.fft.rfft(seg, n) * np.conj(np.fft.rfft(w, n)), n)[: len(seg) - L + 1]
    cs = np.cumsum(np.concatenate([[0], seg]))
    cs2 = np.cumsum(np.concatenate([[0], seg ** 2]))
    mu = (cs[L:] - cs[:-L]) / L
    sd = np.sqrt(np.maximum((cs2[L:] - cs2[:-L]) / L - mu ** 2, 1e-12))
    c = c / (sd * L)
    k = int(np.argmax(c))
    side = np.concatenate([c[: max(0, k - 50)], c[k + 51:]])  # exclude +/-0.5 s around the peak
    psr = (c[k] - side.mean()) / (side.std() + 1e-9) if len(side) > 10 else 0.0
    return k, float(c[k]), float(psr)


def windows(duration, win):
    n = int(min(12, max(4, duration / 480)))
    span = duration - win - 60
    return [30 + span * (i + 0.5) / n for i in range(n)]


def measure(base, bidx, donor, didx, duration, stretch, win, guess=0.0, search=SEARCH):
    """Offsets base_time - donor_time (donor in the stretched timeline) at spread-out windows."""
    res = []
    for t in windows(duration, win):
        eb = envelope(extract(base, bidx, t, win))
        lo = t - guess - search
        ed = envelope(extract(donor, didx, lo, win + 2 * search, stretch))
        r = xcorr(eb, ed)
        if r is None:
            res.append({"t": round(t, 1), "good": False})
            continue
        k, peak, psr = r
        off = t - (lo + k * HOP / SR)
        res.append({"t": round(t, 1), "offset": off, "peak": round(peak, 2), "psr": round(psr, 1), "good": psr >= PSR_MIN})
    return res


FINE_HOP, SPAN = 8, 0.15  # 1 ms envelope, +/-150 ms around the coarse offset


def refine(base, bidx, donor, didx, t, coarse, stretch, pad=False):
    """1 ms offset near the coarse one, on 1 kHz onset envelopes of a 30 s window. Unlike raw waveforms
    this works across different mixes (Howl's EN vs RU dub: waveform corr 0.02, no usable peak)."""
    ea = envelope(extract(base, bidx, t, 30, pad=pad), FINE_HOP)
    eb = envelope(extract(donor, didx, t - coarse - SPAN, 30 + 2 * SPAN, stretch, pad=pad), FINE_HOP)
    r = xcorr(ea, eb)
    if r is None:
        return coarse, 0.0
    return t - (t - coarse - SPAN + r[0] * FINE_HOP / SR), r[1]


def fit(res):
    """RANSAC-style line fit offset = a + b*t. Candidate lines come from strong windows (PSR >= PSR_MIN);
    inliers are then all windows whose peak lies within TOL of the line: a wrong peak landing there by
    chance in a +/-90 s search is a ~0.04% event, so weak-but-agreeing windows count. Returns (a, b, inliers)."""
    good = [r for r in res if r["good"]]
    have = [r for r in res if "offset" in r]
    if len(good) < 2:
        return None
    best = None
    for i in range(len(good)):
        for j in range(i, len(good)):
            ti, tj = good[i]["t"], good[j]["t"]
            b = 0.0 if i == j else (good[j]["offset"] - good[i]["offset"]) / (tj - ti)
            a = good[i]["offset"] - b * ti
            inl = [r for r in have if abs(r["offset"] - (a + b * r["t"])) <= TOL]
            if best is None or len(inl) > len(best[2]):
                best = (a, b, inl)
    inl = best[2]
    t = np.array([r["t"] for r in inl])
    o = np.array([r["offset"] for r in inl])
    if len(inl) >= 2 and np.ptp(t) > 0:
        b, a = np.polyfit(t, o, 1)
    else:
        a, b = float(o.mean()), 0.0
    return float(a), float(b), inl


def pick_ref(bp, dp, base_ref, donor_ref):
    """Reference pair, best first: eng/eng (same mix), then base first track vs donor rus/first."""
    ba, da = audio(bp), audio(dp)
    if base_ref is not None and donor_ref is not None:
        return base_ref, donor_ref, "given"
    be = [i for i, s in enumerate(ba) if s["language"] == "eng"]
    de = [i for i, s in enumerate(da) if s["language"] == "eng"]
    if be and de and base_ref is None and donor_ref is None:
        return be[0], de[0], "eng/eng"
    dr = [i for i, s in enumerate(da) if s["language"] == "rus"]
    return (base_ref if base_ref is not None else 0), (donor_ref if donor_ref is not None else (dr[0] if dr else 0)), "base/donor-rus"


def decide(bp, dp, bref, dref, win):
    """Speed check, then offset/slope; returns a verdict dict."""
    ratio = dp["duration"] / bp["duration"]
    if abs(ratio - 1) <= 0.005:
        speeds = [1.0]
    elif abs(ratio - 1 / PAL) <= 0.01:
        speeds = [PAL]          # donor is PAL: slow it down
    elif abs(ratio - PAL) <= 0.01:
        speeds = [1 / PAL]      # base is PAL: speed the donor up
    else:
        speeds = [1.0, PAL, 1 / PAL]  # runtimes say nothing; let the correlation tell (or fail)
    tried = []

    log(f"speed: duration ratio donor/base {ratio:.5f} -> stretch candidates {[round(s, 6) for s in speeds]}")

    def attempt(st):
        res = measure(bp["path"], bref, dp["path"], dref, bp["duration"], st, win)
        f = fit(res)
        tried.append({"stretch": st, "windows": res, "fit": f, "share": sum(r["good"] for r in res) / len(res)})
        fs = f"fit offset {f[0]:+.3f}s slope {f[1]:.2e} inliers {len(f[2])}/{len(res)}" if f else "no fit"
        ws = " ".join(f"{r['t']:.0f}:{r.get('offset', float('nan')):+.2f}/{r.get('psr', 0)}" for r in res)
        log(f"measure stretch={st:.7f}: strong {sum(r['good'] for r in res)}/{len(res)}, {fs} | {ws}")
        return tried[-1]

    for st in speeds:
        t = attempt(st)
        if t["fit"] and len(t["fit"][2]) / len(t["windows"]) >= GOOD_SHARE:
            break
    best = max(tried, key=lambda x: len(x["fit"][2]) if x["fit"] else 0)
    # Drift: the offset grows by b per second, so the donor plays (1+b) too fast. One or two correction
    # rounds (stretch the donor by 1+b, re-measure); dub-vs-dub windows that missed the drifting line
    # usually land on the straightened one.
    for _ in range(2):
        if not best["fit"] or abs(best["fit"][1]) * bp["duration"] <= MAX_DRIFT or abs(best["fit"][1]) > 0.002:
            break
        t = attempt(best["stretch"] * (1 + best["fit"][1]))
        if t["fit"] and len(t["fit"][2]) >= len(best["fit"][2]):
            best = t
    v = {"duration_ratio": round(ratio, 5), "stretch": best["stretch"], "windows": best["windows"],
         "good_share": round(best["share"], 2)}
    if not best["fit"]:
        v["verdict"] = "needs-review: too few good windows"
        return v
    a, b, inl = best["fit"]
    v.update(offset=a, slope=b, inliers=len(inl))
    if len(inl) / len(best["windows"]) < GOOD_SHARE:
        good = [r for r in best["windows"] if r["good"]]
        outl = [r for r in good if r not in inl]
        v["verdict"] = ("needs-review: different cut (offset clusters)" if len(outl) >= 2
                        else "needs-review: too few windows agree")
        return v
    if abs(b) * bp["duration"] > MAX_DRIFT:
        v["verdict"] = f"needs-review: drift {b * bp['duration'] * 1000:.0f} ms over the film after correction"
        return v
    # 1 ms refine at every agreeing window; the median is the offset, the spread says how sure it is
    fine = [refine(bp["path"], bref, dp["path"], dref, r["t"], a + b * r["t"], best["stretch"]) for r in inl]
    v["fine"] = [{"t": r["t"], "offset": round(o, 4), "corr": round(c, 2)} for r, (o, c) in zip(inl, fine)]
    offs = np.array([o for o, _ in fine])
    v["offset"] = float(np.median(offs))
    v["fine_spread_ms"] = round(float(np.median(np.abs(offs - v["offset"]))) * 1000, 1)  # MAD
    # tight: windows agree within a frame-ish; loose: a human may need the player's audio offset (Howl's ОРТ: 23 ms, "slight delay")
    v["sync_quality"] = "tight" if v["fine_spread_ms"] <= 5 else "loose"
    st = best["stretch"]
    v["verdict"] = "constant" if st == 1.0 else ("pal" if abs(st - 1) > 0.01 else "drift-corrected")
    return v


def mux(bp, dp, dtracks, dlangs, offset, stretch, out, tmp):
    """mkvmerge: base video + all base audio, then donor tracks delayed by offset (re-encoded if stretched)."""
    donor_path, donor_ids = dp["path"], [audio(dp)[i]["index"] for i in dtracks]
    if stretch != 1.0:
        donor_path = os.path.join(tmp, "donor-audio.mka")
        cmd = [FFMPEG, "-v", "error", "-nostdin", "-y", "-i", dp["path"]]
        for i in dtracks:
            cmd += ["-map", f"0:a:{i}"]
        for k, i in enumerate(dtracks):
            sr = audio(dp)[i]["sample_rate"] or 48000
            cmd += [f"-filter:a:{k}", speed_filter(stretch, sr), f"-c:a:{k}", "ac3", f"-b:a:{k}", "640k"]
        run(cmd + [donor_path], logged=True)
        donor_ids = list(range(len(dtracks)))
    ms = int(round(offset * 1000))
    cmd = [MKVMERGE, "-q", "-o", out]
    first = True
    for s in audio(bp):
        cmd += ["--default-track-flag", f'{s["index"]}:{"yes" if first else "no"}']
        first = False
    cmd += [bp["path"], "-D", "-S", "-B", "-M", "--no-chapters", "-a", ",".join(map(str, donor_ids))]
    for tid, lang in zip(donor_ids, dlangs):
        cmd += ["--sync", f"{tid}:{ms}", "--default-track-flag", f"{tid}:no"]
        if lang:
            cmd += ["--language", f"{tid}:{lang}"]
    cmd.append(donor_path)
    run(cmd, logged=True)
    os.chmod(out, 0o664)


def verify(out, bref, nbase, dref_out, duration):
    """Re-probe the output, start delays honoured: residual offset base-ref vs donor-ref per window."""
    res = []
    for t in windows(duration, 30):
        o, c = refine(out, bref, out, nbase + dref_out, t, 0.0, 1.0, pad=True)
        res.append({"t": round(t, 1), "residual": round(o, 4), "corr": round(c, 2)})
    return res


def cmd_probe(a):
    print(json.dumps(probe(a.file), ensure_ascii=False, indent=2))


def cmd_merge(a):
    job = start_job(a.base)
    report = {"job": job, "base": a.base, "donor": a.donor, "dry_run": a.dry_run, "started": time.strftime("%FT%T%z")}
    t0 = time.time()
    try:
        rc = merge(a, report)
    except Exception as e:
        log("CRASH\n" + traceback.format_exc())
        report["error"] = f"{type(e).__name__}: {e}"
        rc = 5
    report["seconds"] = round(time.time() - t0)
    report["exit"] = rc
    with open(os.path.join(job, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    log(f"done exit {rc} in {report['seconds']}s: {report.get('verdict', report.get('error'))}")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return rc


def merge(a, report):
    bp, dp = probe(a.base), probe(a.donor)
    report["probe"] = {"base": bp, "donor": dp}
    for name, p in (("base", bp), ("donor", dp)):
        log(f"{name}: {p['duration']:.1f}s, audio " + ", ".join(
            f"{i}:{s['codec']}/{s['channels']}ch/{s['language']}" for i, s in enumerate(audio(p))))
    bref, dref, how = pick_ref(bp, dp, a.base_ref, a.donor_ref)
    report["ref"] = {"base": bref, "donor": dref, "pair": how}
    log(f"reference pair: base audio {bref} vs donor audio {dref} ({how})")
    v = decide(bp, dp, bref, dref, a.window)
    report.update(v)
    detail = (f", offset {v['offset']:+.4f}s, stretch {v['stretch']:.7f}, spread {v.get('fine_spread_ms')} ms, "
              f"{v.get('sync_quality')}") if "offset" in v else ""
    log(f"verdict {v['verdict']}{detail}")
    if v["verdict"] not in OK or a.dry_run:
        return 0 if v["verdict"] in OK else 3
    dtracks = [int(x) for x in a.donor_tracks.split(",")] if a.donor_tracks else list(range(len(audio(dp))))
    dlangs = a.donor_langs.split(",") if a.donor_langs else [audio(dp)[i]["language"] for i in dtracks]
    os.makedirs(a.out, exist_ok=True)
    out = os.path.join(a.out, a.name or os.path.splitext(os.path.basename(a.base))[0] + ".langrepack.mkv")
    nbase = len(audio(bp))
    if dref not in dtracks:
        dtracks.append(dref)  # the verify needs it; dropped again below would complicate, so keep it
        dlangs.append(audio(dp)[dref]["language"])
    offset = v["offset"]
    with tempfile.TemporaryDirectory(dir=a.out) as tmp:
        for attempt in (1, 2):
            mux(bp, dp, dtracks, dlangs, offset, v["stretch"], out, tmp)
            chk = verify(out, bref, nbase, dtracks.index(dref), bp["duration"])
            # a peak at the edge of the +/-SPAN search means no match in that window
            good = [r["residual"] for r in chk if abs(r["residual"]) < SPAN - 0.01]
            resid = float(np.median(good)) if good else None
            mad = float(np.median(np.abs(np.array(good) - resid))) if good else None
            report[f"verify_{attempt}"] = {"sync_ms": int(round(offset * 1000)), "windows": chk,
                                           "residual_ms": None if resid is None else round(resid * 1000, 1),
                                           "spread_ms": None if mad is None else round(mad * 1000, 1)}
            log(f"verify {attempt} (sync {int(round(offset * 1000))} ms): residual "
                f"{report[f'verify_{attempt}']['residual_ms']} ms, spread {report[f'verify_{attempt}']['spread_ms']} ms, "
                f"{len(good)}/{len(chk)} windows matched")
            # a constant container shift (e.g. AAC priming) shows as one residual everywhere: fix once
            if resid is not None and abs(resid) > 0.003 and attempt == 1:
                offset += resid
                continue
            break
    report["output"] = out
    report["sync_ms"] = int(round(offset * 1000))
    report["verified"] = (len(good) >= len(chk) / 2 and abs(resid) <= 0.005 and mad <= 0.020)
    log(f"output {out} ({os.path.getsize(out)} bytes), verified {report['verified']}")
    return 0 if report["verified"] else 4


# --- search (slice 3): ranked base (baravik) and donor (RuTracker) candidates via arr-tools/Prowlarr.
# arr-tools returns handles, never download URLs (they carry apikey=), so nothing secret is printed.
ARR_TOOLS = os.environ.get("LANGREPACK_ARR_TOOLS", "arr-tools")
INDEXERS = {"base": "baravik", "donor": "rutracker.org"}
JUNK_CAT = re.compile(r"^(PC|Console|Audio/MP3|Books|XXX)")
JUNK_TITLE = re.compile(r"\bOST\b|\bMP3\b|саундтрек", re.I)
CUT = re.compile(r"урезанн|режиссёрск|режиссерск|extended|director'?s cut|расширенн", re.I)
DUB = re.compile(r"\bdub\b|дубляж|дублированн", re.I)
MVO = re.compile(r"\b[MD]VO\b|многоголос|двухголос", re.I)
AVO = re.compile(r"\b(AVO|VO)\b|одноголос|авторск", re.I)
EXT = re.compile(r"RUS\(ext\)|\b(AC3|MKA)\b.*\b(NTSC|PAL)\b|звуков(ая|ые) дорожк", re.I)


def arr(op, *args, timeout=150):
    try:
        p = subprocess.run([ARR_TOOLS, op, *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    try:
        r = json.loads(p.stdout)
    except ValueError:
        return None, f"exit {p.returncode}, no JSON"
    return (r["result"], None) if r.get("ok") else (None, str(r.get("error"))[:200])


def score(kind, r, year):
    """Higher is better; None drops the result. Returns (score, flags)."""
    t, cats = r["title"], [c for c in r.get("categories") or [] if c]
    if any(JUNK_CAT.match(c) for c in cats) or JUNK_TITLE.search(t):
        return None, []
    years = [int(y) for y in re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", t)]
    if year and years and all(abs(y - year) > 1 for y in years):
        return None, []
    s, flags = min(r.get("seeders") or 0, 50) / 5, []
    if not r.get("seeders"):
        s -= 50
        flags.append("dead")
    if year and not years:
        flags.append("year?")
    if CUT.search(t):
        s -= 40
        flags.append("cut")
    if kind == "base":
        # every baravik release is a Belarusian rip; the title doesn't always say so
        s += 10 if "2160p" in t else 5 if "1080p" in t else 0
        return s, flags
    if DUB.search(t):
        s += 30
        flags.append("dub")
    elif MVO.search(t):
        s += 5  # a named MVO/DVO is known not to be the dub; unnamed packs often hold one
        flags.append("mvo")
    elif AVO.search(t):
        s -= 10
        flags.append("avo")
    if EXT.search(t) or any(c.startswith("Audio") for c in cats):
        s += 20
        flags.append("ext-audio")
    if "DTS" in t and not re.search(r"AC3|AAC", t):
        s -= 5
        flags.append("dts")
    if re.search(r"\bENG\b|\beng\b", t):
        s += 5
        flags.append("eng")
    return s, flags


def cmd_search(a):
    titles = [a.title] + (a.alt or [])
    kinds = ["base", "donor"] if a.kind == "both" else [a.kind]
    seen, out, errors = set(), [], []
    for kind in kinds:
        for t in titles:
            q = f"{t} {a.year}" if a.year and kind == "donor" else t
            res, err = arr("prowlarr.search", "--query", q, "--indexer", INDEXERS[kind])
            if err:
                errors.append({"kind": kind, "query": q, "error": err})
                continue
            for r in res:
                key = (kind, r["title"], r.get("size"))
                if key in seen:
                    continue
                seen.add(key)
                s, flags = score(kind, r, a.year)
                if s is None:
                    continue
                out.append({"kind": kind, "score": round(s, 1), "flags": flags, "handle": r["handle"],
                            "seeders": r.get("seeders"), "size_gb": round((r.get("size") or 0) / 1e9, 1),
                            "title": r["title"]})
    out.sort(key=lambda c: (c["kind"], -c["score"]))
    if a.json:
        print(json.dumps({"candidates": out, "errors": errors}, ensure_ascii=False, indent=2))
    else:
        shown = {}
        for c in out:
            shown[c["kind"]] = shown.get(c["kind"], 0) + 1
            if shown[c["kind"]] <= a.top:
                print(f"{c['kind']:5} {c['score']:6.1f} {c['seeders'] or 0:4}s {c['size_gb']:6.1f}G "
                      f"{','.join(c['flags']):24} {c['handle']}  {c['title'][:160]}")
        for e in errors:
            print(f"search failed: {e['kind']} {e['query']!r}: {e['error']}", file=sys.stderr)
    return 0 if out else 1


# --- queue (slice 4a): one JSON job file per library file; `step` advances jobs that need no CPU.
# States (design section 5): need_rus -> donor_download -> ready; review when no donor works.
JOBS = os.environ.get("LANGREPACK_JOBS", "/srv/media/Transmission/repack/jobs")
MAX_IN_FLIGHT = 3          # donors downloading at once
NO_META_DAYS = 1           # no file list after this: try the next donor
STALL_DAYS = 7             # wanted files not complete after this: try the next donor
AUDIO_EXT = (".mka", ".ac3", ".eac3", ".dts", ".aac", ".flac", ".m4a", ".mp3", ".wav", ".opus")


def job_path(jid):
    return os.path.join(JOBS, jid + ".json")


def save(j, state=None, note=""):
    if state:
        j["state"] = state
    j["updated"] = int(time.time())
    j.setdefault("history", []).append({"t": j["updated"], "state": j["state"], "note": note})
    os.makedirs(JOBS, exist_ok=True)
    tmp = job_path(j["id"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(j, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o664)
    os.replace(tmp, job_path(j["id"]))


def load_jobs(ids=None):
    if not os.path.isdir(JOBS):
        return []
    names = sorted(n[:-5] for n in os.listdir(JOBS) if n.endswith(".json"))
    out = []
    for n in names:
        if not ids or n in ids:
            with open(job_path(n), encoding="utf-8") as f:
                out.append(json.load(f))
    return out


def guess_title(path):
    """'Puss In Boots (2011)/x.mkv' or 'Title.2004.BDRip...mkv' -> (title, year)."""
    for name in (os.path.basename(os.path.dirname(path)), os.path.splitext(os.path.basename(path))[0]):
        m = re.match(r"^(.+?)[ .(\[]+((?:19|20)\d\d)\b", name)
        if m:
            return m.group(1).replace(".", " ").strip(), int(m.group(2))
    return None, None


def classify(p):
    langs = {s["language"] for s in audio(p)}
    if "bel" in langs:
        return "retag" if "rus" in langs else "need_rus"
    return "rus_only" if "rus" in langs else "confirm_lang"


def cmd_enqueue(a):
    path = os.path.realpath(a.file)
    title, year = guess_title(path)
    title, year = a.title or title, a.year or year
    if not title:
        print("no title in the folder or file name: pass --title and --year", file=sys.stderr)
        return 2
    jid = re.sub(r"[^\w.-]+", "_", os.path.splitext(os.path.basename(path))[0])[:100]
    if os.path.exists(job_path(jid)):
        print(f"job exists: {jid}", file=sys.stderr)
        return 2
    p = probe(path)
    j = {"id": jid, "path": path, "title": title, "alt": a.alt or [], "year": year, "created": int(time.time()),
         "audio": [s["language"] for s in audio(p)], "tried": [], "donor": None}
    save(j, classify(p), "enqueued")
    print(f"{jid}: {j['state']} (audio {','.join(j['audio'])}; {title} {year})")
    return 0


def cmd_status(a):
    jobs = load_jobs()
    if a.json:
        print(json.dumps(jobs, ensure_ascii=False, indent=2))
        return 0
    for j in jobs:
        d = j.get("donor") or {}
        extra = f" torrent {d.get('torrent')} {d.get('progress', '')}" if d else ""
        print(f"{j['state']:15} {j['id'][:60]:60}{extra}  {j['history'][-1]['note'][:80]}")
    return 0


def pick_files(files):
    """Audio files only when the donor has external audio (dub ones if named), else the biggest video file."""
    aud = [f for f in files if f["name"].lower().endswith(AUDIO_EXT)]
    aud = [f for f in aud if not re.search(r"\b(UA|UKR)\b|укр", f["name"], re.I)] or aud
    if aud:
        dub = [f for f in aud if re.search(r"dub|дубл|\beng", f["name"], re.I)]
        return dub or aud
    return [max(files, key=lambda f: f["length"])]


def next_donor(j):
    """need_rus: search, take the best untried candidate, add it at a trickle."""
    res, errs = [], []
    for t in [j["title"]] + j["alt"]:
        r, err = arr("prowlarr.search", "--query", f"{t} {j['year'] or ''}".strip(), "--indexer", INDEXERS["donor"])
        if err:
            errs.append(err)
            continue
        for c in r:
            s, flags = score("donor", c, j["year"])
            if s is not None and "dead" not in flags and "cut" not in flags and c["title"] not in j["tried"]:
                res.append((s, flags, c))
    if not res:
        if errs:
            return save(j, None, f"search failed, retry next step: {errs[0]}")
        return save(j, "review", f"no donor left (tried {len(j['tried'])})")
    s, flags, c = max(res, key=lambda x: x[0])
    added, err = arr("transmission.add", "--release", c["handle"])
    if err:
        return save(j, None, f"add failed, retry next step: {err}")
    j["tried"].append(c["title"])
    j["donor"] = {"title": c["title"], "score": round(s, 1), "flags": flags, "torrent": added["id"],
                  "added": int(time.time()), "selected": None}
    log(f"{j['id']}: donor {added['id']} {c['title']}")
    save(j, "donor_download", f"added torrent {added['id']} ({','.join(flags)})")


def drop_donor(j, why):
    _, err = arr("transmission.remove", "--id", str(j["donor"]["torrent"]))
    save(j, "need_rus", f"{why}; removed torrent {j['donor']['torrent']}" + (f" (remove failed: {err})" if err else ""))


def check_download(j):
    d, tid = j["donor"], str(j["donor"]["torrent"])
    age = (time.time() - d["added"]) / 86400
    if d["selected"] is None:
        r, err = arr("transmission.files", "--id", tid)
        if err:
            return save(j, None, f"files failed: {err}")
        files = r.get("files") or []
        if not files:
            return drop_donor(j, "no metadata") if age > NO_META_DAYS else None
        want = pick_files(files)
        idx = {f["index"] for f in want}
        rest = [f["index"] for f in files if f["index"] not in idx]
        args = ["--wanted", ",".join(map(str, sorted(idx)))] + (["--unwanted", ",".join(map(str, rest))] if rest else [])
        for op, extra in (("transmission.select", args), ("transmission.unlimit", [])):
            _, err = arr(op, "--id", tid, *extra)
            if err:
                return save(j, None, f"{op} failed: {err}")
        d["selected"] = [f["name"] for f in want]
        d["downloadDir"] = r.get("downloadDir")
        return save(j, None, f"selected {len(want)} of {len(files)} files, {sum(f['length'] for f in want) / 1e9:.1f} GB")
    r, err = arr("transmission.list")
    t = next((x for x in r or [] if x["id"] == d["torrent"]), None)
    if t is None:
        return save(j, "need_rus", f"torrent {tid} gone" if not err else f"list failed: {err}")
    d["progress"] = f"{100 - 100 * t['leftUntilDone'] / max(t['sizeWhenDone'], 1):.0f}%"
    if t["leftUntilDone"] == 0:
        d["files"] = [os.path.join(d["downloadDir"], n) for n in d["selected"]]
        return save(j, "ready", f"donor complete: {len(d['files'])} files")
    if age > STALL_DAYS:
        return drop_donor(j, f"stalled at {d['progress']} after {STALL_DAYS} days")
    save(j, None, f"downloading {d['progress']}")


def cmd_step(a):
    jobs = load_jobs(a.ids)
    for j in jobs:
        if j["state"] == "donor_download":
            check_download(j)
    for j in jobs:
        if j["state"] == "need_rus" and sum(x["state"] == "donor_download" for x in load_jobs()) < MAX_IN_FLIGHT:
            next_donor(j)
    return cmd_status(a)


def main():
    ap = argparse.ArgumentParser(prog="langrepack")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe", help="streams, languages, durations")
    p.add_argument("file")
    p.set_defaults(fn=cmd_probe)
    m = sub.add_parser("merge", help="add donor audio to base, in sync")
    m.add_argument("base")
    m.add_argument("donor")
    m.add_argument("--out", required=True, help="output dir (keep it outside Media/)")
    m.add_argument("--name", help="output file name")
    m.add_argument("--base-ref", type=int, help="base audio track (audio-relative) for sync")
    m.add_argument("--donor-ref", type=int, help="donor audio track (audio-relative) for sync")
    m.add_argument("--donor-tracks", help="donor audio tracks to add, audio-relative, e.g. 0,1 (default all)")
    m.add_argument("--donor-langs", help="languages for those tracks, e.g. rus,eng")
    m.add_argument("--window", type=float, default=60, help="probe window seconds (60 films, 30 episodes)")
    m.add_argument("--dry-run", action="store_true", help="measure only, no mux")
    m.set_defaults(fn=cmd_merge)
    s = sub.add_parser("search", help="ranked baravik base / RuTracker donor candidates (a human picks)")
    s.add_argument("title", help="original or English title")
    s.add_argument("--alt", action="append", help="another title to search, e.g. the Russian or Belarusian one (repeatable)")
    s.add_argument("--year", type=int, help="release year; results whose title years are all off by more than 1 are dropped")
    s.add_argument("--kind", choices=["base", "donor", "both"], default="both")
    s.add_argument("--top", type=int, default=10, help="rows per kind (text output)")
    s.add_argument("--json", action="store_true", help="all candidates and search errors as JSON")
    s.set_defaults(fn=cmd_search)
    e = sub.add_parser("enqueue", help="probe a library file and create its job")
    e.add_argument("file")
    e.add_argument("--title", help="search title (default: from the folder or file name)")
    e.add_argument("--alt", action="append", help="another search title, e.g. Russian (repeatable)")
    e.add_argument("--year", type=int)
    e.set_defaults(fn=cmd_enqueue)
    st = sub.add_parser("status", help="list jobs")
    st.add_argument("--json", action="store_true")
    st.set_defaults(fn=cmd_status)
    sp = sub.add_parser("step", help="advance jobs that need no CPU: pick and fetch donors (audio files only)")
    sp.add_argument("ids", nargs="*", help="job ids (default: all)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_step)
    a = ap.parse_args()
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
