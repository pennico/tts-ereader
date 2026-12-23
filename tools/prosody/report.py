"""Turn check.py measurements into suspects with clips and pictures for the owner.

    report.py MEASURE.json [...] --audio-root WORK_DIR --out OUT_DIR

Three kinds of suspect, each with an id, a short audio clip and a picture:
  S  stress   a syllable that should be weak is clearly longer AND higher or
              louder than the one that should be stressed
  W  words    the text and a Whisper transcript disagree (skipped, repeated or
              misread words)
  J  joins    where one Gemini request ends and the next starts, the voice's
              pitch, loudness or speed jumps more than at ordinary line breaks
  L  lines    a whole line is read in another register (pitch, loudness, speed)
              than the chapter's other lines

Writes OUT_DIR/report.html (to listen and look) and OUT_DIR/confirm.md (one
checkbox per suspect: tick the real errors; only those get re-read).
Suspects are candidates: the rules are tuned to be strict, and the ear decides.
"""
from __future__ import annotations

import argparse
import collections
import difflib
import html
import json
import math
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stress import VOWELS, espeak_stress, plain

# thresholds (see README for how they were chosen)
STRESS_C = 2.5        # combined cue score below -2.5: a neighbour clearly beats the expected syllable
# cue weights (duration, pitch, loudness). Pitch is shown but not counted: Italian sentence
# melody often peaks on the syllable before the stress and falls onto it (H+L*), so pitch
# points the wrong way on correct readings; loudness falls along a phrase, so it counts half.
CUES = np.array([1.0, 0.0, 0.5])
JOIN_Z = 3.5          # join jump vs ordinary line breaks (robust z)
# smallest spread per measure: the pipeline inserts fixed pauses, so their spread can be 0
MIN_SPREAD = {"st": 0.75, "db": 1.5, "rate": 0.08, "gap": 0.15}
LINE_Z = 3.5          # a whole line's pitch/loudness/speed vs the chapter's lines (robust z)
SYSTEMATIC = (3, -1.0)  # a word whose mean score over >= 3 readings is below -1
VOWEL_WORDS = {"a", "e", "i", "o"}
LETTER_NAMES = {"a": "a", "bi": "b", "ci": "c", "di": "d", "e": "e", "effe": "f", "gi": "g", "acca": "h",
                "i": "i", "elle": "l", "emme": "m", "enne": "n", "o": "o", "pi": "p", "cu": "q", "erre": "r",
                "esse": "s", "ti": "t", "u": "u", "vu": "v", "vi": "v", "zeta": "z", "kappa": "k",
                "ics": "x", "ipsilon": "y"}
MAX_WORDS = 10        # word differences listed per chapter (worst aligner score first)
SHORT_ALIGN_OK = 0.5  # short words (<= 3 letters): Whisper slips often, so only a clear aligner miss counts
ALIGN_OK = 0.8       # letter-aligner score above which the text was clearly found in the audio


# ---------------------------------------------------------------- stress

LONG_ONSETS = ("gn", "gli", "sce", "sci", "z")  # always long consonants in Italian


def open_v(S: list[dict], i: int) -> bool:
    """Syllable i ends in its one vowel and the next consonant is not a long one.
    Excluded: closed syllables (con-, -tèg-: a stressed vowel there is short),
    diphthongs and silent i (pia, glie: the "vowel" looks long), the syllable
    before gn/gl/sc/z (bi-sò-gno: that consonant is long, the syllable closed)
    and a word-initial bare vowel (è-ra-no: the aligner clips it)."""
    sy = S[i]["syl"]
    if sy[-1] not in VOWELS or sum(c in VOWELS for c in sy) != 1:
        return False
    if i == 0 and sy[0] in VOWELS:
        return False
    nxt = S[i + 1]["syl"] if i + 1 < len(S) else ""
    return not nxt.startswith(LONG_ONSETS)


