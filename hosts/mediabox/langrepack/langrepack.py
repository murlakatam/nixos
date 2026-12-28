"""langrepack: add audio tracks from a donor release to a base release, in sync.

Slice 1 (sync proof): `probe FILE` and `merge BASE DONOR --out DIR`.
Slice 4a: `enqueue FILE`, `status`, `step` (job files; donor search, add, audio-only fetch).
Slice 4b: `work` (merge/retag, track order bel>rus>eng, library.swap, Plex scan), `choose JOB FILE`.
Slice 4c: `tick --window daytime|always` (systemd timer as user langrepack; donors removed once repacked).
Slice 3: `search TITLE [--alt T] [--year Y]` ranks baravik/RuTracker candidates (handles, no URLs).
Design: ~/migration/docs/lang-repack-design.md, section 3.1.
"""
import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import stat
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
OK = ("constant", "pal", "drift-corrected", "forced", "split")  # verdicts that get muxed (forced: the user's offset, requeue --force-offset)
SPLIT_MIN = 3  # split: strong windows needed on each side of the one jump
SPLIT_JUMP = 0.2  # split: smallest jump (s); a slow drift splits into two runs a few tens of ms apart, which is no jump
SPLIT_MAX = 60.0  # split: largest jump (s) filled with silence or cut; more is a missing scene: review
DENSE_WIN = 20.0   # fallback scan: non-overlapping windows of this length over the whole runtime
DENSE_MAX = 120    # at most this many (a 2 h film: one per minute)
DENSE_MIN = 8      # strong windows needed, all on one line
DENSE_COVER = 0.6  # share of the runtime they must span
# a job the user accepted as loosely synced (`requeue ID ready --loose`): no original on either side, dub vs dub
# (Pettson E01: 5 strong windows at +7.32..+7.35 s, ~35 ms wobble); fewer windows, more drift and spread allowed
LOOSE_DENSE_MIN, LOOSE_DRIFT, LOOSE_SPREAD = 4, 0.045, 0.045
# verify: a window with corr below this found nothing (bel dub vs the original in dialogue: 0.02-0.06, its peak lands
# anywhere in +/-SPAN); with VERIFY_CONF_MIN such windows or more, only they count (OtGW E09: the 4-5 windows over
# 0.19 at 0 ms, outvoted by 11 noise windows -> median 45 ms, exit 4). Fewer (dub vs dub, Pettson): all windows, as before
VERIFY_CORR, VERIFY_CONF_MIN = 0.1, 3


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
    os.makedirs(d)  # must be new: one that exists could be a planted symlink
    _log = open(os.path.join(d, "job.log"), "a", encoding="utf-8")
    log(f"langrepack {os.path.realpath(sys.argv[0])}")
    log(f"argv {json.dumps(sys.argv[1:], ensure_ascii=False)}")
    return d


def run(cmd, logged=False, ok=(0,)):
    """Run a tool; `logged` steps (probe, mux) go to the job log. Any failure logs the tool's output tails.
    ok: exit codes that are success; mkvmerge's 1 is warnings only (e.g. a track UID both inputs use, Owl House S03E01)."""
    if logged:
        log("run " + " ".join(cmd))
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode and p.returncode in ok:
        log(f"warnings (exit {p.returncode}): {p.stdout.decode(errors='replace')[-2000:]}")
    elif p.returncode:  # mkvmerge -q writes its messages to stdout
        log(f"FAILED exit {p.returncode}: {' '.join(cmd)}\n{p.stderr.decode(errors='replace')[-2000:]}"
            f"\n{p.stdout.decode(errors='replace')[-2000:]}")
        raise subprocess.CalledProcessError(p.returncode, cmd, p.stdout, p.stderr)
    return p.stdout


def probe(path):
    out = run([FFPROBE, "-v", "error", "-show_entries",
               "format=duration:stream=index,codec_type,codec_name,channels,sample_rate,"
               "avg_frame_rate,width,height,start_time:stream_tags=language,title:stream_disposition=default,forced",
               "-of", "json", path], logged=True)
    j = json.loads(out)
    streams = []
    for s in j["streams"]:
        if s["codec_type"] not in ("video", "audio", "subtitle"):
            continue
        if s["codec_type"] == "video" and s.get("avg_frame_rate") in (None, "0/0"):
            continue  # cover art
        streams.append({
            "index": s["index"], "type": s["codec_type"], "codec": s["codec_name"],
            "channels": s.get("channels"), "sample_rate": int(s.get("sample_rate", 0)) or None,
            "fps": s.get("avg_frame_rate"), "size": f'{s.get("width")}x{s.get("height")}' if s.get("width") else None,
            "language": s.get("tags", {}).get("language"), "title": s.get("tags", {}).get("title"),
            "default": bool(s.get("disposition", {}).get("default")), "forced": bool(s.get("disposition", {}).get("forced")),
        })
    return {"path": path, "duration": float(j["format"].get("duration") or 0) or None, "streams": streams}  # None: raw stream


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
    if not len(x):
        return x
    x = x - np.convolve(x, np.ones(8) / 8, mode="same")  # crude high-pass
    e = np.abs(x).reshape(-1, hop).mean(axis=1)
    return np.maximum(np.diff(np.log1p(e * 100), prepend=0), 0)


def xcorr(win, seg):
    """Normalised cross-correlation of win against every position in seg; returns (best_pos, peak, psr)."""
    L = len(win)
    if L == 0 or len(seg) <= L or win.std() == 0:  # empty: the window lies past the end of a shorter file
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


def windows(duration, win, n=16):
    # n=16: many: a bel dub vs the original agrees exactly but only in its louder stretches (OtGW: 5 of 16)
    span = duration - win - 60
    return [30 + span * (i + 0.5) / n for i in range(n)]


def measure(base, bidx, donor, didx, duration, stretch, win, guess=0.0, search=SEARCH, n=16, hop=HOP):
    """Offsets base_time - donor_time (donor in the stretched timeline) at spread-out windows."""
    res = []
    for t in windows(duration, win, n):
        eb = envelope(extract(base, bidx, t, win), hop)
        lo = t - guess - search
        ed = envelope(extract(donor, didx, lo, win + 2 * search, stretch), hop)
        r = xcorr(eb, ed)
        if r is None:
            res.append({"t": round(t, 1), "good": False})
            continue
        k, peak, psr = r
        off = t - (lo + k * hop / SR)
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
    # the original audio on both sides is the same mix: eng first, then any other shared original (anime: jpn/jpn)
    shared = sorted({s["language"] for s in ba} & {s["language"] for s in da} - {"bel", "rus", "und", None},
                    key=lambda x: (x != "eng", x))
    if shared and base_ref is None and donor_ref is None:
        lang = shared[0]
        return (next(i for i, s in enumerate(ba) if s["language"] == lang),
                next(i for i, s in enumerate(da) if s["language"] == lang), f"{lang}/{lang}")
    # no shared language (a Belarusian-only base): the donor's original carries the same music and effects under
    # the bel dub or voice-over (Vinland: bel vs jpn 4/4, bel vs rus 2/4); else its Russian track
    do = [i for i, s in enumerate(da) if s["language"] not in ("bel", "rus", "ukr", "und", None)]
    dr = [i for i, s in enumerate(da) if s["language"] == "rus"]
    how = "base/donor-orig" if do and donor_ref is None else "base/donor-rus"
    return (base_ref if base_ref is not None else 0), (donor_ref if donor_ref is not None else (do or dr or [0])[0]), how