def stress_suspects(m: dict) -> tuple[list[dict], dict]:
    """Compare the expected stressed syllable with each neighbour on vowel duration
    (log ratio) and peak loudness (dB), each divided by its spread over the chapter
    and weighted by CUES: c > 0 means the expected syllable is the stronger one
    (81 % of neighbour pairs on a good Gemini reading). A word is a suspect when
    c < -STRESS_C for every allowed stress."""
    v = m["voice"]
    lo, hi = v["st_p10"] - 6, v["st_p90"] + 6  # outside: pitch-tracker octave error

    def usable(s):
        return s["st"] is not None and lo <= s["st"] <= hi and s["db"] is not None

    items = []
    for w in m["words"]:
        if "syl" not in w or w["score"] < ALIGN_OK:
            continue
        S, A = w["syl"], sorted(set(w["allowed"]))
        n = len(S)
        p = plain(w["w"]).lower()
        hiatus, k = set(), 0
        for i, s in enumerate(S):
            k += len(s["syl"])
            if k < len(p) and p[k - 1] in VOWELS and p[k] in VOWELS:
                hiatus.add(i)
        per_e = []
        for e in A:
            if e in hiatus or not usable(S[e]):
                continue
            pairs = []
            for o in (e - 1, e + 1):
                # the word-final syllable never wins (pre-pause lengthening); a final
                # expected stress compares on pitch and loudness only
                if o < 0 or o >= n - 1 or o in A or o in hiatus or not usable(S[o]):
                    continue
                # Italian lengthens a stressed vowel only in an open syllable, so
                # durations compare only between two open, single-vowel syllables
                d = math.log(S[e]["dur"] / S[o]["dur"]) if (e < n - 1 and open_v(S, e) and open_v(S, o)) else 0.0
                pairs.append((o, d, S[e]["st"] - S[o]["st"], S[e]["db"] - S[o]["db"]))
            if pairs:
                per_e.append((e, pairs))
        if per_e:
            items.append((w, per_e))

    diffs = np.array([p[1:] for _, per_e in items for _, pairs in per_e for p in pairs]) if items else np.zeros((0, 3))
    if len(diffs) > 30:
        dcol = diffs[:, 0][diffs[:, 0] != 0]  # durations that were compared
        spread = np.maximum([dcol.std() if dcol.size > 30 else 0.42, diffs[:, 1].std(), diffs[:, 2].std()],
                            [0.1, 1.0, 1.0])
    else:
        spread = np.array([0.42, 3.3, 4.4])

    out, per_word, worst, scored = [], collections.defaultdict(list), {}, []
    for w, per_e in items:
        worst_by_e = []
        for e, pairs in per_e:
            # the neighbour that beats e most clearly
            o, d, ds, di = min(pairs, key=lambda p: float(np.dot(np.array(p[1:]) / spread, CUES)))
            c = float(np.dot(np.array([d, ds, di]) / spread, CUES))
            worst_by_e.append((c, e, o, d, ds, di))
        # with two allowed stresses (homographs) the better-fitting one counts
        c, e, o, d, ds, di = max(worst_by_e)
        key = w["w"].lower()
        per_word[key].append(c)
        scored.append({"t0": w["t0"], "c": round(c, 3)})
        rec = {"kind": "S", "w": w["w"], "line": w["line"], "t0": w["t0"], "t1": w["t1"],
               "src": w["src"], "syl": w["syl"], "expected": e, "heard": o,
               "dur_ratio": round(math.exp(-d), 2), "st": round(-ds, 1), "db": round(-di, 1),
               "c": round(c, 2), "score": round(-c, 2)}
        if c < -STRESS_C:
            out.append(rec)
        if key not in worst or c < worst[key]["c"]:
            worst[key] = rec
    return out, {"tested": len(items), "per_word": per_word, "worst": worst, "scored": scored,
                 "spread": spread.round(2).tolist()}


def drop_disputed(st_s: list[dict], esp=None) -> tuple[list[dict], list[str]]:
    """Wiktionary is sometimes wrong on inflected forms (registràtori, ettolìtri).
    When espeak-ng puts the stress on the very syllable the reading stressed, the
    two sources disagree and the reading may well be right: not listed, counted."""
    words = [s["w"].lower() for s in st_s if s["src"] == "wiktionary"]
    esp = espeak_stress(words) if esp is None else esp
    keep, disputed = [], []
    for s in st_s:
        e = esp.get(s["w"].lower()) if s["src"] == "wiktionary" else None
        if e and e[0] == len(s["syl"]) and e[1] == s["heard"]:
            disputed.append(s["w"])
        else:
            keep.append(s)
    return keep, disputed


# ---------------------------------------------------------------- whisper

def norm_tokens(text: str) -> list[str]:
    t = plain(text.lower()).replace("’", " ").replace("'", " ")
    return re.findall(r"[a-z0-9]+", t)


def word_suspects(m: dict) -> tuple[list[dict], int]:
    """Text vs Whisper differences; returns (suspects, number judged Whisper's own slip).

    A difference is kept when the letter aligner also struggled with the text there
    (score < ALIGN_OK) or the words really differ; a near-spelling the aligner found
    cleanly in the audio (avremmo / avremo) is counted as Whisper's slip, not listed.
    """
    if not m.get("whisper"):
        return [], 0
    by_line = collections.defaultdict(list)
    for w in m["words"]:
        by_line[w["line"]].append(w)
    ref, ref_line, ref_score = [], [], []
    for li, ln in enumerate(m["lines"]):
        toks = norm_tokens(ln["text"])
        ws = by_line.get(li, [])
        for i, t in enumerate(toks):
            ref.append(t)
            ref_line.append(li)
            ref_score.append(ws[i]["score"] if len(ws) == len(toks) else None)
    hyp, hyp_t = [], []
    for w in m["whisper"]:
        for t in norm_tokens(w["w"]):
            hyp.append(t)
            hyp_t.append((w["t0"], w["t1"]))
    sm = difflib.SequenceMatcher(a=ref, b=hyp, autojunk=False)
    out, whisper_slips = [], 0
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op == "equal":
            continue
        ra, hb = " ".join(ref[a0:a1]), " ".join(hyp[b0:b1])
        if ra.replace(" ", "") == hb.replace(" ", ""):
            continue  # same letters, split differently
        if any(c.isdigit() for c in hb) and not any(c.isdigit() for c in ra):
            continue  # Whisper writes numbers as digits
        sc = [x for x in ref_score[max(a0 - (op == "insert"), 0):max(a1, a0 + 1)] if x is not None]
        low = min(sc) if sc else None
        near = difflib.SequenceMatcher(a=ra, b=hb).ratio() >= 0.75 and op == "replace"
        if low is not None and low >= ALIGN_OK and (near or op == "insert" or len(ra.replace(" ", "")) <= 3):
            whisper_slips += 1
            continue
        # spelled-out initials (pi di emme) that Whisper writes as one word (pdm)
        spelled = [t for t in ref[a0:a1] if t not in VOWEL_WORDS or a1 - a0 <= 1]
        initials = "".join(LETTER_NAMES.get(t, "?") for t in spelled)
        hyp_join = hb.replace(" ", "")
        if op == "replace" and a1 - a0 >= 2 and (hyp_join == initials or hyp_join == "".join(LETTER_NAMES.get(t, "?") for t in ref[a0:a1])):
            whisper_slips += 1
            continue
        if (low is not None and low >= SHORT_ALIGN_OK and all(len(t) <= 3 for t in ref[a0:a1])
                and all(len(t) <= 3 for t in hyp[b0:b1])):
            whisper_slips += 1
            continue
        # a lone vowel word between vowels merges with its neighbour in speech
        # (sinalefe: "e entrò"); not finding it separately is no error
        if op == "delete" and a1 - a0 == 1 and ra in VOWEL_WORDS and (
                (a0 > 0 and ref[a0 - 1][-1] in VOWELS) or (a1 < len(ref) and ref[a1][0] in VOWELS)):
            whisper_slips += 1
            continue
        if b0 < len(hyp_t):
            t0 = hyp_t[max(b0 - 1, 0)][0]
            t1 = hyp_t[min(max(b1, b0 + 1), len(hyp_t) - 1)][1]
        else:
            t0 = t1 = hyp_t[-1][1]
        sev = {"replace": "read differently", "delete": "not read", "insert": "extra words"}[op]
        line = ref_line[min(a0, len(ref_line) - 1)]
        out.append({"kind": "W", "op": op, "sev": sev, "text": ra, "heard": hb, "line": line,
                    "align": None if low is None else round(low, 2),
                    "score": (1 - (low if low is not None else 0.5)) * 10,
                    "t0": round(max(t0 - 0.3, 0), 2), "t1": round(t1 + 0.3, 2)})
    return out, whisper_slips


# ---------------------------------------------------------------- joins