def dense(bp, dp, bref, dref, st, need=DENSE_MIN):
    """Fallback when the 16-window pass finds too little: a bel dub vs the original matches only in music and
    effects (OtGW E09: 3 of the 16 sampled). Non-overlapping 20 s windows on the 1 kHz envelope (E09: 10/31 strong,
    all at +1.066 s; the 100 Hz one finds 4/30). Accepted only if every strong window lies on one line, there are
    DENSE_MIN of them and they span DENSE_COVER of the runtime."""
    n = max(1, min(DENSE_MAX, int((bp["duration"] - DENSE_WIN - 60) // DENSE_WIN)))
    res = measure(bp["path"], bref, dp["path"], dref, bp["duration"], st, DENSE_WIN, n=n, hop=FINE_HOP)
    strong = [r for r in res if r["good"]]
    f = fit(res)
    off = [r for r in strong if not f or r not in f[2]]
    cover = (strong[-1]["t"] - strong[0]["t"] + DENSE_WIN) / bp["duration"] if strong else 0.0
    ok = f is not None and not off and len(strong) >= need and cover >= DENSE_COVER
    fs = f"fit offset {f[0]:+.3f}s slope {f[1]:.2e} inliers {len(f[2])}/{len(res)}" if f else "no fit"
    ws = " ".join(f"{r['t']:.0f}:{r['offset']:+.2f}/{r['psr']}" for r in strong)
    log(f"dense stretch={st:.7f}: strong {len(strong)}/{len(res)}, {len(off)} off the line, cover {cover:.2f}, {fs}: "
        f"{'accepted' if ok else 'rejected'} | strong {ws}")
    return {"stretch": st, "windows": res, "fit": f, "share": len(strong) / len(res), "dense": True} if ok else None


def split_runs(res):
    """One jump rather than another cut: every strong window before some time on offset A, every one after on B
    (RotK Extended: anibel's join of the two discs adds 7.0 s of black at 7655 s; windows <=7379 s at +0.02, >=8359 s
    at +7.12). One strong window between them may fit neither (it straddles the jump). (A, B, lo, hi) or None, where
    the jump lies in base time [lo, hi]."""
    s = sorted((r for r in res if r["good"]), key=lambda r: r["t"])
    for k in range(SPLIT_MIN, len(s) - SPLIT_MIN + 1):
        for gap in (0, 1):
            a, b = s[:k], s[k + gap:]
            if len(b) < SPLIT_MIN:
                continue
            A, B = float(np.median([r["offset"] for r in a])), float(np.median([r["offset"] for r in b]))
            if SPLIT_JUMP <= abs(B - A) <= SPLIT_MAX and all(abs(r["offset"] - A) <= TOL for r in a) and all(abs(r["offset"] - B) <= TOL for r in b):
                return A, B, a[-1]["t"], b[0]["t"]
    return None


def split_point(bp, dp, bref, dref, st, A, B, lo, hi):
    """The jump time T (base timeline) in [lo, hi]: on 1 kHz onset envelopes, the base agrees with the donor at offset A
    before T and at B after it; T maximises the sum of both agreements. Where neither side has sound (black, silence)
    the score is flat: the leftmost T is taken, so the inserted gap gets the silence and no donor audio lands in it."""
    eb = envelope(extract(bp["path"], bref, lo, hi - lo), FINE_HOP)
    da = envelope(extract(dp["path"], dref, lo - A, hi - lo, st, pad=True), FINE_HOP)
    db = envelope(extract(dp["path"], dref, lo - B, hi - lo, st, pad=True), FINE_HOP)
    n = min(len(eb), len(da), len(db))
    pa, pb = eb[:n] * da[:n], eb[:n] * db[:n]
    score = np.concatenate([[0.0], np.cumsum(pa)]) + pb.sum() - np.concatenate([[0.0], np.cumsum(pb)])
    top = float(score.max())
    k = int(np.argmax(score >= top - 1e-3 * abs(top)))
    return lo + k * FINE_HOP / SR


def decide_split(bp, dp, bref, dref, st, runs, v):
    """Verdict 'split' from split_runs: 1 ms offsets on each side, then the jump point."""
    A, B, lo, hi = runs
    sides = []
    for off, ts in ((A, [r["t"] for r in v["windows"] if r["good"] and r["t"] <= lo]),
                    (B, [r["t"] for r in v["windows"] if r["good"] and r["t"] >= hi])):
        fo = np.array([refine(bp["path"], bref, dp["path"], dref, t, off, st)[0] for t in ts])
        fo = fo[np.abs(fo - np.median(fo)) <= TOL / 2]
        sides.append((float(np.median(fo)), float(np.median(np.abs(fo - np.median(fo))))))
    (a, ma), (b, mb) = sides
    t = split_point(bp, dp, bref, dref, st, a, b, lo, hi + v.get("win", 60))
    log(f"split: {a:+.4f}s before {t:.3f}s, {b:+.4f}s after (jump {(b - a) * 1000:+.0f} ms), searched {lo:.0f}-{hi:.0f}s")
    v.update(verdict="split", offset=a, split={"t": round(t, 3), "offset": round(b, 4)},
             fine_spread_ms=round(max(ma, mb) * 1000, 1), sync_quality="tight" if max(ma, mb) <= 0.005 else "loose")
    return v


def decide(bp, dp, bref, dref, win, loose=False):
    """Speed check, then offset/slope; returns a verdict dict."""
    ratio = dp["duration"] / bp["duration"]
    if abs(ratio - 1) <= 0.005:
        speeds = [1.0]
    elif abs(ratio - 1 / PAL) <= 0.01:
        # donor is PAL: slow it down; or not: a ~48 s recap in the base gives the same ratio (Avatar S01 HDTV vs BDRip)
        speeds = [PAL, 1.0]
    elif abs(ratio - PAL) <= 0.01:
        speeds = [1 / PAL, 1.0]  # base is PAL: speed the donor up (or extra content, as above)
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
        if split_runs(best["windows"]):
            break  # two flat runs (one jump): a slope through both is no drift
        t = attempt(best["stretch"] * (1 + best["fit"][1]))
        if t["fit"] and len(t["fit"][2]) >= len(best["fit"][2]):
            best = t
    why = None
    if not best["fit"]:
        why = "needs-review: too few good windows"
    else:
        inl = best["fit"][2]
        # quiet windows (no clear peak) are no evidence either way; a strong window off the line is (another cut)
        strong_out = [r for r in best["windows"] if r["good"] and r not in inl]
        if len(inl) / len(best["windows"]) < GOOD_SHARE and (strong_out or len(inl) < max(4, len(best["windows"]) / 4)):
            why = ("needs-review: different cut (offset clusters)" if len(strong_out) >= 2
                   else "needs-review: too few windows agree")
    if why and "different cut" not in why:
        fb = next((d for d in map(lambda st: dense(bp, dp, bref, dref, st, LOOSE_DENSE_MIN if loose else DENSE_MIN), speeds) if d), None)
        if fb:
            best, why = fb, None
    v = {"duration_ratio": round(ratio, 5), "stretch": best["stretch"], "windows": best["windows"],
         "good_share": round(best["share"], 2)}
    if best.get("dense"):
        v["dense"] = True
    if best["fit"]:
        a, b, inl = best["fit"]
        v.update(offset=a, slope=b, inliers=len(inl))
    runs = split_runs(best["windows"]) if why and "different cut" in why else None
    if runs:
        v["win"] = win
        return decide_split(bp, dp, bref, dref, best["stretch"], runs, v)
    if why:
        v["verdict"] = why
        return v

    # 1 ms refine at every agreeing window; the median is the offset, the spread says how sure it is
    def fine_at(st):
        fine = [refine(bp["path"], bref, dp["path"], dref, r["t"], a + b * r["t"], st) for r in inl]
        offs = np.array([o for o, _ in fine])
        # drift on the 1 ms offsets: the coarse ones step by HOP/SR (10 ms), so one step across a few inliers
        # reads as ~17 ms over an 11-min episode (Over the Garden Wall E03: six windows at -0.83/-0.84 s)
        # a refine that found nothing (E03 t=532: corr 0.04, 51 ms off the other five, which agree within 1 ms) is no evidence
        keep = np.abs(offs - np.median(offs)) <= TOL / 2
        tf = np.array([r["t"] for r in inl])[keep]
        bf = float(np.polyfit(tf, offs[keep], 1)[0]) if len(tf) >= 2 and np.ptp(tf) > 0 else 0.0
        return fine, offs, keep, bf

    st = best["stretch"]
    fine, offs, keep, bf = fine_at(st)
    # the drift correction above came from the coarse slope, i.e. from 10 ms steps too: OtGW E08's +4.1e-5 was one,
    # its 1 ms offsets at that stretch then drift -4.0e-5 (verify of the merged file: +7 -> -10 ms). Redo it from the
    # 1 ms slope; a correction under MAX_DRIFT over the film is none (constant)
    if not loose and abs(bf) * bp["duration"] > MAX_DRIFT and abs(st - 1) < 0.01:
        st2 = st * (1 + bf)
        st2 = 1.0 if abs(st2 - 1) * bp["duration"] <= MAX_DRIFT else st2
        log(f"fine slope {bf:.2e} at stretch {st:.7f}: re-measure at {st2:.7f}")
        st, (fine, offs, keep, bf) = st2, fine_at(st2)
        v["stretch"] = st
    v["fine"] = [{"t": r["t"], "offset": round(o, 4), "corr": round(c, 2)} for r, (o, c) in zip(inl, fine)]
    v["fine_slope"] = bf
    # loose: dub vs dub wobbles rather than drifts (Pettson E01: 7.306..7.333 s, but its slope over 200 s
    # extrapolates to 76 ms), so judge the measured range itself
    drift = float(np.ptp(offs[keep])) if loose else abs(bf) * bp["duration"]
    if drift > (LOOSE_DRIFT if loose else MAX_DRIFT):
        v["verdict"] = f"needs-review: drift {drift * 1000:.0f} ms over the film after correction"
        return v
    v["offset"] = float(np.median(offs))
    v["fine_spread_ms"] = round(float(np.median(np.abs(offs - v["offset"]))) * 1000, 1)  # MAD
    # tight: windows agree within a frame-ish; loose: a human may need the player's audio offset (Howl's ОРТ: 23 ms, "slight delay")
    v["sync_quality"] = "tight" if v["fine_spread_ms"] <= 5 else "loose"
    v["verdict"] = "constant" if st == 1.0 else ("pal" if abs(st - 1) > 0.01 else "drift-corrected")
    return v


LANG_RANK = {"bel": 0, "rus": 1, "eng": 2}


def order_args(tracks):
    """tracks: [(file_no, stream, lang)] for audio; video first, audio bel > rus > eng > rest (stable),
    exactly one default audio (the first), subs never default or forced."""
    aud = sorted(tracks, key=lambda t: LANG_RANK.get(t[2], 3))
    return aud, [f"{fno}:{st['index']}" for fno, st, _ in aud]


def apply_lang(p, lang, force=False, track_langs=None):
    """Untagged (und/none) audio tracks get `lang` (user-confirmed, e.g. from a Belarusian file name); mux writes it.
    force: the user says the file's only audio track is `lang` whatever its tag says (enqueue-series checks one track).
    track_langs: per audio position instead, for untagged tracks (Infinity Train S2+: rus, eng)."""
    if track_langs:
        for st, tl in zip(audio(p), track_langs):
            if st["language"] in (None, "und"):
                st["language"], st["lang_set"] = tl, True
    if lang:
        for st in audio(p):
            if st["language"] in (None, "und") or (force and st["language"] != lang):
                st["language"], st["lang_set"] = lang, True
    return p


def flag_args(p, first_audio):
    """Per-file mkvmerge flags for p's tracks: default only on first_audio, no forced anywhere."""
    out = []
    for st in p["streams"]:
        if st["type"] == "video":
            continue
        dflt = "yes" if st is first_audio else "no"
        out += ["--default-track-flag", f"{st['index']}:{dflt}", "--forced-display-flag", f"{st['index']}:no"]
        if st.get("lang_set"):
            out += ["--language", f"{st['index']}:{st['language']}"]
    return out


def mux(bp, dp, dtracks, dlangs, offset, stretch, out, tmp, split=None):
    """mkvmerge: base video + all base audio, then donor tracks delayed by offset (re-encoded if stretched or split).
    split {t, a, offset}: offset a before base time t, split offset after it; the donor audio is cut at t, then
    silence is inserted (or donor audio dropped) for the jump. `offset` minus a is a constant shift on top (verify)."""
    donor_path, donor_ids = dp["path"], [audio(dp)[i]["index"] for i in dtracks]
    # Belarusian subtitles the base lacks come along (user, 2026-12-22): a baravik base keeps the library file's, and
    # an anibel subs donor gives nothing else. A stretched or split donor's would be out of time: not those.
    bel_subs = [] if any(s["type"] == "subtitle" and s["language"] == "bel" for s in bp["streams"]) else [
        s for s in dp["streams"] if s["type"] == "subtitle" and s["language"] == "bel"]
    if bel_subs and (stretch != 1.0 or split):
        log(f"donor's bel subtitles not carried: the donor is {'split' if split else 'stretched'}")
        bel_subs = []
    if stretch != 1.0 or split:
        donor_path = os.path.join(tmp, "donor-audio.mka")
        cmd = [FFMPEG, "-v", "error", "-nostdin", "-y", "-i", dp["path"]]
        fc = []
        for k, i in enumerate(dtracks):
            sr = audio(dp)[i]["sample_rate"] or 48000
            f = speed_filter(stretch, sr) if stretch != 1.0 else "anull"
            if split:
                cut = split["t"] - split["a"]  # donor time (stretched) at the jump
                s2 = split["t"] - min(split["a"], split["offset"])  # donor time where the second part starts
                gap = max(0.0, split["offset"] - split["a"])  # base has extra (black): silence
                fc.append(f"[0:a:{i}]{f},asplit=2[p{k}][q{k}];[p{k}]atrim=end={cut:.3f},asetpts=PTS-STARTPTS[r{k}];"
                          f"[q{k}]atrim=start={s2:.3f},asetpts=PTS-STARTPTS,adelay={gap * 1000:.0f}:all=1[s{k}];"
                          f"[r{k}][s{k}]concat=n=2:v=0:a=1[o{k}]")
            else:
                fc.append(f"[0:a:{i}]{f}[o{k}]")
        cmd += ["-filter_complex", ";".join(fc)]
        for k, i in enumerate(dtracks):
            cmd += ["-map", f"[o{k}]", f"-c:a:{k}", "ac3", f"-b:a:{k}", "640k"]
            if (audio(dp)[i].get("channels") or 2) > 6:
                cmd += [f"-ac:a:{k}", "6"]  # AC3 holds at most 5.1
        run(cmd + [donor_path], logged=True)
        donor_ids = list(range(len(dtracks)))
    ms = int(round(offset * 1000))
    dstreams = [{"index": tid, "type": "audio"} for tid in donor_ids]
    aud, order = order_args([(0, st, st["language"]) for st in audio(bp)] + [(1, st, lang) for st, lang in zip(dstreams, dlangs)])
    vid = [f"0:{st['index']}" for st in bp["streams"] if st["type"] == "video"]
    cmd = [MKVMERGE, "-q", "-o", out, "--track-order", ",".join(vid + order)]
    subs = ["-s", ",".join(str(s["index"]) for s in bel_subs)] if bel_subs else ["-S"]
    fonts = [] if any(s["codec"] == "ass" for s in bel_subs) else ["-M"]  # .ass subtitles need their fonts
    cmd += flag_args(bp, aud[0][1]) + [bp["path"], "-D", *subs, "-B", *fonts, "--no-chapters", "-a", ",".join(map(str, donor_ids))]
    for st, lang in zip(dstreams, dlangs):
        tid = st["index"]
        cmd += ["--sync", f"{tid}:{ms}", "--default-track-flag", f"{tid}:{'yes' if st is aud[0][1] else 'no'}"]
        if lang:
            cmd += ["--language", f"{tid}:{lang}"]
    for s in bel_subs:
        cmd += ["--sync", f"{s['index']}:{ms}", "--default-track-flag", f"{s['index']}:no"]
    if bel_subs:
        log(f"donor's bel subtitles carried: tracks {[s['index'] for s in bel_subs]}")
    cmd.append(donor_path)
    run(cmd, logged=True, ok=(0, 1))
    os.chmod(out, 0o664)


def out_audio_pos(bp, dlangs, bref, dref_slot):
    """Output audio positions of the base ref and the donor ref after order_args reordering."""
    tracks = [("b", i, st["language"]) for i, st in enumerate(audio(bp))] + [("d", k, lang) for k, lang in enumerate(dlangs)]
    srt = sorted(tracks, key=lambda t: LANG_RANK.get(t[2], 3))
    return srt.index(next(t for t in srt if t[:2] == ("b", bref))), srt.index(next(t for t in srt if t[:2] == ("d", dref_slot)))


def verify(out, bref, dref, duration):
    """Re-probe the output, start delays honoured: residual offset base-ref vs donor-ref per window."""
    res = []
    for t in windows(duration, 30):
        o, c = refine(out, bref, out, dref, t, 0.0, 1.0, pad=True)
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
    bp = apply_lang(probe(a.base), getattr(a, "base_lang", None), getattr(a, "base_lang_force", False), getattr(a, "base_track_langs", None))
    dp = probe(a.donor)
    report["probe"] = {"base": bp, "donor": dp}
    for name, p in (("base", bp), ("donor", dp)):
        log(f"{name}: {p['duration']:.1f}s, audio " + ", ".join(
            f"{i}:{s['codec']}/{s['channels']}ch/{s['language']}" for i, s in enumerate(audio(p))))
    bref, dref, how = pick_ref(bp, dp, a.base_ref, a.donor_ref)
    report["ref"] = {"base": bref, "donor": dref, "pair": how}
    log(f"reference pair: base audio {bref} vs donor audio {dref} ({how})")
    loose = getattr(a, "loose", False)
    report["loose"] = loose
    force = getattr(a, "force", None)
    if force:  # the user's own offset (Bleach E01/E02: loose Russian beats none); no verdict, verify only reported
        v = {"verdict": "forced", "offset": force["offset"], "stretch": force.get("stretch", 1.0), "sync_quality": "forced"}
        if force.get("split"):  # the user's jump: t and the offset after it (verify still has to pass)
            v.update(verdict="split", split=dict(force["split"]))
        report["forced"] = force
    else:
        v = decide(bp, dp, bref, dref, a.window, loose)
    report.update(v)
    detail = (f", offset {v['offset']:+.4f}s, stretch {v['stretch']:.7f}, spread {v.get('fine_spread_ms')} ms, "
              f"{v.get('sync_quality')}") if "offset" in v else ""
    log(f"verdict {v['verdict']}{detail}")
    if v["verdict"] not in OK or a.dry_run:
        return 0 if v["verdict"] in OK else 3
    if getattr(a, "subs_only", False):  # an anibel subs donor: its audio is only the sync reference, mux takes its subs
        dtracks, dlangs = [], []
    else:
        dtracks = [int(x) for x in a.donor_tracks.split(",")] if a.donor_tracks else list(range(len(audio(dp))))
        dlangs = a.donor_langs.split(",") if a.donor_langs else [audio(dp)[i]["language"] for i in dtracks]
    os.makedirs(a.out, exist_ok=True)
    out = os.path.join(a.out, a.name or os.path.splitext(os.path.basename(a.base))[0] + ".langrepack.mkv")
    ref_only = dref not in dtracks  # e.g. anibel's eng next to its bel dub: the verify needs it, the output doesn't
    if ref_only:
        dtracks.append(dref)
        dlangs.append(audio(dp)[dref]["language"])
    offset = v["offset"]
    split = dict(v["split"], a=v["offset"]) if v.get("split") else None
    with tempfile.TemporaryDirectory(dir=a.out) as tmp:
        for attempt in (1, 2):
            mux(bp, dp, dtracks, dlangs, offset, v["stretch"], out, tmp, split)
            ob, od = out_audio_pos(bp, dlangs, bref, dtracks.index(dref))
            chk = verify(out, ob, od, bp["duration"])
            # a peak at the edge of the +/-SPAN search means no match in that window
            good = [r["residual"] for r in chk if abs(r["residual"]) < SPAN - 0.01]
            conf = [r["residual"] for r in chk if abs(r["residual"]) < SPAN - 0.01 and r["corr"] >= VERIFY_CORR]
            need = VERIFY_CONF_MIN if len(conf) >= VERIFY_CONF_MIN else len(chk) / 2
            good = conf if len(conf) >= VERIFY_CONF_MIN else good
            resid = float(np.median(good)) if good else None
            mad = float(np.median(np.abs(np.array(good) - resid))) if good else None
            report[f"verify_{attempt}"] = {"sync_ms": int(round(offset * 1000)), "windows": chk,
                                           "residual_ms": None if resid is None else round(resid * 1000, 1),
                                           "spread_ms": None if mad is None else round(mad * 1000, 1)}
            log(f"verify {attempt} (sync {int(round(offset * 1000))} ms): residual "
                f"{report[f'verify_{attempt}']['residual_ms']} ms, spread {report[f'verify_{attempt}']['spread_ms']} ms, "
                f"{len(good)}/{len(chk)} windows matched{' (corr >= %.2f)' % VERIFY_CORR if need == VERIFY_CONF_MIN else ''}")
            # a constant container shift (e.g. AAC priming) shows as one residual everywhere: fix once
            if resid is not None and abs(resid) > 0.003 and attempt == 1 and (not force or split):
                offset += resid
                continue
            break
    report["output"] = out
    report["sync_ms"] = int(round(offset * 1000))
    report["verified"] = bool(force and not split) or (len(good) >= need and abs(resid) <= 0.005 and mad <= (LOOSE_SPREAD if loose else 0.020))
    if ref_only and report["verified"]:
        drop = audio(probe(out))[od]["index"]
        keep = [str(st["index"]) for st in audio(probe(out)) if st["index"] != drop]
        tmp_out = out + ".tmp.mkv"
        run([MKVMERGE, "-q", "-o", tmp_out, "-a", ",".join(keep), out], logged=True, ok=(0, 1))
        os.replace(tmp_out, out)
        os.chmod(out, 0o664)
        log(f"dropped the donor's reference track (output track {drop}); it was only for the sync check")
    log(f"output {out} ({os.path.getsize(out)} bytes), verified {report['verified']}")
    return 0 if report["verified"] else 4


# --- search (slice 3): ranked base (baravik) and donor (RuTracker) candidates via arr-tools/Prowlarr.
# arr-tools returns handles, never download URLs (they carry apikey=), so nothing secret is printed.
ARR_TOOLS = os.environ.get("LANGREPACK_ARR_TOOLS", "arr-tools")
INDEXERS = {"base": "baravik", "donor": "rutracker.org"}
JUNK_CAT = re.compile(r"^(PC|Console|Audio/MP3|Audio/Audiobook|Books|XXX)")
JUNK_TITLE = re.compile(r"\bOST\b|\bMP3\b|саундтрек|soundtrack|\(Score\)|isolated score|\(tracks|tracks\+\.cue", re.I)
CUT = re.compile(r"урезанн|режиссёрск|режиссерск|extended|director'?s cut|расширенн", re.I)
ABRIDGED = re.compile(r"урезанн", re.I)
DUB = re.compile(r"\bdub\b|дубляж|дублированн", re.I)
MVO = re.compile(r"\b[MD]VO\b|многоголос|двухголос", re.I)
AVO = re.compile(r"\b(AVO|VO)\b|одноголос|авторск", re.I)
DISC = re.compile(r"\bDVD[59]\b|DVD-?Video|\bBDMV\b|Blu-?ray disc", re.I)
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
    if any(c.startswith("Audio") for c in cats) and not re.search(r"[а-яё]", t, re.I):
        # a music release: rutracker's dub tracks always carry the Russian title (Belle 2021: a Naxos opera CD
        # 'Mademoiselle de Belle-Isle', 1.3 GB of FLAC, won as ext-audio over the anime)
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
    if "ext-audio" not in flags and DISC.search(t):
        s -= 40  # disc image: the film is split over VOB/m2ts files, unusable as a donor
        flags.append("disc")
    if "ext-audio" not in flags:
        # no separate audio files: the whole video is downloaded, so size counts (70 GB remux -14, 2 GB rip -0.4)
        s -= min((r.get("size") or 0) / 1e9, 75) / 5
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
NUDGE_AFTER = 2 * 3600     # bytes left unchanged this long: stop+start+reannounce the torrent (user saw Kiki stuck at 99%)
NUDGE_EVERY = 6 * 3600     # at most one nudge per torrent in this time
AUDIO_EXT = (".mka", ".ac3", ".eac3", ".dts", ".dtshd", ".thd", ".aac", ".flac", ".m4a", ".mp3", ".mpa", ".mp2", ".wav", ".opus")


def job_path(jid):
    return os.path.join(JOBS, jid + ".json")


# Sandboxed agents run as eugene too: they can write any job file, and rename or symlink anything under repack/. Eugene's
# own runs are outside that sandbox, so they must not be led by a job's fields or a symlink to write in eugene's home.
@contextlib.contextmanager
def pinned(d):
    """A path to the folder d that stays that folder whatever is renamed meanwhile; refused if a symlink led there."""
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        p = f"/proc/self/fd/{fd}"
        if os.readlink(p) != os.path.abspath(d):
            raise ValueError(f"{d}: a symlink is in the way")
        yield p
    finally:
        os.close(fd)


def write_file(path, text):
    """Write path whole or not at all, never through a symlink."""
    with pinned(os.path.dirname(path)) as d:
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        try:
            with open(fd, "w", encoding="utf-8") as f:
                f.write(text)
                os.fchmod(f.fileno(), 0o664)
            os.replace(tmp, os.path.join(d, os.path.basename(path)))
        except BaseException:
            os.unlink(tmp)
            raise


def out_folder(jid):
    """out/<id>, made if needed, without symlinks in it: tools write there by name."""
    d = os.path.join(OUT_DIR, jid)
    os.makedirs(d, exist_ok=True)
    with pinned(d) as p:
        for e in os.scandir(p):
            if e.is_symlink():
                os.unlink(e.path)
    return d


def slug(text, n):
    """text as (the start of) a job id: a leading '-' or '.' would make an id read_job skips."""
    return re.sub(r"[^\w.-]+", "_", text).lstrip("-.")[:n]


def read_job(jid):
    """The job in the file for jid, or None (said on stderr) unless it is a job of that id: ids become paths and arguments."""
    with open(job_path(jid), encoding="utf-8") as f:
        try:
            j = json.load(f)
        except ValueError:
            j = None
    name = jid.split("/")[-1]
    if isinstance(j, dict) and j.get("id") == jid and name and name[0] not in "-." and jid.isprintable():
        return j
    print(f"skipped {ascii(jid + '.json')}: not a job file of that id", file=sys.stderr)
    return None


def save(j, state=None, note=""):
    if state:
        j["state"] = state
    if j["state"] != "review" and j.pop("candidates", None) is not None:
        if os.path.isdir(os.path.join(OUT_DIR, j["id"])):
            with pinned(os.path.join(OUT_DIR, j["id"])) as d:
                shutil.rmtree(os.path.join(d, "samples"), ignore_errors=True)  # choose, requeue, drop
    j["updated"] = int(time.time())
    j.setdefault("history", []).append({"t": j["updated"], "state": j["state"], "note": note})
    os.makedirs(os.path.dirname(job_path(j["id"])), exist_ok=True)  # season donors live in jobs/donors/
    write_file(job_path(j["id"]), json.dumps(j, ensure_ascii=False, indent=2))


def load_jobs(ids=None):
    if not os.path.isdir(JOBS):
        return []
    names = sorted(n[:-5] for n in os.listdir(JOBS) if n.endswith(".json"))
    # a season donor by id (alt, requeue): donors/<key> or bases/<key>
    names += [i for i in ids or [] if re.fullmatch(r"(donors|bases)/[^/]+", i) and os.path.exists(job_path(i))]
    return [j for n in names if not ids or n in ids for j in [read_job(n)] if j]


CRASHED = []  # ids of this run's jobs that crashed
NOT_THE_JOB = (errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES)  # the disk or its permissions: every job would fail


@contextlib.contextmanager
def guard(j):
    """One job of a run's loop: a crash is logged and noted (once) on the job as it is on disk; the run goes on."""
    try:
        yield
    except Exception as e:
        if isinstance(e, OSError) and e.errno in NOT_THE_JOB:
            raise
        CRASHED.append(j["id"])
        print(f"{j['id']}: crash, skipped\n{traceback.format_exc()}", file=sys.stderr)
        for fresh in load_jobs([j["id"]]):  # none: a season donor that was never saved
            j.clear()  # drop its half-made changes: later loops of the run use the same dict
            j.update(fresh)
            note = f"crash: {type(e).__name__}: {e}"[:300]
            if all(h["note"] != note for h in j.get("history", [])):
                save(j, None, note)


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
    if "rus" in langs:
        return "rus_only"
    # known languages but neither bel nor rus (After the Party: English): Russian donor now, bel by the weekly re-check
    return "confirm_lang" if langs & {None, "und"} else "need_rus"


def cmd_enqueue(a):
    path = os.path.realpath(a.file)
    if parse_episode(path)[0] is not None:
        # an episode as a film job searches film donors and takes the biggest file of a season pack (Avatar S03E18-E21)
        print("an episode file: use enqueue-series on the show's folder (it adds only episodes without a job)", file=sys.stderr)
        return 2
    title, year = guess_title(path)
    title, year = a.title or title, a.year or year
    if not title:
        print("no title in the folder or file name: pass --title and --year", file=sys.stderr)
        return 2
    jid = slug(os.path.splitext(os.path.basename(path))[0], 100)
    if os.path.exists(job_path(jid)):
        print(f"job exists: {jid}", file=sys.stderr)
        return 2
    p = apply_lang(probe(path), a.lang)
    j = {"id": jid, "path": path, "title": title, "alt": a.alt or [], "year": year, "created": int(time.time()),
         "audio": [s["language"] for s in audio(p)], "tried": [], "donor": None, "lang": a.lang}
    save(j, classify(p), "enqueued")
    print(f"{jid}: {j['state']} (audio {','.join(j['audio'])}; {title} {year})")
    return 0


def cmd_status(a):
    jobs = load_jobs()
    if a.json:
        print(json.dumps(jobs, ensure_ascii=False, indent=2))
        return 0
    for j in jobs:
        d = j.get("donor") or j.get("bel_base") or {}
        extra = f" torrent {d.get('torrent')} {d.get('progress', '')}" if d else ""
        print(f"{j['state']:15} {j['id'][:60]:60}{extra}  {j['history'][-1]['note'][:80]}")
    for j in load_season_donors() + load_season_donors("bases"):
        d = j.get("donor") or j.get("bel_base") or {}
        extra = f" torrent {d.get('torrent')} {d.get('progress', '')}" if d else ""
        print(f"{j['state']:15} {j['id'][:60]:60}{extra}  {j['history'][-1]['note'][:80]}")
    return 0


def pick_files(files, year=None):
    """Audio files when the donor has non-English external audio (dub ones if named), else the biggest video file
    (an English-only .ac3 beside an AVI means the Russian tracks are inside the video)."""
    aud = [f for f in files if f["name"].lower().endswith(AUDIO_EXT)]
    aud = [f for f in aud if not re.search(r"\b(UA|UKR)\b|укр", f["name"], re.I)] or aud
    if any(not re.search(r"\beng", f["name"], re.I) for f in aud):
        dub = [f for f in aud if re.search(r"dub|дубл|\beng", f["name"], re.I)]
        return dub or aud
    # a multi-film pack (LOTR trilogy, three avi of ~2.34 GB): the film-sized file named with the job's year, if any is
    big = max(f["length"] for f in files)
    ylike = re.compile(rf"(?<!\d){year}(?!\d)")
    in_year = [f for f in files if year and f["length"] >= big / 2 and ylike.search(os.path.basename(f["name"]))]
    return [max(in_year or files, key=lambda f: f["length"])]


def norm(x):
    return " " + re.sub(r"[\W_]+", " ", x.lower()).strip() + " "


# after our show's name in a release title, only these may follow: a bracket, season, year, resolution or 'TV'.
# Anything else is another title in the franchise ('Bleach: Sennen Kessen-hen', 'Bleach Movie 4').
AFTER_NAME = re.compile(r"$|[\[(/|]|(?:S\d|Season\b|Сезон|\d{1,2}\s*сезон|(?:19|20)\d\d\b|\d{3,4}p\b|TV\b|Complete\b)", re.I)


def names_show(title, names):
    """One of the ' / '-separated parts of the title starts with one of our names, followed only by AFTER_NAME."""
    for part in re.split(r"\s+/\s+", title):
        for n in names:
            m = re.match(r"\s*" + r"[\W_]+".join(map(re.escape, re.findall(r"[^\W_]+", n))) + r"(?![^\W_])", part, re.I)
            if m and AFTER_NAME.match(re.sub(r"^[\s\-–:.,]+", "", part[m.end():])):
                return True
    return False


def pack_fits(title, names, season, strict=False):
    """A season-pack candidate: names our show (not a sequel or film of it), its season range (if any) holds our
    season, and it isn't an unfinished season ('Серии: 1-12 из 20', 'E12 of 24'). The file map is the real check."""
    if not names_show(title, names):
        return False
    m = next(filter(None, (re.search(rx, title, re.I) for rx in (
        r"(?:Сезон[ыа]?|Season|Книг[аи]|Books?)\s*:?\s*0?(\d{1,2})(?:\s*[-–]\s*0?(\d{1,2}))?",
        r"\b0?(\d{1,2})(?:\s*[-–]\s*0?(\d{1,2}))?\s*сезон",
        r"\bS(\d{2})(?:\s*-\s*S?(\d{2}))?\b",
        r"\bS(\d{1,2})(?:-S?(\d{1,2}))?E\d"))), None)  # RuTracker's 'S3E1-3 of 3'
    if m:
        lo = int(m.group(1))
        hi = int(m.group(2) or lo)
        if not lo <= season <= hi:
            return False
    elif season != 1 or strict:
        return False  # no season in the title: likely the first or a whole-series pack; only trust it for season 1
        # (strict: baravik names series packs S01.., so a title without one is a film or special)
    for rx in (r"Серии\s*:?\s*\d+\s*[-–]\s*(\d+)\s*из\s*(\d+)", r"(?:\b|(?<=\d))E(?:\d+-)?(\d+)(?:\+\d+)?\s*of\s*(\d+)"):
        m = re.search(rx, title, re.I)
        if m and int(m.group(1)) < int(m.group(2)):
            return False
    return True


def next_donor(j):
    """need_rus: search, take the best untried candidate, add it at a trickle. A season donor (jobs/donors/, has
    'eps') searches by title only and keeps packs that fit its season."""
    res, errs = [], []
    season = "eps" in j
    names = [j["title"]] + j["alt"]
    # an extended or director's cut base syncs only with the same cut (LOTR RotK Extended, 15798 s: the theatrical
    # donors it got, 11560 s, can't); a shortened (урезанн) donor never fits
    want_cut = bool(CUT.search(os.path.basename(j.get("path") or "")))
    for t in names:
        q = t if season else f"{t} {j['year'] or ''}".strip()
        r, err = arr("prowlarr.search", "--query", q, "--indexer", INDEXERS["donor"])
        if err:
            errs.append(err)
            continue
        for c in r:
            if season and not pack_fits(c["title"], names, j["season"]):
                continue
            s, flags = score("donor", c, None if season else j["year"])
            if s is not None and "dead" not in flags and ("cut" in flags) == want_cut and not ABRIDGED.search(c["title"]) \
                    and c["title"] not in j["tried"] and all(c["title"] != x[2]["title"] for x in res):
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
    j.pop("choice", None)  # a hand-picked file belongs to the previous donor
    j["donor"] = {"title": c["title"], "score": round(s, 1), "flags": flags, "torrent": added["id"], "name": added.get("name"),
                  "added": int(time.time()), "selected": None, "indexer": INDEXERS["donor"]}
    log(f"{j['id']}: donor {added['id']} {c['title']}")
    save(j, "donor_download", f"added torrent {added['id']} ({','.join(flags)})")


def find_torrent(d):
    """The donor's torrent now: (entry, None), (None, None) if gone, (None, err) if Transmission can't be asked.
    Transmission numbers torrents per session, so the id is only trusted while the name still matches."""
    r, err = arr("transmission.list")
    if err:
        return None, err
    by_id = next((x for x in r if x["id"] == d["torrent"]), None)
    if not d.get("name"):
        d["name"] = by_id and by_id["name"]  # jobs from before names were kept: the id is still this session's
        return by_id, None
    if by_id and by_id["name"] == d["name"]:
        return by_id, None
    if re.fullmatch(r"[0-9a-f]{40}", d["name"]):
        # added as a magnet: Transmission names it by its hash until the metadata arrives, then by its real name.
        # addedDate is what still identifies it (it survives restarts); our clock and Transmission's are the same box.
        def gap(x):
            return abs(x.get("addedDate", 0) - d.get("added", 0))
        near = sorted((x for x in r if "repack" in (x.get("downloadDir") or "") and gap(x) <= 120), key=gap)
        if by_id in near:
            near = [by_id]
        if len(near) > 1 and gap(near[0]) == gap(near[1]):
            return None, f"torrent {d['name']}: two torrents added at the same time, can't tell which"
        if near and not re.fullmatch(r"[0-9a-f]{40}", near[0]["name"]):
            log(f"torrent {d['name']}: metadata arrived, now {near[0]['name']!r} (id {near[0]['id']})")
            d["name"], d["torrent"] = near[0]["name"], near[0]["id"]
        if near:
            return near[0], None
    t = next((x for x in r if x["name"] == d["name"] and "repack" in (x.get("downloadDir") or "")), None)
    if t:
        log(f"torrent {d['name']!r}: id {d['torrent']} -> {t['id']}")
        d["torrent"] = t["id"]
    return t, None


def donor_users(d, me):
    """Other jobs (episodes, season donors) that still need donor torrent d. One torrent can serve several jobs: the
    Avatar S01 season pack was also the finale's (film job) donor, and dropping it there would have removed it."""
    def same(x):
        if not x:
            return False
        return x.get("name") == d.get("name") if x.get("name") and d.get("name") else x.get("torrent") == d.get("torrent")
    users = []
    for o in load_jobs() + load_season_donors() + load_season_donors("bases"):
        if o["id"] != me and o["state"] not in ("done", "abandoned", "exempt") and any(same(o.get(k)) for k in ("donor", "fallback_donor")):
            users.append(o)
    return users


def in_library(tid):
    """True if every file of torrent tid on disk is a plain file and one has another link (a library copy).
    arr()'s error is cut at 200 chars, so this is checked here rather than read from it."""
    r, err = arr("transmission.files", "--id", str(tid))
    if err:
        return False
    linked = False
    for f in r.get("files") or []:
        try:
            st = os.lstat(os.path.join(r["downloadDir"], f["name"]))
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        linked = linked or st.st_nlink > 1
    return linked


def drop_donor(j, why, slot="donor"):
    if slot == "bel_base":  # the baravik rip: try the next hit from the weekly re-check
        t, err = find_torrent(j["bel_base"])
        if t:
            _, err = arr("transmission.remove", "--id", str(t["id"]))
        return save(j, "bel_found", f"{why}; " + (f"removed torrent {t['id']}" if t and not err else f"torrent not removed ({err or 'not found'})"))
    if j.get("donor_key"):  # an episode: the season pack is shared, leave it
        return save(j, "review", f"{why}; season donor kept for the other episodes")
    if j["donor"].get("anibel"):  # no torrent: the staging copy is anibel's (anibel rm)
        j["donor"] = None
        return save(j, "need_rus", f"{why}; anibel donor dropped, staging copy kept")
    users = donor_users(j["donor"], j["id"])
    if users:
        return save(j, "need_rus", f"{why}; torrent {j['donor'].get('torrent')} kept, {len(users)} other jobs use it ({users[0]['id']})")
    t, err = find_torrent(j["donor"])
    if t:
        _, err = arr("transmission.remove", "--id", str(t["id"]))
    what = f"removed torrent {t['id']}" if t and not err else f"torrent not removed ({err or 'not found'})"
    save(j, "need_rus", f"{why}; {what}")


def check_download(j, slot="donor"):
    d = j[slot]
    t, err = find_torrent(d)
    if err:
        return save(j, None, f"transmission.list failed, retry next tick: {err}")
    if t is None:
        return save(j, "need_rus" if slot == "donor" else "bel_found", f"torrent {d.get('name') or d['torrent']} gone")
    if "repack" not in (t.get("downloadDir") or ""):
        # transmission.add returned a torrent that was already there (e.g. the library's own release, grabbed by
        # Sonarr): it is no download of ours, so never select or remove it. It stays in tried; the search goes on.
        return save(j, "need_rus" if slot == "donor" else "bel_found",
                    f"torrent {t['id']} was already in {t.get('downloadDir')} (the library's own release?), not a donor; left alone")
    tid = str(t["id"])
    age = (time.time() - d["added"]) / 86400
    if d["selected"] is None:
        r, err = arr("transmission.files", "--id", tid)
        if err:
            return save(j, None, f"files failed: {err}")
        files = r.get("files") or []
        if not files:
            return drop_donor(j, "no metadata", slot) if age > NO_META_DAYS else None
        if any(re.search(r"(^|/)(VIDEO_TS|BDMV)/", f["name"]) for f in files):
            return drop_donor(j, "disc image (VIDEO_TS/BDMV): no single file holds the film", slot)
        if slot == "bel_base" and "eps" not in j:
            vids = [f for f in files if f["name"].lower().endswith(VIDEO_EXT) and not re.search(r"(^|/)sample", f["name"], re.I)]
            if not vids:
                return drop_donor(j, "no video file in the baravik release", slot)
            want = [max(vids, key=lambda f: f["length"])]
        elif "eps" in j:
            m, problems = map_season([f["name"] for f in files], j["season"], j["eps"], video=slot == "bel_base")
            # a donor pack may lack a few library episodes (Avatar S02: the library's E13 is really E14, the pack joins
            # E12E13): those go to review with the pack (choose), the rest go ahead. Fatal: duplicates, half missing
            gaps = slot == "donor" and len(m) >= len(j["eps"]) / 2 and all(p.startswith("missing") for p in problems)
            if problems and not gaps:
                return drop_donor(j, "pack doesn't fit the season: " + "; ".join(problems), slot)
            d["map"] = {str(e): n for e, n in m.items()}
            if problems:
                log(f"{j['id']}: pack maps {len(m)} of {len(j['eps'])} episodes; {problems[0]}: those go to review")
            want = [f for f in files if f["name"] in m.values()]
        else:
            want = pick_files(files, j.get("year"))
        idx = {f["index"] for f in want}
        # a pack shared with another job (S02 and S03 from one full-series pack): never unselect its files
        keep = {n for o in donor_users(d, j["id"]) for n in ((o.get("donor") or {}).get("selected") or [])}
        rest = [f["index"] for f in files if f["index"] not in idx and f["name"] not in keep]
        args = ["--wanted", ",".join(map(str, sorted(idx)))] + (["--unwanted", ",".join(map(str, rest))] if rest else [])
        for op, extra in (("transmission.select", args), ("transmission.unlimit", [])):
            _, err = arr(op, "--id", tid, *extra)
            if err:
                return save(j, None, f"{op} failed: {err}")
        d["selected"] = [f["name"] for f in want]
        d["downloadDir"] = r.get("downloadDir")
        return save(j, None, f"selected {len(want)} of {len(files)} files, {sum(f['length'] for f in want) / 1e9:.1f} GB")
    d["progress"] = f"{100 - 100 * t['leftUntilDone'] / max(t['sizeWhenDone'], 1):.0f}%"
    if t["leftUntilDone"] == 0:
        d["files"] = [os.path.join(d["downloadDir"], n) for n in d["selected"]]
        if "eps" in j:
            return base_season_ready(j) if slot == "bel_base" else season_ready(j)
        if slot == "bel_base":
            d["done"] = int(time.time())  # the month of seeding counts from here
            return save(j, "ready", f"baravik base complete: {os.path.basename(d['files'][0])}")
        return save(j, "ready", f"donor complete: {len(d['files'])} files")
    if age > STALL_DAYS:
        return drop_donor(j, f"stalled at {d['progress']} after {STALL_DAYS} days", slot)
    now = time.time()
    asked = d.pop("nudge_now", False)  # `langrepack nudge`: the user asked (the web page has no arr-tools access)
    stuck = t["leftUntilDone"] == d.get("left") and now - d["left_since"] > NUDGE_AFTER
    if asked or (stuck and now - d.get("nudged", 0) > NUDGE_EVERY):
        _, err = arr("transmission.nudge", "--id", tid)
        d["nudged"] = now  # also on error: once per NUDGE_EVERY, never every tick
        idle = (now - d.get("left_since", now)) / 3600
        d["left"], d["left_since"] = t["leftUntilDone"], now
        why = "nudged on request" if asked else f"no progress for {idle:.1f} h at {d['progress']}: nudged"
        log(f"{j['id']}: torrent {tid} at {d['progress']}: {why}: {err or 'ok'}")
        return save(j, None, why + (f" (failed: {err})" if err else ""))
    if t["leftUntilDone"] != d.get("left"):
        d["left"], d["left_since"] = t["leftUntilDone"], now
    save(j, None, f"downloading {d['progress']}")


def ordered(jobs):
    """Queue order: higher priority first (unset = 0), then by id (alphabetical, as before priorities)."""
    return sorted(jobs, key=lambda j: (-j.get("priority", 0), j["id"]))


def season_key(j):
    return re.sub(r"E\d+$", "", j["id"])  # Series.S01E005 -> Series.S01


def load_season_donors(sub="donors"):
    """Season pseudo-jobs: donors/ (Russian season packs, 5c) or bases/ (baravik season packs, 5d)."""
    d = os.path.join(JOBS, sub)
    if not os.path.isdir(d):
        return []
    return [j for n in sorted(os.listdir(d)) if n.endswith(".json") for j in [read_job(f"{sub}/{n[:-5]}")] if j]


def in_flight():
    """Donor torrents downloading: films one each, a season pack once for all its episodes."""
    return sum(x["state"] in ("donor_download", "base_download")
               for x in load_jobs() + load_season_donors() + load_season_donors("bases"))


def season_ready(sd):
    """Season pack complete: every waiting episode it maps gets its own file and goes to ready."""
    d, key, n = sd["donor"], sd["id"].split("/", 1)[1], 0
    for j in load_jobs():
        if j.get("episode") is not None and season_key(j) == key and j["state"] == "need_rus" and str(j["episode"]) in d["map"]:
            j["donor_key"] = key
            j.pop("choice", None)
            j["donor"] = {k: d.get(k) for k in ("title", "score", "flags", "torrent", "name", "added", "indexer")}
            j["donor"]["files"] = [os.path.join(d["downloadDir"], d["map"][str(j["episode"])])]
            save(j, "ready", f"season donor complete: {os.path.basename(j['donor']['files'][0])}")
            n += 1
        elif j.get("episode") is not None and season_key(j) == key and j["state"] == "need_rus":
            # not in the pack's map (check_download let a few gaps through): a human picks one of its files; choose
            # allows the season pack's files
            j["donor_key"] = key
            j["donor"] = {k: d.get(k) for k in ("title", "score", "flags", "torrent", "name", "added", "indexer")}
            j["donor"]["files"] = []
            save(j, "review", f"E{j['episode']:02d} is not in the season pack's map: choose one of its files by hand")
    return save(sd, "ready", f"donor complete: {n} episodes ready")


def step_jobs(ids):
    jobs = ordered(load_jobs(ids))
    for j in jobs:
        with guard(j):
            if j["state"] == "donor_download":
                check_download(j)
    for j in jobs:
        with guard(j):
            if j["state"] == "base_download":
                check_download(j, "bel_base")
    for sd in load_season_donors():
        with guard(sd):
            if sd["state"] == "donor_download":
                check_download(sd)
    for sd in load_season_donors("bases"):
        with guard(sd):
            if sd["state"] == "base_download":
                check_download(sd, "bel_base")
    for j in jobs + load_season_donors("bases"):
        with guard(j):
            if j["state"] == "bel_found" and in_flight() < MAX_IN_FLIGHT:
                next_base(j)
    for j in jobs:
        with guard(j):
            if j["state"] == "need_rus" and "episode" not in j and in_flight() < MAX_IN_FLIGHT:
                next_donor(j)
    waiting = {}  # season key -> its need_rus episodes, in queue order
    for j in ordered(load_jobs(ids)):
        if j["state"] == "need_rus" and j.get("episode") is not None:
            waiting.setdefault(season_key(j), []).append(j)
    have = {sd["id"].split("/", 1)[1]: sd for sd in load_season_donors()}
    for key, eps in waiting.items():
        with guard(have.get(key) or {"id": f"donors/{key}"}):
            sd = have.get(key)
            if sd and sd["state"] == "ready":
                # the pack is here but has no file for these (enqueued after it was mapped): say so instead of waiting silently
                for j in eps:
                    note = f"waiting: season pack {sd['donor']['torrent']} has no file for this episode (season donor busy)"
                    if j["history"][-1]["note"] != note:
                        save(j, None, note)
                continue
            if sd and sd["state"] == "done":
                sd["tried"] = []  # season finished and its pack removed: search again for the late episodes, old packs included
            elif sd and sd["state"] != "need_rus":
                continue  # downloading, or review: no donor left
            if in_flight() >= MAX_IN_FLIGHT:
                break
            e0 = eps[0]
            sd = sd or {"id": f"donors/{key}", "title": e0["title"], "alt": e0.get("alt", []), "year": e0.get("year"),
                        "season": e0["season"], "tried": [], "donor": None, "created": int(time.time())}
            sd["eps"] = sorted(j["episode"] for j in eps)
            next_donor(sd)


def cmd_step(a):
    step_jobs(a.ids)
    return cmd_status(a)


# --- work (slice 4b): CPU steps for ready/retag jobs, then library.swap and a Plex scan. Run in the window.
OUT_DIR = os.environ.get("LANGREPACK_OUT", "/srv/media/Transmission/repack/out")
MAX_CRASHES = 2
QUEUE_LOCK = None  # fd of jobs/.lock while this run holds it (main); merge_unlocked lets go of it during a merge


def lock_fd(name):
    os.makedirs(JOBS, exist_ok=True)
    with pinned(JOBS) as d:
        return os.open(os.path.join(d, name), os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o664)


def take_merge_lock():
    """jobs/.merge.lock, held by the one run that merges (tick or `work`) until it exits: while it is held, a job in
    'merging' is live, not a crash. Never waited for: its holder may be waiting for the queue lock this run holds."""
    try:
        fcntl.flock(lock_fd(".merge.lock"), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def merge_unlocked(a):
    """The merge itself without the queue lock: a UHD remux takes 10+ min, and CLI and web actions failed with 75 all
    along (Two Towers, 2026-12-16). The job is saved as 'merging' first, and nothing picks or changes a merging job."""
    if QUEUE_LOCK is not None:
        fcntl.flock(QUEUE_LOCK, fcntl.LOCK_UN)
    try:
        return cmd_merge(a)
    finally:
        if QUEUE_LOCK is not None:
            fcntl.flock(QUEUE_LOCK, fcntl.LOCK_EX)


def needs_retag(p):
    aud = audio(p)
    ranks = [LANG_RANK.get(s["language"], 3) for s in aud]
    subs = [s for s in p["streams"] if s["type"] == "subtitle"]
    one_default = [s["default"] for s in aud] == [True] + [False] * (len(aud) - 1)
    forced = any(s["forced"] for s in aud) or any(s["default"] or s["forced"] for s in subs)
    return ranks != sorted(ranks) or not one_default or forced


def retag(p, out):
    aud, order = order_args([(0, st, st["language"]) for st in audio(p)])
    vid = [f"0:{st['index']}" for st in p["streams"] if st["type"] == "video"]
    run([MKVMERGE, "-q", "-o", out, "--track-order", ",".join(vid + order)] + flag_args(p, aud[0][1]) + [p["path"]], logged=True, ok=(0, 1))
    os.chmod(out, 0o664)


def remux_loss(p, q):
    """What a plain remux (probe q) lost of its source (probe p), or None. mkvmerge only warns about a damaged source."""
    if (p["duration"] or 0) - (q["duration"] or 0) > 1:  # longer is fine: nothing was lost
        return f"lasts {q['duration'] or 0:.1f} s, the library file {p['duration'] or 0:.1f} s"
    for t in ("video", "audio", "subtitle"):
        a, b = (sum(s["type"] == t for s in x["streams"]) for x in (p, q))
        if a != b:
            return f"has {b} {t} tracks, the library file {a}"
    return None


def pick_donor(j):
    """(file, donor_tracks, donor_langs) or (None, reason) for review. One rus track; eng too if the base lacks it."""
    files = j["donor"]["files"]
    aud = [f for f in files if f.lower().endswith(AUDIO_EXT)]
    if aud:
        rus = [f for f in aud if not re.search(r"\beng", f, re.I)]
        dub = [f for f in rus if re.search(r"dub|дубл", f, re.I)]
        pick = dub if len(dub) == 1 else rus if len(rus) == 1 else None
        if not pick:
            # the web card plays a clip of each (make_samples); args are what `choose ID FILE` takes besides the file
            root = os.path.join(j["donor"].get("downloadDir") or "", j["donor"].get("name") or "")
            j["candidates"] = [{"file": f, "track": None, "args": [],
                                "label": os.path.basename(os.path.dirname(f)) if os.path.dirname(f) != root else os.path.basename(f)}
                               for f in rus]
            return None, f"{len(rus)} Russian audio files, none clearly the dub: langrepack choose {j['id']} FILE"
        return (pick[0], [0], ["rus"]), None
    p = probe(files[0])
    da = audio(p)
    rus = [i for i, s in enumerate(da) if s["language"] == "rus"]
    if not rus and len(da) == 1 and da[0]["language"] in (None, "und") and j["donor"].get("indexer") == INDEXERS["donor"]:
        # an AVI's one mp3 can't carry a tag (Dune 2021, 'Dub RUS'): a RuTracker donor's only track is Russian. Only one
        # the search found there (user, 2026-12-18): choose --torrent, season-donor and anibel donors go to review
        rus = [0]
    dub = [i for i in rus if re.search(r"dub|дубл", da[i]["title"] or "", re.I)]
    pick = dub[:1] if dub else rus if len(rus) == 1 else []
    eng = [i for i, s in enumerate(da) if s["language"] == "eng"]
    eng = eng[:1] if eng and "eng" not in j["audio"] else []
    if not pick:
        j["candidates"] = [{"file": files[0], "track": i, "label": da[i]["title"] or f"track {i}",
                            "args": ["--tracks", ",".join(map(str, [i] + eng)), "--langs", ",".join(["rus"] + ["eng"] * len(eng))]}
                           for i in rus]
        return None, f"{len(rus)} Russian tracks in {os.path.basename(files[0])}, none titled as the dub"
    tracks = pick + eng
    return (files[0], tracks, ["rus" if i in rus else da[i]["language"] for i in tracks]), None


SAMPLE_LEN = 60.0


def speech_minute(bp, aidx):
    """Start of a minute of the base's bel track with dialogue, for the dub clips: of 8 minutes over 15-75% of the
    runtime, the one whose 300-3400 Hz loudness (the centre channel of 5.1: dialogue lives there) moves most at the
    syllable rate (2-8 Hz) and is active longest. Music and effects swell slower; silence scores nothing."""
    base, duration, ch = bp["path"], bp["duration"], audio(bp)[aidx]["channels"]
    best = (-1.0, duration * 0.3)
    for i in range(8):
        t = duration * (0.15 + 0.6 * i / 7)
        mono = "pan=mono|c0=FC" if ch and ch >= 6 else "pan=mono|c0=0.5*c0+0.5*c1" if ch == 2 else "anull"
        x = np.frombuffer(run([FFMPEG, "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", base, "-t", f"{SAMPLE_LEN}",
                               "-map", f"0:a:{aidx}", "-af", f"{mono},highpass=f=300,lowpass=f=3400,aresample={SR}",
                               "-ac", "1", "-f", "f32le", "-"]), dtype=np.float32)
        x = x[: len(x) // HOP * HOP]
        if len(x) < SR * 10:
            continue
        db = 10 * np.log10((x.reshape(-1, HOP) ** 2).mean(axis=1) + 1e-10)  # 100 Hz
        active = float(np.mean(db > db.max() - 30))
        spec = np.abs(np.fft.rfft(db - db.mean()))
        hz = np.fft.rfftfreq(len(db), HOP / SR)
        syl = float(spec[(hz >= 2) & (hz <= 8)].sum() / (spec[(hz >= 0.3) & (hz <= 20)].sum() or 1))
        log(f"speech minute at {t:.0f}s: syllable share {syl:.2f}, active {active:.2f}")
        if syl * active > best[0]:
            best = (syl * active, t)
    return best[1]


def make_samples(j, base, bidx):
    """One SAMPLE_LEN mp3 per dub candidate, all at the same minute of the film, into out/<id>/samples/<n>.mp3 (664 media:
    langrepack-web plays them on the card). Candidates whose length is not the base's (BD menu sounds) are dropped."""
    bp = probe(base)
    d = os.path.join(out_folder(j["id"]), "samples")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o775)
    t = speech_minute(bp, bidx)
    keep = []
    for c in j.get("candidates") or []:
        cp = probe(c["file"])
        ratio = cp["duration"] / bp["duration"] if cp["duration"] else 1.0  # raw stream: no length, keep it
        if not 0.9 < ratio < 1.1:  # PAL is 0.96
            continue
        out = os.path.join(d, f"{len(keep) + 1}.mp3")
        try:
            run([FFMPEG, "-v", "error", "-nostdin", "-y", "-ss", f"{t * ratio:.3f}", "-i", c["file"], "-t", f"{SAMPLE_LEN}",
                 "-map", f"0:a:{c['track'] or 0}", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "128k", out])
            os.chmod(out, 0o664)
        except subprocess.CalledProcessError:
            out = None
        keep.append(dict(c, clip=out))
    j["candidates"], j["sample_at"] = keep, round(t, 1)
    return keep


def offer_samples(j, base, base_lang):
    """make_samples for a job going to review with dub candidates; a note for the review reason. Never fails the job."""
    if not j.get("candidates"):
        return ""
    try:
        aud = audio(apply_lang(probe(base), base_lang, j.get("lang_force", False), j.get("track_langs")))
        bidx = next((i for i, s in enumerate(aud) if s["language"] == "bel"), 0)
        keep = make_samples(j, base, bidx)
        return f" ({len(keep)} clips at {j['sample_at']:.0f}s to listen to)"
    except Exception:
        log(traceback.format_exc())
        j.pop("candidates", None)
        return " (clips failed: see the job log)"


def cmd_samples(a):
    """(Re)make the dub clips of a job in review because no Russian file or track is clearly the dub: the next tick does
    it, as user langrepack, who owns out/<id> (eugene and langrepack-web can't write there)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] != "review" or not j.get("donor") or j.get("bel_base") or j.get("choice") or j["donor"].get("anibel"):
        print("no such job in review with a donor to choose from", file=sys.stderr)
        return 2
    pick, _ = pick_donor(j)
    if pick or not j.get("candidates"):
        print("the donor has no dub candidates (one is clearly the dub, or none is Russian)", file=sys.stderr)
        return 2
    j.pop("candidates")  # unfiltered (BD menu sounds too): the tick sets them with the clips
    j["samples_wanted"] = True
    save(j, None, "dub clips requested")
    print(f"{j['id']}: clips on the next tick (15 min), in out/{j['id']}/samples")
    return 0


def requested_samples():
    for j in load_jobs():
        with guard(j):
            if j.pop("samples_wanted", None):
                if j["state"] == "review":
                    pick_donor(j)
                    save(j, None, "samples:" + offer_samples(j, j.get("remerge_base") or j["path"], j.get("lang")))
                else:
                    save(j, None, "clips no longer needed: left review")


def swap(j, out, st):
    j["base_stat"], j["out"] = {"ino": st.st_ino, "mtime": int(st.st_mtime)}, out
    r, err = arr("library.swap", "--old", j["path"], "--new", out, "--expect-inode", str(st.st_ino),
                 "--expect-mtime", str(int(st.st_mtime)), timeout=600)
    if err:
        return save(j, "review", f"swap error, check the library file: {err}")
    _, perr = arr("plex.scan", "--path", os.path.dirname(j["path"]))
    # the library name may change (.mp4 -> .mkv); the original stays a week under .replaced (`remerge` uses it)
    j["path"], j["kept_at"] = r["new"]["path"], r["old"]["keptAt"]
    j.pop("remerge_base", None)
    j["swapped"] = int(time.time())
    note = f"in library (inode {r['new']['inode']}), old kept at {r['old']['keptAt']}"
    save(j, "swapped", note + (f"; plex.scan failed: {perr}" if perr else ""))


def work_one(j):
    st = os.stat(j["path"])
    if st.st_mode & 0o777 != 0o664 or grp_name(st.st_gid) != "media":
        return save(j, "review", f"library file is {st.st_mode & 0o777:o} {grp_name(st.st_gid)}, swap needs 664 media")
    out_dir = out_folder(j["id"])
    out = os.path.join(out_dir, os.path.splitext(os.path.basename(j["path"]))[0] + ".mkv")
    if os.path.lexists(out):
        os.remove(out)  # a done job's old output is the library file's other link: never write into it
    if j["state"] == "retag":
        p = apply_lang(probe(j["path"]), j.get("lang"), j.get("lang_force", False), j.get("track_langs"))
        if not needs_retag(p) and not any(s.get("lang_set") for s in audio(p)):
            return save(j, "done", "order and flags already right")
        retag(p, out)
        lost = remux_loss(p, probe(out))
        if lost:
            return save(j, "review", f"retag not swapped, library unchanged: the new file {lost}")
        return swap(j, out, st)
    base, base_lang = j.get("remerge_base") or j["path"], j.get("lang")
    if j.get("bel_base"):
        base, base_lang = j["bel_base"]["files"][0], "bel"  # every baravik rip is Belarusian (untagged tracks too)
        pick, why = pick_library_rus(j, probe(base))
        if not pick:
            return save(j, "review", why)
    elif j.get("choice"):
        c = j.get("choice_tracks") or {}
        pick = (j["choice"], c.get("tracks", [0]), c.get("langs", ["rus"]))
    elif (j.get("donor") or {}).get("subs"):
        pick = (j["donor"]["files"][0], [], [])
    elif (j.get("donor") or {}).get("anibel"):
        da = audio(probe(j["donor"]["files"][0]))
        bel = [i for i, s in enumerate(da) if s["language"] == "bel"]
        if len(bel) != 1:
            return save(j, "review", f"anibel donor has {len(bel)} bel tracks, want 1")
        pick = (j["donor"]["files"][0], bel, ["bel"])
    else:
        pick, why = pick_donor(j)
        if not pick:
            return save(j, "review", why + offer_samples(j, base, base_lang))
    donor = pick[0]
    # .dtshd always: ffmpeg 9.0's dtshd demuxer keeps avio_skip()'s int64 in an int, so a STRMDATA chunk ending between
    # 2 and 4 GiB fails ffprobe ('Error number -N occurred'; Inception, found by an investigation agent); mkvmerge reads it
    if donor.lower().endswith(".dtshd") or probe(donor)["duration"] is None:
        # raw elementary audio (.dtshd, .mpa): no duration to compare; rewrap into Matroska first (disk only, seconds)
        donor = os.path.join(out_dir, "donor.mka")
        w = subprocess.run([MKVMERGE, "-q", "-o", donor, pick[0]], capture_output=True)
        log(f"rewrap {pick[0]} -> {donor}: exit {w.returncode}\n{w.stdout.decode(errors='replace')[-1000:]}")
        if w.returncode > 1:  # 1 = warnings only (e.g. skipped invalid frames); the sync check judges the result
            return save(j, "review", f"rewrap of {os.path.basename(pick[0])} failed (mkvmerge exit {w.returncode})")
    bel = bool(j.get("bel_base"))
    a = argparse.Namespace(base=base, donor=donor, out=out_dir, name=os.path.basename(out),
                           base_ref=(j.get("choice_tracks") or {}).get("base_ref") if j.get("choice") else None,
                           donor_ref=(j.get("choice_tracks") or {}).get("ref") if j.get("choice") else None,
                           donor_tracks=",".join(map(str, pick[1])), donor_langs=",".join(pick[2]),
                           window=30 if "episode" in j else 60, dry_run=False, base_lang=base_lang,
                           base_lang_force=False if bel else j.get("lang_force", False),
                           base_track_langs=None if bel else j.get("track_langs"), loose=j.get("loose", False), force=j.get("force"),
                           subs_only=bool((j.get("donor") or {}).get("subs")))
    j["base_stat"], j["out"] = {"ino": st.st_ino, "mtime": int(st.st_mtime)}, out
    save(j, "merging", f"merge {os.path.basename(pick[0])} tracks {a.donor_tracks}")
    rc = merge_unlocked(a)
    # the job file may have changed meanwhile (priority, investigation, question, alt): carry on from it
    (fresh,) = load_jobs([j["id"]])
    j.clear()
    j.update(fresh)
    if donor != pick[0]:
        os.remove(donor)
    j["merges"] = j.get("merges", []) + [{"donor": pick[0], "exit": rc, "t": int(time.time())}]
    if rc == 0:
        save(j, "verified", "merged and verified")
        return swap(j, out, st)
    if rc == 3 and bel:
        return save(j, "review", "baravik base and library file don't sync (different cut?); base kept seeding")
    if rc == 3 and j["donor"].get("anibel"):
        return save(j, "review", "anibel dub doesn't sync with the library file (different cut?)")
    if rc == 3:
        return drop_donor(j, "no confident sync with this donor")
    if rc == 5 and sum(m["exit"] == 5 for m in j["merges"]) < MAX_CRASHES:
        return save(j, "ready", "merge crashed, will retry (see repack/logs)")
    save(j, "review", f"merge exit {rc} (different cut or verify failed; see repack/logs)")


def grp_name(gid):
    import grp
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def cmd_work(a):
    if not take_merge_lock():
        print("another langrepack run is merging; try again later", file=sys.stderr)
        return 75
    for j in load_jobs(a.ids):
        j = (load_jobs([j["id"]]) or [j])[0]  # a merge before this one ran without the queue lock
        if j["state"] in ("ready", "retag"):
            log_job = j["id"]
            try:
                work_one(j)
            except Exception as e:
                save(j, "review", f"crash in work: {type(e).__name__}: {e}"[:300])
                print(f"{log_job}: crash\n{traceback.format_exc()}", file=sys.stderr)
    return cmd_status(a)


def cmd_choose(a):
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] != "review" or not j.get("donor"):
        print("no such job in review with a donor", file=sys.stderr)
        return 2
    if a.torrent is not None:
        # a file of another repack torrent (Avatar finale: one joined file in a 1080p pack; its own donor, the S01
        # season pack, stays for the other episodes); complete files only: never a merge on a partial file
        r, err = arr("transmission.files", "--id", str(a.torrent))
        repack = os.path.dirname(OUT_DIR)
        if err or os.path.commonpath([os.path.realpath(r["downloadDir"]), repack]) != repack:
            print(f"torrent {a.torrent}: not a repack torrent ({err or r['downloadDir']})", file=sys.stderr)
            return 2
        allowed = [os.path.join(r["downloadDir"], f["name"]) for f in r["files"] if f["bytesCompleted"] == f["length"]]
    else:
        # an episode may take another file of its season pack: the pack's numbering can differ from the library's
        # (Pettson: the bel base skips 'Цирк', so base E09 is the pack's 10)
        sd = (load_jobs(["donors/" + j["donor_key"]]) or [None])[0] if j.get("donor_key") else None
        allowed = j["donor"].get("files", []) + [f for f in ((sd or {}).get("donor") or {}).get("files", []) if os.path.exists(f)]
        if a.file not in allowed and j["donor"].get("torrent"):
            # another file of the same torrent (a trilogy pack where pick_files took the wrong film), once complete:
            # never a merge on a partial file
            r, _ = arr("transmission.files", "--id", str(j["donor"]["torrent"]))
            allowed += [os.path.join(r["downloadDir"], f["name"]) for f in (r or {}).get("files", []) if f["bytesCompleted"] == f["length"]]
    if a.file not in allowed:
        print("file is not one of the donor's (complete) files:\n" + "\n".join(allowed), file=sys.stderr)
        return 2
    tracks = [int(x) for x in a.tracks.split(",")] if a.tracks else [0]
    langs = a.langs.split(",") if a.langs else ["rus"] * len(tracks)
    if len(langs) != len(tracks):
        print("--langs needs one language per --tracks entry", file=sys.stderr)
        return 2
    if a.torrent is not None:
        # this torrent is the job's donor now (cleanup removes it after the swap unless other jobs use it); the old
        # one is not removed here
        j["donor"] = {"title": r["name"], "torrent": r["id"], "name": r["name"], "added": int(time.time()),
                      "selected": [os.path.relpath(a.file, r["downloadDir"])], "downloadDir": r["downloadDir"], "files": [a.file]}
        j.pop("donor_key", None)
    j["choice"] = a.file
    j["choice_tracks"] = {"tracks": tracks, "langs": langs, "ref": a.ref, "base_ref": a.base_ref}
    note = f"chosen by hand: {os.path.basename(a.file)} tracks {tracks} {langs}"
    note += f" from torrent {a.torrent}" if a.torrent is not None else ""
    note += f", sync on track {a.ref}" if a.ref is not None else ""
    note += f" vs base track {a.base_ref}" if a.base_ref is not None else ""
    save(j, "ready", note)
    return 0


ANIBEL_STAGING = os.environ.get("LANGREPACK_ANIBEL", "/srv/media/Transmission/repack/anibel")


def cmd_bel_donor(a):
    """One-off: a Belarusian dub fetched by `anibel fetch` (bel + the original audio, which the sync check uses) as donor.
    Or an `anibel fetch --subs` file (bel subtitles + the original audio): only its subtitles are added, synced on that
    audio, and the job then goes back to the state it was in (a rus_only film still waits for a Belarusian dub)."""
    (j,) = load_jobs([a.id]) or [None]
    f = os.path.realpath(a.file)
    if os.path.commonpath([f, os.path.realpath(ANIBEL_STAGING)]) != os.path.realpath(ANIBEL_STAGING) or not os.path.isfile(f):
        print(f"file must be an `anibel fetch` output under {ANIBEL_STAGING}", file=sys.stderr)
        return 2
    dp = probe(f)
    subs = not any(s["language"] == "bel" for s in audio(dp))
    if subs and not any(s["type"] == "subtitle" and s["language"] == "bel" for s in dp["streams"]):
        print("file has neither bel audio nor bel subtitles", file=sys.stderr)
        return 2
    if not j or j["state"] not in ("rus_only", "need_rus", "review") or (not subs and "bel" in (j.get("audio") or [])):
        print("no such job " + ("in rus_only, need_rus or review" if subs else "without bel audio (rus_only, need_rus or review)"),
              file=sys.stderr)
        return 2
    if subs and any(s["type"] == "subtitle" and s["language"] == "bel" for s in probe(j["path"])["streams"]):
        print("the library file has bel subtitles already", file=sys.stderr)
        return 2
    if (j.get("donor") or {}).get("torrent"):
        print("job has a donor torrent: requeue or drop it first", file=sys.stderr)
        return 2
    j.pop("choice", None)
    j["donor"], j["merges"] = {"anibel": True, "name": os.path.basename(f), "files": [f]}, []
    if subs:
        j["donor"].update(subs=True, then=j["state"])
    save(j, "ready", f"anibel bel {'subtitles' if subs else 'dub'} as donor: {os.path.basename(f)}")
    return 0


def cmd_priority(a):
    """Set the queue priority of every job whose id starts with a.id (one film, or later a series/season)."""
    jobs = load_jobs()
    hit = [j for j in jobs if j["id"].startswith(a.id)]
    if not hit:
        print("no job id starts with that", file=sys.stderr)
        return 2
    n = a.n
    if n is None:  # "next": above every other job
        n = max([j.get("priority", 0) for j in jobs if j not in hit] + [0]) + 1
    if n < 0:
        print("priority must be >= 0 (0 clears it)", file=sys.stderr)
        return 2
    for j in hit:
        if n:
            j["priority"] = n
        else:
            j.pop("priority", None)
        save(j, None, f"priority {n}" if n else "priority cleared")
        print(f"{j['id']}: priority {n}")
    return 0


def cmd_exempt(a):
    """The exceptions list: jobs in state 'exempt' are never searched or merged (e.g. a Belarusian film with no Russian dub)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j:
        print("no such job", file=sys.stderr)
        return 2
    if j["state"] in ("donor_download", "ready", "merging", "verified", "swapped"):
        print(f"job is {j['state']}: let it finish or fail first", file=sys.stderr)
        return 2
    save(j, "exempt", a.why)
    return 0


def cmd_unexempt(a):
    """Take a job off the exceptions list: back to the state it had before it was exempted."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] != "exempt":
        print("no such exempt job", file=sys.stderr)
        return 2
    prev = next((h["state"] for h in reversed(j["history"]) if h["state"] != "exempt"), None)
    if not prev:
        print("job was exempt from the start: nothing to go back to (re-enqueue it)", file=sys.stderr)
        return 2
    save(j, prev, f"unexempted{': ' + a.why if a.why else ''}")
    print(f"{j['id']}: {prev}")
    return 0


def cmd_nudge(a):
    """Ask the next tick to stop+start+reannounce this job's donor torrent (the timer has the arr-tools access)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] != "donor_download" or not j.get("donor"):
        print("no such job downloading a donor", file=sys.stderr)
        return 2
    j["donor"]["nudge_now"] = True
    save(j, None, "nudge requested: the next tick nudges the donor torrent")
    return 0


def cmd_investigating(a):
    """Mark a job as under investigation by an agent in terminal tN (no state change), or clear the mark."""
    (j,) = load_jobs([a.id]) or [None]
    if not j:
        print("no such job", file=sys.stderr)
        return 2
    if a.clear:
        j.pop("investigation", None)
        j.pop("investigate_request", None)
        j.pop("question", None)
        save(j, None, f"investigation ended{': ' + a.note if a.note else ''}")
    elif a.terminal:
        j.pop("investigate_request", None)
        j["investigation"] = {"terminal": a.terminal, "started": int(time.time())}
        save(j, None, f"investigation started in {a.terminal}{': ' + a.note if a.note else ''}")
    elif a.request:  # the web page asks; eugene's langrepack-investigate --pending (a path unit) starts it
        if j.get("investigation") or j.get("investigate_request"):
            print("already investigating or requested", file=sys.stderr)
            return 2
        j["investigate_request"] = {"t": int(time.time()), "note": a.note or ""}
        save(j, None, f"investigation requested{': ' + a.note if a.note else ''}")
    else:
        print("pass --terminal tN, --request or --clear", file=sys.stderr)
        return 2
    return 0


def cmd_ask(a):
    """A question for the user on the card (the investigating agent asks; the web page answers; eugene's
    langrepack-investigate --pending forwards the answer to the agent's terminal and clears it)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j:
        print("no such job", file=sys.stderr)
        return 2
    q = j.get("question")
    if a.clear:
        if not q:
            print("no question", file=sys.stderr)
            return 2
        j.pop("question")
        save(j, None, f"question closed{': ' + a.text if a.text else ''}")
    elif a.answer:  # free text is allowed on purpose (options are shortcuts); it is typed into a terminal: one plain line
        text = " ".join("".join(c if c.isprintable() else " " for c in a.text or "").split())[:500]
        if not q or q.get("answer") or not text:
            print("no open question, already answered, or no answer text", file=sys.stderr)
            return 2
        q["answer"] = {"text": text, "t": int(time.time())}
        save(j, None, f"answered: {text}")
    else:
        if not j.get("investigation") or not a.text:
            print("ask needs an investigation on the job (langrepack investigating --terminal) and a question", file=sys.stderr)
            return 2
        j["question"] = {"q": a.text, "options": a.option or [], "t": int(time.time()), "terminal": j["investigation"]["terminal"]}
        save(j, None, f"question: {a.text}")
    return 0


def cmd_remerge(a):
    """A done job merged again from its original (kept a week under .replaced), e.g. after a sync fix; the timer
    merges, verifies and swaps it in place of the current library file as usual."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] != "done":
        print("no such done job", file=sys.stderr)
        return 2
    base = a.base or j.get("kept_at")
    replaced = os.path.join(os.path.dirname(OUT_DIR), ".replaced")
    if not base or not os.path.isfile(base) or not os.path.realpath(base).startswith(replaced + "/"):
        print(f"original not found under {replaced} (pass --base)", file=sys.stderr)
        return 2
    files = (j.get("donor") or {}).get("files") or []
    if a.hold and j.get("donor") and not j.get("bel_base"):
        # another donor file next (Avatar S01: split sync with a 1080p pack, the old pack gone): `choose`, which
        # takes it to ready
        j["remerge_base"], j["merges"] = base, []
        save(j, "review", f"remerge from {os.path.basename(base)} on hold, choose the donor: {a.why}")
        return 0
    if j.get("bel_base") or not files or not all(os.path.exists(f) for f in files + ([j["choice"]] if j.get("choice") else [])):
        print("remerge needs the donor's files on disk (and no baravik base)", file=sys.stderr)
        return 2
    if not os.path.exists(j["path"]):  # swapped before the job tracked the new name
        mkv = os.path.splitext(j["path"])[0] + ".mkv"
        if not os.path.exists(mkv):
            print(f"library file not found: {j['path']}", file=sys.stderr)
            return 2
        j["path"] = mkv
    j["remerge_base"], j["merges"] = base, []
    save(j, "ready", f"remerge from {os.path.basename(base)}: {a.why}")
    return 0


def cmd_requeue(a):
    """Send a job in review back into the queue after a fix: need_rus (next donor), ready (merge again) or retag.
    need_rus also drops a donor still downloading (a dead torrent: no metadata for hours)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or not (j["state"] == "review" or (j["state"] in ("donor_download", "ready") and a.state == "need_rus")):
        print("no such job in review (or donor_download/ready, for need_rus)", file=sys.stderr)
        return 2
    if a.state == "need_rus" and not j.get("donor_key") and os.path.exists(j["path"]):
        # the library file may have been replaced (LOTR: anibel's 1080p bel+eng in place of a rus release)
        j["audio"] = [s["language"] for s in audio(apply_lang(probe(j["path"]), j.get("lang"), j.get("lang_force", False), j.get("track_langs")))]
    if a.loose:
        j["loose"] = True  # need_rus: the next donor's merge too (Alien: the user accepts the Goskino VO's ~40 ms)
    if a.state == "need_rus":
        j.pop("choice", None)
        for u in a.untry or []:  # a donor that never really got tested (lost to a bug): search may take it again
            j["tried"] = [t for t in j.get("tried", []) if u not in t]
        if j.get("donor"):
            return drop_donor(j, f"requeued: {a.why}")  # removes the donor torrent, so it doesn't sit seeding
        save(j, "need_rus", f"requeued: {a.why}")
    elif a.state == "ready":
        files = (j.get("donor") or {}).get("files") or []
        if not files or not all(os.path.exists(f) for f in files):
            print("ready needs the donor's files on disk: " + (", ".join(f for f in files if not os.path.exists(f)) or "none recorded"), file=sys.stderr)
            return 2
        j["merges"] = []  # the crash-retry counter starts fresh
        if a.force_offset is not None:
            j["force"] = {"offset": a.force_offset, "stretch": a.stretch}
            if a.split:
                t, b = a.split.split(":")
                j["force"]["split"] = {"t": float(t), "offset": float(b)}
        save(j, "ready", f"requeued{' (loose sync accepted)' if a.loose else ''}"
             f"{f' (forced offset {a.force_offset:+.3f}s, stretch {a.stretch})' if a.force_offset is not None else ''}: {a.why}")
    else:  # retag
        if j.get("donor"):
            print("job has a donor: requeue it as ready or need_rus", file=sys.stderr)
            return 2
        save(j, "retag", f"requeued: {a.why}")
    return 0


def cmd_season_donor(a):
    """A season pack picked by hand (Avatar S02/S03: the search only found the 2024 remake's packs): torrent N, already
    in Transmission under repack/, becomes the season's donor; the next tick maps and selects its files as usual."""
    sd = next((x for x in load_season_donors() if x["id"] == f"donors/{a.key}"), None)
    if not sd or sd["state"] not in ("need_rus", "review"):
        print(f"no season donor donors/{a.key} in need_rus or review (drop-season first if it has a pack)", file=sys.stderr)
        return 2
    r, err = arr("transmission.list")
    t = next((x for x in r or [] if x["id"] == a.torrent), None)
    if err or not t or "repack" not in (t.get("downloadDir") or ""):
        print(f"torrent {a.torrent}: not a repack torrent ({err or (t or {}).get('downloadDir', 'not found')})", file=sys.stderr)
        return 2
    sd["donor"] = {"title": t["name"], "score": None, "flags": ["by hand"], "torrent": t["id"], "name": t["name"],
                   "added": int(time.time()), "selected": None}
    sd["tried"].append(t["name"])
    save(sd, "donor_download", f"season pack by hand: torrent {t['id']} {t['name']}: {a.why}")
    print(f"{sd['id']}: donor_download from torrent {t['id']}")
    return 0


def cmd_drop_season(a):
    """A wrong season pack (another show, a sequel): remove its torrent; the season searches again (tried kept) and
    its episodes in review or ready go back to need_rus. Episodes already merged from it are left alone."""
    sd = next((x for x in load_season_donors() if x["id"] == f"donors/{a.key}"), None)
    if not sd or not sd.get("donor") or sd["state"] not in ("ready", "review", "donor_download"):
        print(f"no season donor donors/{a.key} with a pack", file=sys.stderr)
        return 2
    if any(j.get("donor_key") == a.key and j["state"] == "merging" for j in load_jobs()):
        print("an episode is merging from this pack (without the queue lock): let it finish first", file=sys.stderr)
        return 2
    if any(o.get("donor_key") != a.key for o in donor_users(sd["donor"], sd["id"])):  # its own episodes don't hold it
        print("other jobs use this torrent (a shared pack): it stays; nothing changed", file=sys.stderr)
        return 2
    t, err = find_torrent(sd["donor"])
    if t and not err:
        _, err = arr("transmission.remove", "--id", str(t["id"]))
    if err:
        print(f"torrent not removed, nothing changed: {err}", file=sys.stderr)
        return 1
    name = sd["donor"].get("name") or sd["donor"]["title"]
    sd["donor"] = None
    save(sd, "need_rus", f"pack dropped: {a.why}; " + (f"removed torrent {t['id']}" if t else "torrent already gone"))
    n = 0
    for j in load_jobs():
        if j.get("donor_key") == a.key and j["state"] in ("review", "ready"):
            j.pop("donor_key", None)
            j.pop("choice", None)
            j["donor"] = None
            save(j, "need_rus", f"season pack {name} dropped: {a.why}")
            n += 1
    print(f"{a.key}: pack removed, {n} episodes back to need_rus")
    return 0


# --- series (slice 5b): one job per episode; season-pack donors come in 5c, so episode jobs wait in need_rus.

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts")
# Sonarr's multi-episode names: S03E18-E21, S01E01E02
MULTI_EP = re.compile(r"[Ss]\d{1,2}[Ee]\d{1,3}(?:-?[Ee]\d{1,3})+")
NOISE = re.compile(r"\[[^\]]*\]|\((?:19|20)\d\d\)|\b(?:19|20)\d\d\b|\b\d{3,4}[pi]\b|\b[xh]\.?26[45]\b|\bHEVC\b|"
                   r"\b(?:AAC|AC3|DTS|DDP?)\d?(?:\.\d)?\b|\b\d\.\d\b|\b(?:10|8)bit\b", re.I)


def parse_episode(name):
    """(season or None, episode) from a file name, or (None, None). SxxEyy, Sxx_Eyy, SxxYY, NxNN, N-NN, then a leading
    or ' - NN' number (season from the folder or the pack). Resolution, years, codecs and [tags] are ignored."""
    stem = os.path.splitext(os.path.basename(name))[0]
    for rx in (r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})(?!\d)", r"\b(\d{1,2})x(\d{2,3})\b", r"\bS(\d{2})(\d{2})\b"):
        m = re.search(rx, stem)
        if m:
            return int(m.group(1)), int(m.group(2))
    clean = NOISE.sub(" ", stem)
    m = re.match(r"\s*(\d{1,2})-(\d{2})\b", clean)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.match(r"\s*(\d{1,3})(?!\d)", clean) or re.search(r"(?:\s-\s|[Ee]p?\.?\s?|_)(\d{1,3})(?!\d)", clean)
    # all-bracket names: '[DBD-Raws][BLEACH][001][1080P]...' (NOISE took the number with the tags)
    m = m or re.search(r"\[(\d{1,3})(?:v\d)?\]", stem)
    return (None, int(m.group(1))) if m else (None, None)


def folder_season(path):
    m = re.search(r"(?:Season|Сезон|Сэзон|S)[ ._]?(\d{1,2})\b", os.path.basename(os.path.dirname(path)), re.I)
    return int(m.group(1)) if m else None


def map_season(files, season, episodes, video=False):
    """Season-pack file names -> {episode: file} for one season. (mapping, problems); usable only without problems.
    video: map the video files only (a baravik pack that becomes the base)."""
    got, dup, problems = {}, set(), []
    aud = [] if video else [f for f in files if f.lower().endswith(AUDIO_EXT) and not re.search(r"\b(UA|UKR)\b|укр", f, re.I)]
    for f in aud or files:  # a pack with separate audio: map those (as pick_files does for films)
        if not f.lower().endswith(VIDEO_EXT if video else AUDIO_EXT + VIDEO_EXT) or re.search(r"(^|/)sample", f, re.I):
            continue
        s_, e = parse_episode(f)
        if e is None or (s_ is not None and s_ != season):
            continue
        if e in got:
            dup.add(e)
        got[e] = f
    for e in sorted(dup):
        problems.append(f"E{e:02d}: several files")
    missing = [e for e in episodes if e not in got]
    if missing:
        problems.append("missing " + ",".join(f"E{e:02d}" for e in missing))
    return {e: got[e] for e in episodes if e in got and e not in dup}, problems


def cmd_enqueue_series(a):
    root = os.path.realpath(a.dir)
    title, year = guess_title(os.path.join(root, "x"))
    title, year = a.title or title or os.path.basename(root), a.year or year
    series = slug(title, 60)
    eps, skipped = {}, []
    for dp, _, fs in os.walk(root):
        for f in sorted(fs):
            path = os.path.join(dp, f)
            if not f.lower().endswith(VIDEO_EXT):
                continue
            s_, e = parse_episode(f)
            s_ = s_ or folder_season(path) or 1
            if MULTI_EP.search(f):
                # one file, several episodes: no single episode of a donor pack syncs with it
                skipped.append(f"{os.path.relpath(path, root)}: multi-episode file, not supported")
                continue
            if e is None:
                skipped.append(f"{os.path.relpath(path, root)}: no episode number")
            elif (s_, e) in eps:
                skipped.append(f"{os.path.relpath(path, root)}: S{s_:02d}E{e:02d} again (kept {os.path.basename(eps[(s_, e)])})")
            else:
                eps[(s_, e)] = path
    made = {}
    for (s_, e), path in sorted(eps.items()):
        jid = f"{series}.S{s_:02d}E{e:03d}"
        old = load_jobs([jid])
        if old and not (old[0]["state"] == "confirm_lang" and (a.lang or a.track_langs)):
            skipped.append(f"{jid}: job exists")
            continue
        p = probe(path)
        n_audio = len(audio(p))
        force = a.force_lang and n_audio == 1
        tls = a.track_langs.split(",") if a.track_langs else None
        p = apply_lang(p, a.lang, force, tls)
        j = {"id": jid, "path": path, "title": title, "alt": a.alt or [], "year": year, "created": int(time.time()),
             "series": title, "series_dir": root, "season": s_, "episode": e,
             "audio": [x["language"] for x in audio(p)], "tried": [], "donor": None, "lang": a.lang, "lang_force": force,
             "track_langs": tls}
        if old:  # a confirm_lang job, now with the user's languages: keep its history
            j["history"], j["created"] = old[0]["history"], old[0]["created"]
        if a.force_lang and not force:
            save(j, "confirm_lang", f"--force-lang needs exactly one audio track, found {n_audio}")
        elif tls and n_audio != len(tls):
            save(j, "confirm_lang", f"--track-langs gives {len(tls)} languages, the file has {n_audio} audio tracks")
        else:
            save(j, classify(p), "enqueued (series)")
        made[j["state"]] = made.get(j["state"], 0) + 1
    print(f"{title} ({year}): {sum(made.values())} episode jobs " + ", ".join(f"{n} {st}" for st, n in sorted(made.items())))
    for x in skipped:
        print("  skipped " + x)
    return 0


def cmd_forget(a):
    """A job whose library file is gone for good (Avatar: joined files split into one per episode, a mislabelled
    episode renamed by Sonarr) goes to jobs/retired/, history and all; `enqueue-series` then adds the new files under
    the same ids. One with work in flight (a donor downloading, a merge, a swap to finish) is refused."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or "/" in a.id:
        print("no such job", file=sys.stderr)
        return 2
    if j["state"] in ("donor_download", "ready", "retag", "merging", "swapped"):
        print(f"{a.id} is {j['state']}: let it finish, or requeue/drop it first", file=sys.stderr)
        return 2
    save(j, None, f"forgotten: {a.why}")
    d = os.path.join(JOBS, "retired")
    os.makedirs(d, exist_ok=True)
    with pinned(JOBS) as src, pinned(d) as dst:
        os.replace(os.path.join(src, a.id + ".json"), os.path.join(dst, f"{a.id}.{j['updated']}.json"))
    print(f"{a.id}: retired ({j['state']}) to {d}")
    return 0


def cmd_map(a):
    """Dry run for 5c: which donor file would serve which episode of a season (files from a torrent or a list)."""
    jobs = [j for j in load_jobs() if j.get("series", "").lower().startswith(a.series.lower()) and j.get("season") == a.season]
    if not jobs:
        print("no episode jobs for that series and season", file=sys.stderr)
        return 2
    if a.torrent is not None:
        r, err = arr("transmission.files", "--id", str(a.torrent))
        if err:
            print(err, file=sys.stderr)
            return 1
        files = [f["name"] for f in r.get("files") or []]
    else:
        with open(a.files, encoding="utf-8") as f:
            files = [x.strip() for x in f if x.strip()]
    eps = sorted(j["episode"] for j in jobs)
    m, problems = map_season(files, a.season, eps)
    for e in eps:
        print(f"S{a.season:02d}E{e:02d}  {m.get(e, '-')}")
    print("OK: every episode has one file" if not problems else "NOT USABLE: " + "; ".join(problems))
    return 0 if not problems else 3


# --- belarusian later (slice 5d): rus_only titles are searched on baravik weekly; a hit becomes the new base and the
# library file is the Russian donor (design 3.9). Films here; seasons in the next commit.

BASE_SEED_DAYS = 90  # user rule (2026-12-25): baravik torrents seed 90 days


def bel_hits(j, season=None):
    """Baravik releases for a rus_only film (or one season of a series), best first: title named, alive; films
    within 1 year, seasons by pack_fits."""
    res, errs, names = [], [], [j["title"]] + j.get("alt", [])
    for t in names:
        q = t if season else f"{t} {j['year'] or ''}".strip()
        r, err = arr("prowlarr.search", "--query", q, "--indexer", INDEXERS["base"])
        if err:
            errs.append(err)
            continue
        for c in r:
            if season and not pack_fits(c["title"], names, season, strict=True):
                continue
            if not any(norm(n) in norm(c["title"]) for n in names):
                continue
            sc, flags = score("base", c, None if season else j["year"])
            if sc is not None and "dead" not in flags and "cut" not in flags and all(c["title"] != x["title"] for x in res):
                res.append({"title": c["title"], "handle": c["handle"], "score": round(sc, 1), "size": c.get("size")})
    return sorted(res, key=lambda x: -x["score"]), errs


def recheck_bel():
    """Weekly (langrepack-recheck.timer): every rus_only film and season gets a baravik search; hits -> bel_found."""
    found, failed = 0, 0
    for j in ordered(load_jobs()):
        if j["state"] != "rus_only" or j.get("episode") is not None:
            continue
        hits, errs = bel_hits(j)
        hits = [h for h in hits if h["title"] not in j.get("base_tried", [])]
        if errs and not hits:
            failed += 1
            continue
        j["rechecked"] = int(time.time())
        if hits:
            j["bel_hits"] = hits
            save(j, "bel_found", f"baravik has it: {hits[0]['title'][:90]}")
            found += 1
    groups, have = {}, {sd["id"].split("/", 1)[1]: sd for sd in load_season_donors("bases")}
    for j in ordered(load_jobs()):
        if j["state"] == "rus_only" and j.get("episode") is not None:
            groups.setdefault(season_key(j), []).append(j)
    for key, eps in groups.items():
        sd = have.get(key)
        if sd and sd["state"] in ("base_download", "ready"):
            continue
        e0 = eps[0]
        sd = sd or {"id": f"bases/{key}", "title": e0["title"], "alt": e0.get("alt", []), "year": e0.get("year"),
                    "season": e0["season"], "base_tried": [], "created": int(time.time())}
        hits, errs = bel_hits(sd, sd["season"])
        hits = [h for h in hits if h["title"] not in sd.get("base_tried", [])]
        if errs and not hits:
            failed += 1
            continue
        if hits:
            sd["eps"], sd["bel_hits"] = sorted(j["episode"] for j in eps), hits
            save(sd, "bel_found", f"baravik has season {sd['season']}: {hits[0]['title'][:80]}")
            found += 1
    print(f"recheck-bel: {found} found, {failed} searches failed")
    return 1 if failed else 0


def base_season_ready(sd):
    """Baravik season pack complete: each rus_only episode it maps gets its file as the base and goes to ready."""
    d, key, n = sd["bel_base"], sd["id"].split("/", 1)[1], 0
    d["done"] = int(time.time())
    for j in load_jobs():
        if j.get("episode") is not None and season_key(j) == key and j["state"] == "rus_only" and str(j["episode"]) in d["map"]:
            j["base_key"] = key
            j["bel_base"] = {k: d[k] for k in ("title", "torrent", "name", "added", "done")}
            j["bel_base"]["files"] = [os.path.join(d["downloadDir"], d["map"][str(j["episode"])])]
            save(j, "ready", f"baravik season pack complete: {os.path.basename(j['bel_base']['files'][0])}")
            n += 1
    return save(sd, "ready", f"baravik pack complete: {n} episodes ready")


def next_base(j):
    """bel_found: add the best untried baravik release; it downloads in full (it becomes the base)."""
    tried = j.setdefault("base_tried", [])
    hit = next((h for h in j.get("bel_hits", []) if h["title"] not in tried), None)
    if not hit:
        return save(j, "rus_only", f"no usable baravik release left (tried {len(tried)}); next weekly re-check")
    added, err = arr("transmission.add", "--release", hit["handle"])
    if err and "expired release handle" in err:  # they live 24 h: only a new search gives another
        return save(j, "rus_only", "the search result expired before it was added; next weekly re-check")
    if err:
        return save(j, None, f"add failed, retry next step: {err}")
    tried.append(hit["title"])
    j["bel_base"] = {"title": hit["title"], "score": hit["score"], "torrent": added["id"], "name": added.get("name"),
                     "added": int(time.time()), "selected": None}
    save(j, "base_download", f"added baravik torrent {added['id']}")


def pick_library_rus(j, base_p):
    """The Russian (and English, if the baravik rip lacks it) tracks of the current library file, which is the donor now.
    One rus track: the default-flagged one, else the first (the one the family has been watching)."""
    lp = apply_lang(probe(j["path"]), j.get("lang"), j.get("lang_force", False), j.get("track_langs"))
    la = audio(lp)
    rus = [i for i, x in enumerate(la) if x["language"] == "rus"]
    if not rus:
        return None, "library file has no Russian track any more"
    pick = [next((i for i in rus if la[i]["default"]), rus[0])]
    eng = [i for i, x in enumerate(la) if x["language"] == "eng"]
    if eng and not any(x["language"] == "eng" for x in audio(base_p)):
        pick.append(eng[0])
    return (j["path"], pick, [la[i]["language"] for i in pick]), None


def cmd_alt(a):
    """Another search title for a job (e.g. the English title of a Russian-named film: baravik lists English titles)."""
    (j,) = load_jobs([a.id]) or [None]
    if not j:
        print("no such job", file=sys.stderr)
        return 2
    if a.title not in j.setdefault("alt", []):
        j["alt"].append(a.title)
    save(j, None, f"search title added: {a.title}")
    return 0


def cmd_track_langs(a):
    """Languages of the library file's untagged audio tracks, by position (the Avatar finale: --lang bel made its untagged
    English track bel, so the sync had no eng/eng pair and took the donor's Kazakh). Re-reads the file's audio with them."""
    (j,) = load_jobs([a.id]) or [None]
    if not j or j["state"] not in ("review", "need_rus", "confirm_lang", "ready"):
        print("no such job in review, need_rus, confirm_lang or ready", file=sys.stderr)
        return 2
    j["track_langs"] = a.langs.split(",")
    j["audio"] = [s["language"] for s in audio(apply_lang(probe(j["path"]), j.get("lang"), j.get("lang_force", False), j["track_langs"]))]
    save(j, None, f"track languages {a.langs}: audio now {','.join(j['audio'])}")
    print(f"{j['id']}: audio {','.join(j['audio'])}")
    return 0


def cmd_recheck_bel(a):
    return recheck_bel()


# --- tick (slice 4c): what the timer runs. step always (no CPU), cleanup, work only inside the window.
# User rule (2026-12-08): only baravik torrents seed (BASE_SEED_DAYS); donors go once the film is repacked.


OVERRIDE = os.path.join(JOBS, ".override")  # epoch seconds: CPU work allowed outside the window until then


def override_until():
    try:
        with open(OVERRIDE) as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return 0


def in_window(window):
    return window == "always" or 9 <= time.localtime().tm_hour < 20 or time.time() < override_until()


def cmd_override(a):
    """One-off: the room is free, so let the timer merge outside the window for a few hours (0 = cancel)."""
    if a.hours <= 0:
        if os.path.exists(OVERRIDE):
            os.remove(OVERRIDE)
        print("override off: merges only 09:00-20:00")
        return 0
    until = time.time() + a.hours * 3600
    write_file(OVERRIDE, str(int(until)))
    print(f"override on until {time.strftime('%a %H:%M', time.localtime(until))}: the timer merges outside the window until then")


def cleanup():
    jobs = load_jobs()
    for j in jobs:
        with guard(j):
            if j["state"] == "swapped" and j.get("bel_base"):
                save(j, "done", f"repacked on the baravik base; its torrent seeds {BASE_SEED_DAYS} days")
            b = j.get("bel_base") or {}
            if j.get("base_key"):
                continue  # an episode: its baravik season pack is removed with the season (below)
            if j["state"] == "done" and b.get("done") and not b.get("removed") and time.time() - b["done"] > BASE_SEED_DAYS * 86400:
                t, err = find_torrent(b)
                if t and not err:
                    _, err = arr("transmission.remove", "--id", str(t["id"]))
                if err:
                    print(f"{j['id']}: baravik base not removed, retry next tick: {err}", file=sys.stderr)
                else:
                    b["removed"] = int(time.time())
                    save(j, None, f"baravik base seeded {BASE_SEED_DAYS} days; torrent removed")
    for sd in load_season_donors("bases"):
        with guard(sd):
            key, b = sd["id"].split("/", 1)[1], sd.get("bel_base") or {}
            eps = [j for j in load_jobs() if j.get("base_key") == key]
            if sd["state"] == "ready" and eps and all(j["state"] in ("done", "exempt", "abandoned") for j in eps) \
                    and time.time() - b.get("done", time.time()) > BASE_SEED_DAYS * 86400:
                t, err = find_torrent(b)
                if t and not err:
                    _, err = arr("transmission.remove", "--id", str(t["id"]))
                if err:
                    print(f"{sd['id']}: baravik pack not removed, retry next tick: {err}", file=sys.stderr)
                else:
                    save(sd, "done", f"season done, seeded {BASE_SEED_DAYS} days; baravik torrent removed")
    for j in jobs:
        with guard(j):
            if j["state"] == "swapped" and j.get("donor_key"):
                save(j, "done", "repacked; the season donor stays until every episode is done")
    for sd in load_season_donors():
        with guard(sd):
            key = sd["id"].split("/", 1)[1]
            eps = [j for j in load_jobs() if j.get("donor_key") == key]
            if sd["state"] == "ready" and eps and all(j["state"] in ("done", "exempt", "abandoned") for j in eps):
                if donor_users(sd["donor"], sd["id"]):
                    save(sd, "done", f"season done ({len(eps)} episodes); pack kept, other jobs use it")
                    continue
                t, err = find_torrent(sd["donor"])
                if t and not err:
                    _, err = arr("transmission.remove", "--id", str(t["id"]))
                if err:
                    print(f"{sd['id']}: season donor not removed, retry next tick: {err}", file=sys.stderr)
                else:
                    save(sd, "done", f"season done ({len(eps)} episodes); donor torrent removed" if t else "season done; torrent already gone")
    for j in load_jobs():
        with guard(j):
            if j["state"] != "swapped":
                continue
            if (j.get("donor") or {}).get("subs"):
                d = j.pop("donor")
                save(j, d["then"], f"bel subtitles added (anibel staging copy kept: anibel rm {os.path.basename(os.path.dirname(d['files'][0]))}); "
                     f"back to {d['then']}")
                continue
            if (j.get("donor") or {}).get("anibel"):
                save(j, "done", f"repacked; anibel staging copy kept (anibel rm {os.path.basename(os.path.dirname(j['donor']['files'][0]))})")
                continue
            donors = [d for d in (j.get("donor"), j.get("fallback_donor")) if d]
            removed, errs = [], []
            for d in donors:
                if donor_users(d, j["id"]):
                    removed.append(f"{d.get('torrent')} kept (other jobs use it)")
                    continue
                t, err = find_torrent(d)
                if t:
                    _, err = arr("transmission.remove", "--id", str(t["id"]))
                if err and "files still linked" in err and in_library(t["id"]):
                    # its other files are library copies (Black Out's donor: a 2049 pack whose 2036/2048 shorts Radarr
                    # imported): the torrent stays for them, a retry would only fail every tick
                    removed.append(f"{t['id']} kept (its other files are in the library)")
                    continue
                if err:
                    errs.append(f"{d.get('name') or d['torrent']}: {err}")
                else:
                    removed.append(str(t["id"]) if t else f"{d.get('name') or d['torrent']} (already gone)")
            if errs:
                print(f"{j['id']}: donors not removed, retry next tick: {'; '.join(errs)}", file=sys.stderr)
            else:
                save(j, "done", f"repacked; donor torrents removed: {', '.join(removed)}" if removed else "retag in library, nothing to clean")
    os.makedirs(JOBS, exist_ok=True)
    stamp = os.path.join(JOBS, ".purged")
    today = time.strftime("%F")
    try:
        with open(stamp) as f:
            if f.read().strip() == today:
                return
    except OSError:
        pass
    r, err = arr("library.purge-replaced", timeout=600)
    print(f"purge-replaced: {err or r}")
    if not err:
        write_file(stamp, today)


def resume_orphans(merger):
    for j in load_jobs():
        with guard(j):
            if j["state"] in ("merging", "verified") and j.get("out") and os.path.dirname(j["out"]) != os.path.join(OUT_DIR, j["id"]):
                save(j, "review", "its output path is not in its own out/ folder: neither removed nor swapped in")
                continue
            if j["state"] == "merging" and not merger:
                continue  # another run holds the merge lock: its merge is live
            if j["state"] == "merging":
                out = j.get("out")
                if out and os.path.exists(out) and os.stat(out).st_nlink == 1:
                    os.remove(out)  # half-written, never linked into the library
                save(j, "ready", "previous run died mid-merge (restart?): partial output removed, merging again")
            elif j["state"] == "verified" and j.get("base_stat") and j.get("out"):
                st = argparse.Namespace(st_ino=j["base_stat"]["ino"], st_mtime=j["base_stat"]["mtime"])
                swap(j, j["out"], st)  # library.swap refuses if the library file changed meanwhile


TICK_BUDGET = 10 * 60  # seconds of CPU work a tick may start new units in


def cmd_tick(a):
    merger = take_merge_lock()
    resume_orphans(merger)
    step_jobs(None)
    cleanup()
    requested_samples()  # seconds of ffmpeg: any hour
    if not merger:
        print("another langrepack run (work) is merging: no merges this tick")
    # work through ready units until the budget is spent (a 26-episode season would take 6.5 h at one per tick);
    # a unit already started always finishes, and each unit is tried at most once per tick
    start, tried = time.time(), set()
    while merger and in_window(a.window) and time.time() - start < TICK_BUDGET:
        j = next((j for j in ordered(load_jobs()) if j["state"] in ("ready", "retag") and j["id"] not in tried), None)
        if not j:
            break
        tried.add(j["id"])
        try:
            work_one(j)
        except Exception as e:
            save(j, "review", f"crash in work: {type(e).__name__}: {e}"[:300])
            traceback.print_exc()
            CRASHED.append(j["id"])
    if a.window == "daytime" and time.time() < override_until():
        print(f"override: merging outside the window until {time.strftime('%H:%M', time.localtime(override_until()))}")
    cmd_status(argparse.Namespace(json=False))
    if CRASHED:
        print(f"crashed: {', '.join(dict.fromkeys(CRASHED))}", file=sys.stderr)
    return 1 if CRASHED else 0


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
    m.add_argument("--base-lang", help="language for the base's untagged audio tracks, e.g. bel")
    m.add_argument("--loose", action="store_true", help="user-accepted loose sync: fewer agreeing windows, up to 45 ms drift/spread")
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
    e.add_argument("--lang", help="language of untagged (und) audio, user-confirmed, e.g. bel (written on merge/retag)")
    e.set_defaults(fn=cmd_enqueue)
    st = sub.add_parser("status", help="list jobs")
    st.add_argument("--json", action="store_true")
    st.set_defaults(fn=cmd_status)
    sp = sub.add_parser("step", help="advance jobs that need no CPU: pick and fetch donors (audio files only)")
    sp.add_argument("ids", nargs="*", help="job ids (default: all)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_step)
    w = sub.add_parser("work", help="CPU steps (run in the window): merge ready jobs, retag, swap into the library")
    w.add_argument("ids", nargs="*", help="job ids (default: all ready/retag)")
    w.add_argument("--json", action="store_true")
    w.set_defaults(fn=cmd_work)
    c = sub.add_parser("choose", help="pick the donor audio file for a job in review")
    c.add_argument("id")
    c.add_argument("file")
    c.add_argument("--tracks", help="audio tracks of FILE to add, audio-relative, e.g. 0,1 (default 0)")
    c.add_argument("--langs", help="their languages, e.g. rus,eng (default rus); needed for untagged tracks")
    c.add_argument("--ref", type=int, help="donor audio track to sync on (default: the original, else Russian)")
    c.add_argument("--base-ref", type=int, help="base audio track to sync on (default: the original, else the first)")
    c.add_argument("--torrent", type=int, help="FILE is in this repack torrent instead (it becomes the job's donor; the old one stays)")
    c.set_defaults(fn=cmd_choose)
    bd = sub.add_parser("bel-donor", help="use an `anibel fetch` file (bel dub + original audio, or --subs: bel subtitles + original audio) as a job's donor")
    bd.add_argument("id")
    bd.add_argument("file")
    bd.set_defaults(fn=cmd_bel_donor)
    x = sub.add_parser("exempt", help="put a job on the exceptions list: never searched or merged (state exempt)")
    x.add_argument("id")
    x.add_argument("why", help="reason, e.g. 'Belarusian film, no Russian dub exists (user)'")
    x.set_defaults(fn=cmd_exempt)
    ux = sub.add_parser("unexempt", help="take a job off the exceptions list: back to its state before exempt")
    ux.add_argument("id")
    ux.add_argument("why", nargs="?", help="reason (optional)")
    ux.set_defaults(fn=cmd_unexempt)
    nu = sub.add_parser("nudge", help="ask the next tick to stop+start+reannounce a stuck donor torrent")
    nu.add_argument("id")
    nu.set_defaults(fn=cmd_nudge)
    iv = sub.add_parser("investigating", help="mark a job as under investigation by an agent (card shows it), or clear it")
    iv.add_argument("id")
    iv.add_argument("note", nargs="?", help="what is being looked at, or with --clear the outcome")
    iv.add_argument("--terminal", help="hc terminal of the investigating agent, e.g. t23")
    iv.add_argument("--clear", action="store_true", help="end the investigation (or cancel a request)")
    iv.add_argument("--request", action="store_true", help="ask for an investigation (started by langrepack-investigate --pending)")
    iv.set_defaults(fn=cmd_investigating)
    ak = sub.add_parser("ask", help="a question for the user on the card, answered with buttons on the web page")
    ak.add_argument("id")
    ak.add_argument("text", nargs="?", help="the question; with --answer the answer; with --clear why (optional)")
    ak.add_argument("--option", action="append", help="an answer button (repeat); the page also takes free text")
    ak.add_argument("--answer", action="store_true", help="answer the open question (the web page)")
    ak.add_argument("--clear", action="store_true", help="close the question (answer delivered, or asked in the tab)")
    ak.set_defaults(fn=cmd_ask)
    rm = sub.add_parser("remerge", help="merge a done job again from its original under .replaced (kept a week), then swap")
    rm.add_argument("id")
    rm.add_argument("why")
    rm.add_argument("--base", help="the original under repack/.replaced (default: the one the last swap kept)")
    rm.add_argument("--hold", action="store_true", help="to review instead of ready: `choose` (e.g. --torrent N) a donor file next")
    rm.set_defaults(fn=cmd_remerge)
    rq = sub.add_parser("requeue", help="a job in review back into the queue after a fix")
    rq.add_argument("id")
    rq.add_argument("state", choices=["need_rus", "ready", "retag"],
                    help="need_rus: drop the donor (torrent removed), search the next; ready: merge again (donor files on disk); retag: no donor")
    rq.add_argument("why")
    rq.add_argument("--force-offset", type=float, metavar="SECONDS", help="ready: the user's offset; skips the sync verdict and the verify bar (verify is still logged)")
    rq.add_argument("--stretch", type=float, default=1.0, help="with --force-offset: donor time stretch (default 1.0)")
    rq.add_argument("--split", metavar="T:B", help="with --force-offset A: the donor jumps at base time T (s) to offset B; verify must still pass")
    rq.add_argument("--loose", action="store_true", help="ready or need_rus: the user accepts a loose sync (dub vs dub, no original): fewer agreeing windows, up to 45 ms drift/spread")
    rq.add_argument("--untry", action="append", metavar="TEXT", help="need_rus: forget tried donors whose title holds TEXT, so the search can take them again")
    rq.set_defaults(fn=cmd_requeue)
    ds = sub.add_parser("drop-season", help="a wrong season pack: remove it, its episodes in review search again")
    ds.add_argument("key", help="e.g. Bleach.S01")
    ds.add_argument("why")
    ds.set_defaults(fn=cmd_drop_season)
    sdn = sub.add_parser("season-donor", help="a season pack by hand: torrent N (in repack/) becomes the season's donor")
    sdn.add_argument("key", help="e.g. Avatar_-_The_Last_Airbender.S02")
    sdn.add_argument("--torrent", type=int, required=True)
    sdn.add_argument("why")
    sdn.set_defaults(fn=cmd_season_donor)
    pr = sub.add_parser("priority", help="queue order: a higher priority gets donors and merges first; 0 clears")
    pr.add_argument("id", help="job id or id prefix (sets every matching job)")
    pr.add_argument("n", type=int, nargs="?", help="priority (default: next, above every other job)")
    pr.set_defaults(fn=cmd_priority)
    es = sub.add_parser("enqueue-series", help="one job per episode of a series folder (episode donors come in 5c)")
    es.add_argument("dir")
    es.add_argument("--title", help="search title (default: from the folder name)")
    es.add_argument("--alt", action="append", help="another search title (repeatable)")
    es.add_argument("--year", type=int)
    es.add_argument("--lang", help="language of untagged audio, user-confirmed, e.g. bel")
    es.add_argument("--force-lang", action="store_true", help="the only audio track is --lang whatever its tag says (user)")
    es.add_argument("--track-langs", help="untagged audio by position, e.g. rus,eng (user); also relabels confirm_lang jobs")
    es.set_defaults(fn=cmd_enqueue_series)
    mp = sub.add_parser("map", help="dry run: map a season pack's files to a series' episode jobs")
    mp.add_argument("series", help="series title (prefix)")
    mp.add_argument("season", type=int)
    src = mp.add_mutually_exclusive_group(required=True)
    src.add_argument("--torrent", type=int, help="a torrent already in Transmission")
    src.add_argument("--files", help="a text file with one file name per line")
    mp.set_defaults(fn=cmd_map)
    al = sub.add_parser("alt", help="add a search title to a job (baravik lists English titles)")
    al.add_argument("id")
    al.add_argument("title")
    al.set_defaults(fn=cmd_alt)
    tl = sub.add_parser("track-langs", help="languages of the library file's untagged audio tracks, by position, e.g. bel,eng")
    tl.add_argument("id")
    tl.add_argument("langs")
    tl.set_defaults(fn=cmd_track_langs)
    fg = sub.add_parser("forget", help="retire a job whose library file is gone for good (to jobs/retired/); enqueue-series may reuse its id")
    fg.add_argument("id")
    fg.add_argument("why")
    fg.set_defaults(fn=cmd_forget)
    sa = sub.add_parser("samples", help="(re)make 60 s clips of each Russian dub candidate of a job in review")
    sa.add_argument("id")
    sa.set_defaults(fn=cmd_samples)
    rb = sub.add_parser("recheck-bel", help="search baravik now for every rus_only film (the timer does it weekly)")
    rb.set_defaults(fn=cmd_recheck_bel)
    tk = sub.add_parser("tick", help="timer entry: step, cleanup, and one work job if inside the window")
    tk.add_argument("--window", choices=["daytime", "always"], default="daytime", help="daytime = 09:00-20:00 local")
    tk.set_defaults(fn=cmd_tick)
    o = sub.add_parser("override", help="one-off: allow merges outside 09:00-20:00 for N hours (room is free); 0 cancels")
    o.add_argument("hours", type=float)
    o.set_defaults(fn=cmd_override)
    a = ap.parse_args()
    if a.cmd in ("enqueue", "enqueue-series", "step", "work", "choose", "bel-donor", "drop-season", "season-donor", "exempt", "unexempt", "nudge", "investigating", "ask", "requeue", "remerge", "priority", "recheck-bel", "alt", "track-langs", "samples", "forget", "tick"):
        # one writer at a time: the timer and a manual run would otherwise both add donors for the same job
        global QUEUE_LOCK
        lock = QUEUE_LOCK = lock_fd(".lock")
        try:
            # the weekly re-check waits for a running tick; everything else gives way at once
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if a.cmd == "recheck-bel" else fcntl.LOCK_NB))
        except BlockingIOError:
            print("another langrepack run holds the queue (timer or manual); try again later", file=sys.stderr)
            sys.exit(0 if a.cmd == "tick" else 75)
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