def join_suspects(m: dict) -> list[dict]:
    starts = set(m.get("batch_starts") or [])
    b = [x for x in m["bounds"] if all(x[k] is not None for k in ("st_a", "st_b", "db_a", "db_b", "rate_a", "rate_b"))]
    if len(b) < 10:
        return []

    def deltas(x):
        return {"st": x["st_b"] - x["st_a"], "db": x["db_b"] - x["db_a"],
                "rate": math.log(x["rate_b"] / x["rate_a"]), "gap": x["gap"]}
    base = [deltas(x) for x in b if x["k"] not in starts]
    if len(base) < 20:  # nearly every line is its own request: compare with all breaks
        base = [deltas(x) for x in b]
    stats = {}
    for k in ("st", "db", "rate", "gap"):
        v = np.array([d[k] for d in base])
        med = float(np.median(v))
        mad = max(float(np.median(np.abs(v - med))) * 1.4826, MIN_SPREAD[k])
        stats[k] = (med, mad)
    out = []
    for x in b:
        if x["k"] not in starts:
            continue
        d = deltas(x)
        z = {k: (d[k] - stats[k][0]) / stats[k][1] for k in d}
        bad = {k: round(z[k], 1) for k in z if abs(z[k]) >= JOIN_Z}
        if bad:
            line = m["lines"][x["k"]]
            out.append({"kind": "J", "line": x["k"], "t0": round(max(m["lines"][x["k"] - 1]["end"] - 4, 0), 2),
                        "t1": round(line["begin"] + 4, 2), "tj": line["begin"], "z": bad,
                        "st": round(d["st"], 1), "db": round(d["db"], 1),
                        "rate": round(math.exp(d["rate"]), 2), "gap": round(d["gap"], 2),
                        "score": max(abs(v) for v in bad.values())})
    return out


# ---------------------------------------------------------------- whole lines

def line_suspects(m: dict, audio: Path) -> list[dict]:
    """Lines whose overall pitch, loudness or speed stands out from the chapter's other
    lines: in a book where every line is its own TTS request, a line read in a
    different register is what makes the voice sound uneven."""
    from check import Prosody, decode
    pros = Prosody(decode(audio))
    by_line = collections.defaultdict(list)
    for w in m["words"]:
        by_line[w["line"]].append(w)
    rows = []
    for li, ln in enumerate(m["lines"]):
        ws = by_line.get(li, [])
        if ln["end"] - ln["begin"] < 4 or len(ws) < 6:
            continue
        span = ws[-1]["t1"] - ws[0]["t0"]
        letters = sum(len(w["w"]) for w in ws)
        st, db = pros.median_st(ln["begin"], ln["end"]), pros.median_db(ln["begin"], ln["end"])
        if st is None or db is None or span <= 0:
            continue
        rows.append((li, {"st": st, "db": db, "rate": math.log(letters / span)}))
    if len(rows) < 15:
        return []
    stats = {}
    for k in ("st", "db", "rate"):
        v = np.array([r[k] for _, r in rows])
        med = float(np.median(v))
        stats[k] = (med, max(float(np.median(np.abs(v - med))) * 1.4826, MIN_SPREAD[k]))
    out = []
    for li, r in rows:
        z = {k: (r[k] - stats[k][0]) / stats[k][1] for k in r}
        bad = {k: round(z[k], 1) for k in z if abs(z[k]) >= LINE_Z}
        if bad:
            ln = m["lines"][li]
            out.append({"kind": "L", "line": li, "t0": ln["begin"], "t1": min(ln["end"], ln["begin"] + 8),
                        "z": bad, "st": round(r["st"] - stats["st"][0], 1), "db": round(r["db"] - stats["db"][0], 1),
                        "rate": round(math.exp(r["rate"] - stats["rate"][0]), 2),
                        "score": max(abs(v) for v in bad.values())})
    return out


# ---------------------------------------------------------------- media

def clip(audio: Path, t0: float, t1: float, dst: Path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t0:.2f}", "-to", f"{t1:.2f}", "-i", str(audio),
                    "-ac", "1", "-b:a", "96k", str(dst)], check=True)


def picture(audio: Path, s: dict, dst: Path, voice: dict):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import parselmouth
    t0, t1 = s["t0"], s["t1"]
    if s["kind"] == "S":
        t0, t1 = t0 - 0.35, t1 + 0.35
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t0, 0):.2f}", "-to", f"{t1:.2f}", "-i", str(audio),
                          "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, dtype=np.float32).astype(np.float64)
    off = max(t0, 0)
    snd = parselmouth.Sound(x, sampling_frequency=16000)
    spec = snd.to_spectrogram(window_length=0.02, maximum_frequency=5000)
    pitch = snd.to_pitch_ac(time_step=0.01, pitch_floor=60, pitch_ceiling=500)
    inten = snd.to_intensity(minimum_pitch=60, time_step=0.01)
    fig, ax = plt.subplots(figsize=(10, 3.6), dpi=110)
    sg = 10 * np.log10(np.maximum(spec.values, 1e-12))
    ax.pcolormesh(spec.xs() + off, spec.ys(), sg, cmap="Greys", vmin=sg.max() - 70, vmax=sg.max(), shading="auto")
    ax.set_ylabel("Hz (spectrogram)")
    ax.set_xlabel("seconds in chapter")
    ax2 = ax.twinx()
    f0 = pitch.selected_array["frequency"]
    stv = np.where(f0 > 0, 12 * np.log2(np.maximum(f0, 1e-9) / 100), np.nan)
    ax2.plot(pitch.xs() + off, stv, color="#1f6fd1", lw=2.2, label="pitch (semitones)")
    db = inten.values[0]
    scale = (db - db.max()) / 8 + (np.nanmax(stv) if np.isfinite(np.nanmax(stv)) else 10)
    ax2.plot(inten.xs() + off, scale, color="#e07b00", lw=1.4, label="loudness (scaled)")
    ax2.set_ylabel("semitones re 100 Hz")
    ax2.legend(loc="upper right", fontsize=8)
    if s["kind"] == "S":
        for i, sy in enumerate(s["syl"]):
            col = "#2ca02c" if i == s["expected"] else ("#d62728" if i == s["heard"] else None)
            if col:
                ax.axvspan(sy["t0"], sy["t1"], color=col, alpha=0.22)
            ax.axvline(sy["t0"], color="#888", lw=0.6, ls=":")
            ax.text((sy["t0"] + sy["t1"]) / 2, 4700, sy["syl"], ha="center", va="top", fontsize=12,
                    fontweight="bold" if i == s["expected"] else "normal", color=col or "black")
        ax.set_title(f'{s["id"]}  "{s["w"]}"   green = should be stressed, red = sounds stressed', fontsize=10)
    elif s["kind"] == "L":
        ax.set_title(f'{s["id"]}  start of a line that sounds different from the rest of the chapter', fontsize=10)
    elif s["kind"] == "J":
        ax.axvline(s["tj"], color="#d62728", lw=2)
        ax.set_title(f'{s["id"]}  join between two Gemini requests (red line)', fontsize=10)
    else:
        ax.set_title(f'{s["id"]}  text: "{s["text"]}"  heard: "{s["heard"]}"', fontsize=10)
    fig.tight_layout()
    fig.savefig(dst)
    plt.close(fig)


# ---------------------------------------------------------------- output

def fmt_t(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def context(m: dict, s: dict) -> str:
    text = m["lines"][s["line"]]["text"]
    if s["kind"] == "S":
        i = text.find(s["w"])
        if i >= 0:
            a, b = max(0, i - 90), min(len(text), i + len(s["w"]) + 90)
            return (("…" if a else "") + html.escape(text[a:i]) + "<mark>" + html.escape(s["w"]) + "</mark>"
                    + html.escape(text[i + len(s["w"]):b]) + ("…" if b < len(text) else ""))
    return html.escape(text[:260] + ("…" if len(text) > 260 else ""))


def describe(s: dict) -> str:
    if s["kind"] == "S":
        sy = [x["syl"] for x in s["syl"]]
        should = "-".join(x.upper() if i == s["expected"] else x for i, x in enumerate(sy))
        heard = "-".join(x.upper() if i == s["heard"] else x for i, x in enumerate(sy))
        return (f'should be <b>{should}</b>, sounds like <b>{heard}</b> '
                f'({s["dur_ratio"]}× longer, {s["st"]:+} st, {s["db"]:+} dB; stress source: {s["src"]})')
    if s["kind"] == "W":
        al = "" if s["align"] is None else f' (aligner confidence {s["align"]})'
        if s.get("times", 1) > 1:
            al += f'; the same difference {s["times"]}× in these chapters'
        return (f'{s["sev"]}: text <b>{html.escape(s["text"]) or "—"}</b>, '
                f'Whisper heard <b>{html.escape(s["heard"]) or "—"}</b>{al}')
    if s["kind"] == "L":
        return (f'whole line vs the chapter: pitch {s["st"]:+} st, loudness {s["db"]:+} dB, '
                f'speed ×{s["rate"]} (unusual: {", ".join(s["z"])})')
    return (f'after the join: pitch {s["st"]:+} st, loudness {s["db"]:+} dB, speed ×{s["rate"]}, '
            f'pause {s["gap"]} s (unusual: {", ".join(s["z"])})')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("measure", nargs="+", type=Path)
    ap.add_argument("--audio-root", type=Path, required=True, help="folder with chNNN/audio.mp3")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--max-per-chapter", type=int, default=25)
    ap.add_argument("--title", default="Read-along check")
    ap.add_argument("--no-media", action="store_true", help="no clips or pictures (nightly run)")
    ap.add_argument("--no-lines", action="store_true",
                    help="skip the whole-line (L) check, which re-reads the audio")
    ap.add_argument("--json", type=Path, default=None,
                    help="also write the suspects as JSON (for the nightly polish, C406)")
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "media").mkdir(exist_ok=True)

    chapters, per_word_all, summary = [], collections.defaultdict(list), []
    for mp in sorted(a.measure):
        m = json.loads(mp.read_text(encoding="utf-8"))
        st_s, info = stress_suspects(m)
        st_s, info["disputed"] = drop_disputed(st_s)
        for k, v in info["per_word"].items():
            per_word_all[k].extend(v)
        w_s, slips = word_suspects(m)
        info["whisper_slips"] = slips
        audio = a.audio_root / m["chapter"] / "audio.mp3"
        chapters.append((m, st_s, w_s, join_suspects(m) + ([] if a.no_lines else line_suspects(m, audio)), info))

    disputed_all = {w.lower() for *_, info in chapters for w in info["disputed"]}
    systematic = {k for k, v in per_word_all.items()
                  if len(v) >= SYSTEMATIC[0] and sum(v) / len(v) < SYSTEMATIC[1] and k not in disputed_all}
    # a systematic word gets its worst reading listed even if no reading passed the threshold
    for k in systematic:
        best = min((info["worst"][k]["c"], ci) for ci, (_, _, _, _, info) in enumerate(chapters) if k in info["worst"])
        _, st_s, _, _, info = chapters[best[1]]
        rec = info["worst"][k]
        if not any(s is rec for s in st_s):
            st_s.append(rec)

    seen_w, plan = {}, []
    rows_html, confirm = [], [f"# {a.title}: confirm the real errors", "",
                              "Tick `[x]` the suspects that really sound wrong (listen in report.html). "
                              "Only ticked ones are re-read. Add a word after the id if you like.", ""]
    for m, st_s, w_s, j_s, info in chapters:
        ch = m["chapter"]
        audio = a.audio_root / ch / "audio.mp3"
        for s in st_s:
            if s["w"].lower() in systematic:
                s["score"] += 3
                s["systematic"] = True
        st_s.sort(key=lambda s: -s["score"])
        w_s.sort(key=lambda s: -s["score"])
        # the same difference again (scheda / scada): listed once, with a count
        kept = []
        for x in w_s:
            key = (x["text"], x["heard"])
            if key in seen_w:
                seen_w[key]["times"] = seen_w[key].get("times", 1) + 1
                continue
            seen_w[key] = x
            kept.append(x)
        w_s = kept[:MAX_WORDS]
        j_s.sort(key=lambda s: -s["score"])
        picked = st_s[:a.max_per_chapter] + w_s + j_s
        summary.append((ch, info["tested"], len(st_s), len(w_s), info["whisper_slips"], len(j_s), len(m.get("batch_starts") or [])))
        plan.append((m, ch, audio, picked))

    # second pass: write, now that repeated differences are counted over all chapters
    for m, ch, audio, picked in plan:
        if not picked:
            continue
        rows_html.append(f"<h2>{ch}</h2>")
        confirm += [f"## {ch}", ""]
        for i, s in enumerate(sorted(picked, key=lambda s: s["t0"]), 1):
            s["id"] = f'{s["kind"]}{ch[2:]}-{i:02d}'
            base = a.out / "media" / s["id"]
            if not a.no_media:
                clip(audio, max(s["t0"] - (1.2 if s["kind"] == "S" else 0), 0),
                     s["t1"] + (1.2 if s["kind"] == "S" else 0), base.with_suffix(".mp3"))
                picture(audio, s, base.with_suffix(".png"), m["voice"])
            tag = (f' (word sounds off in most of its {len(per_word_all[s["w"].lower()])} readings)'
                   if s.get("systematic") else "")
            rows_html.append(
                f'<div class="s"><h3>{s["id"]} · {fmt_t(s["t0"])}{tag}</h3>'
                f'<p>{describe(s)}</p><p class="ctx">{context(m, s)}</p>'
                f'<audio controls preload="none" src="media/{s["id"]}.mp3"></audio>'
                f'<img src="media/{s["id"]}.png" loading="lazy"></div>')
            plain_desc = re.sub(r"<[^>]+>", "", describe(s))
            confirm.append(f'- [ ] {s["id"]} {fmt_t(s["t0"])}: {plain_desc}')
        confirm.append("")

    head = ["<tr><th>chapter</th><th>words with stress tested</th><th>stress suspects</th>"
            "<th>word differences</th><th>probably Whisper's slip (not listed)</th><th>join jumps + odd lines</th><th>joins</th></tr>"]
    head += [f"<tr><td>{c}</td><td>{t}</td><td>{s}</td><td>{w}</td><td>{ws}</td><td>{j}</td><td>{n}</td></tr>"
             for c, t, s, w, ws, j, n in summary]
    sys_list = ", ".join(sorted(systematic)) or "none"
    disputed = sorted({w for *_, info in chapters for w in info["disputed"]})
    disp_list = ", ".join(disputed) or "none"
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(a.title)}</title>
<style>body{{font:15px/1.45 -apple-system,system-ui,sans-serif;max-width:1150px;margin:2em auto;padding:0 1em;color:#222}}
.s{{border-top:1px solid #ddd;padding:.6em 0}} .s h3{{margin:.2em 0;font-size:1em}} .ctx{{color:#555;font-style:italic}}
img{{max-width:100%;display:block;margin-top:.4em}} mark{{background:#ffe27a}} table{{border-collapse:collapse}}
td,th{{border:1px solid #ccc;padding:.2em .6em;text-align:right}} audio{{width:420px}}</style></head><body>
<h1>{html.escape(a.title)}</h1>
<p>Candidates, not verdicts: listen to each clip and tick the real errors in <code>confirm.md</code>.
<b>S</b> = stress on the wrong syllable, <b>W</b> = text and what was heard differ (Whisper),
<b>J</b> = the voice jumps where two Gemini requests are joined,
<b>L</b> = a whole line is read higher, louder, softer or faster than the rest of the chapter.
In the pictures: blue = pitch, orange = loudness, grey = spectrogram; green syllable = should be stressed, red = sounds stressed.</p>
<table>{''.join(head)}</table>
<p>Words suspect in most of their readings: {html.escape(sys_list)}</p>
<p>Not listed because the dictionaries disagree and the reading matches one of them
(Wiktionary vs espeak-ng): {html.escape(disp_list)}</p>
{''.join(rows_html)}</body></html>"""
    (a.out / "report.html").write_text(page, encoding="utf-8")
    if a.json:
        keep = ("id", "kind", "w", "line", "t0", "t1", "score", "syl", "expected", "heard",
                "text", "systematic", "times", "src")
        data = {"chapters": {ch: [{k: s[k] for k in keep if k in s} for s in picked]
                             for _m, ch, _audio, picked in plan},
                "systematic": sorted(systematic), "disputed": disputed,
                "per_word": {k: [round(c, 2) for c in v] for k, v in per_word_all.items()},
                "summary": [dict(zip(("chapter", "tested", "stress", "words", "slips",
                                      "joins", "n_joins"), row)) for row in summary]}
        a.json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    (a.out / "confirm.md").write_text("\n".join(confirm) + "\n", encoding="utf-8")
    print("\n".join(f"{c}: tested {t}, stress {s}, words {w} (+{ws} Whisper slips), joins {j}/{n}"
                    for c, t, s, w, ws, j, n in summary),
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
