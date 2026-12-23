"""Voice benchmark pages: one per voice and one comparison (benchmark.py report).

Statistics (README "Voice benchmark"):
  reference profile  the reference voice's chapters: each chapter's value is the
                     duration-weighted mean of its one-minute blocks; median and
                     10th-90th percentile over chapters with at least MIN_BLOCKS blocks
  noise test         per number, over the voices that read the benchmark text (the
                     reference included): one-way ANOVA on block values gives the
                     spread between voices (sd_between, corrected for block noise)
                     and within a voice (sd_within). A number is "useful" when
                     sd_between is larger than the reference's chapter-to-chapter SD
                     and the F test gives p < P_MAX; "useful per minute" when it is
                     also larger than sd_within. "Not useful" when the reference's
                     chapters move more; "unproven" when the voices do not differ
                     beyond block noise on the audio there is (a longer benchmark text
                     may settle it). Only useful numbers enter the distances.
  distance           z = (voice mean - reference mean on the same text) / the SD of
                     that difference if only noise differed (chapter-to-chapter SD
                     plus block noise over each side's block count); an area's
                     distance is the median |z| of its useful numbers, the overall
                     distance the median over areas.
"""
from __future__ import annotations

import collections
import html
import json
import math
import re
import subprocess
from pathlib import Path

import numpy as np

MIN_BLOCKS = 5
P_MAX = 0.001
NEAR, FAR = 2.0, 4.0

AREAS = ["pace", "pauses", "melody", "loudness", "rhythm", "voice quality", "timbre", "stress",
         "naturalness", "clarity"]

# plain-language names for the numbers a person reads; the rest are listed by their own names
KEY = collections.OrderedDict([
    ("t.rate_wpm", ("pace", "words per minute (inside lines)", "{:.0f}")),
    ("t.artic_syl_s", ("pace", "syllables per second while speaking", "{:.2f}")),
    ("t.pauses_per_100w", ("pauses", "pauses inside lines per 100 words", "{:.1f}")),
    ("t.pause_med_s", ("pauses", "typical pause length (s)", "{:.2f}")),
    ("t.comma_pause_pct", ("pauses", "commas with a pause (%)", "{:.0f}")),
    ("t.stop_gap_s", ("pauses", "gap at a full stop inside a line (s)", "{:.2f}")),
    ("t.plain_pause_pct", ("pauses", "pauses where the text has no punctuation (%)", "{:.1f}")),
    ("e.F0semitoneFrom27.5Hz_sma3nz_amean", ("melody", "pitch level (semitones above 27.5 Hz)", "{:.1f}")),
    ("e.F0semitoneFrom27.5Hz_sma3nz_pctlrange0-2", ("melody", "pitch range, 20th-80th percentile (semitones)", "{:.2f}")),
    ("e.F0semitoneFrom27.5Hz_sma3nz_stddevNorm", ("melody", "pitch variation (relative)", "{:.3f}")),
    ("e.F0semitoneFrom27.5Hz_sma3nz_meanRisingSlope", ("melody", "speed of pitch rises (semitones/s)", "{:.0f}")),
    ("e.F0semitoneFrom27.5Hz_sma3nz_meanFallingSlope", ("melody", "speed of pitch falls (semitones/s)", "{:.0f}")),
    ("e.loudness_sma3_stddevNorm", ("loudness", "loudness variation (relative)", "{:.2f}")),
    ("e.loudness_sma3_pctlrange0-2", ("loudness", "loudness range, 20th-80th percentile", "{:.2f}")),
    ("e.loudnessPeaksPerSec", ("rhythm", "loudness peaks per second (syllable beat)", "{:.2f}")),
    ("e.VoicedSegmentsPerSec", ("rhythm", "voiced stretches per second", "{:.2f}")),
    ("e.MeanVoicedSegmentLengthSec", ("rhythm", "mean voiced stretch (s)", "{:.3f}")),
    ("e.MeanUnvoicedSegmentLength", ("rhythm", "mean unvoiced stretch (s)", "{:.3f}")),
    ("e.HNRdBACF_sma3nz_amean", ("voice quality", "harmonics-to-noise ratio (dB; lower = breathier/rougher)", "{:.1f}")),
    ("e.jitterLocal_sma3nz_amean", ("voice quality", "jitter (pitch roughness)", "{:.4f}")),
    ("e.shimmerLocaldB_sma3nz_amean", ("voice quality", "shimmer (loudness roughness, dB)", "{:.2f}")),
    ("e.logRelF0-H1-H2_sma3nz_amean", ("voice quality", "H1-H2 (higher = breathier, lower = pressed)", "{:.1f}")),
    ("e.alphaRatioV_sma3nz_amean", ("timbre", "alpha ratio (lower = darker, warmer)", "{:.1f}")),
    ("e.hammarbergIndexV_sma3nz_amean", ("timbre", "Hammarberg index (higher = darker)", "{:.1f}")),
    ("e.slopeV0-500_sma3nz_amean", ("timbre", "spectral slope 0-500 Hz", "{:.3f}")),
    ("e.slopeV500-1500_sma3nz_amean", ("timbre", "spectral slope 500-1500 Hz", "{:.4f}")),
    ("s.wins_pct", ("stress", "stressed syllable beats its neighbours (%)", "{:.0f}")),
    ("s.contrast_med", ("stress", "stress contrast (median score)", "{:.2f}")),
    ("s.suspects_per_1k", ("stress", "stress suspects per 1000 tested words (per block)", "{:.1f}")),
    ("n.utmos", ("naturalness", "UTMOS22 (1-5)", "{:.2f}")),
    ("n.distillmos", ("naturalness", "Distill-MOS (1-5)", "{:.2f}")),
    ("n.dnsmos_ovrl", ("naturalness", "DNSMOS overall (1-5)", "{:.2f}")),
    ("n.dnsmos_sig", ("naturalness", "DNSMOS signal (1-5)", "{:.2f}")),
    ("n.dnsmos_bak", ("naturalness", "DNSMOS background (1-5)", "{:.2f}")),
    ("n.dnsmos_p808", ("naturalness", "DNSMOS P.808 (1-5)", "{:.2f}")),
    ("t.align_score", ("clarity", "aligner confidence (0-1)", "{:.3f}")),
])

LICENCES = {
    "gemini": "Google Gemini 3.8 flash TTS (paid API; already rendered, no request made here)",
    "pocket": "Kyutai Pocket TTS: code MIT, weights CC-BY-4.0 (credit Kyutai when audio is published)",
    "kokoro": "kokoro-onnx: MIT; Kokoro-82M weights Apache-2.0; espeak-ng (GPL-3.0) via phonemizer",
}


def add_args(p):
    p.add_argument("features", nargs="+", type=Path, help="benchmark.py measure outputs")
    p.add_argument("--reference", required=True, help="voice name of the reference profile (whole book)")
    p.add_argument("--same-text", required=True, help="voice name of the reference voice on the benchmark text")
    p.add_argument("--voice-dir", action="append", default=[], metavar="NAME=DIR",
                   help="audio folder of a voice (for clips); repeat")
    p.add_argument("--clip-lines", default="mo-3,mo-12,mo-7", help="benchmark-text line ids to clip")
    p.add_argument("--description", type=Path, help="plain-language description of the reference voice")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--title", default="Voice benchmark")
    p.add_argument("--no-clips", action="store_true")
    p.add_argument("--reference-chapters", default="",
                   help="comma-separated chapters that make the reference profile (default: all)")
    p.add_argument("--note", type=Path, help="HTML fragment shown on the comparison page under the summary")


# ---------------------------------------------------------------- statistics

def keys_of(voices: dict) -> list[str]:
    ks = set()
    for v in voices.values():
        for b in v["blocks"]:
            ks.update(k for k in b if k[:2] in ("t.", "s.", "e.", "n."))
    return sorted(ks, key=lambda k: (k not in KEY, list(KEY).index(k) if k in KEY else 0, k))


def area_of(k: str) -> str:
    if k in KEY:
        return KEY[k][0]
    if k.startswith("t."):
        return "pauses"
    if k.startswith("s."):
        return "stress"
    if k.startswith("n."):
        return "naturalness"
    n = k[2:]
    if n.startswith("F0"):
        return "melody"
    if n.startswith("loudness_") or n.startswith("equivalentSoundLevel"):
        return "loudness"
    if n.startswith(("loudnessPeaks", "Voiced", "MeanVoiced", "StddevVoiced", "MeanUnvoiced", "StddevUnvoiced")):
        return "rhythm"
    if n.startswith(("jitter", "shimmer", "HNR", "logRelF0")):
        return "voice quality"
    return "timbre"


def vals(blocks: list[dict], k: str) -> np.ndarray:
    v = np.array([b.get(k, np.nan) for b in blocks], dtype=float)
    return v[np.isfinite(v)]


def chapter_values(blocks: list[dict], k: str, min_blocks: int = MIN_BLOCKS) -> np.ndarray:
    by = collections.defaultdict(list)
    for b in blocks:
        x = b.get(k)
        if x is not None and np.isfinite(x):
            by[b["chapter"]].append((x, b["dur"]))
    out = [np.average([x for x, _ in xs], weights=[d for _, d in xs]) for xs in by.values() if len(xs) >= min_blocks]
    return np.array(out, dtype=float)


def anova(groups: list[np.ndarray]) -> dict:
    groups = [g for g in groups if g.size >= 2]
    k = len(groups)
    if k < 2:
        return {}
    n = np.array([g.size for g in groups], dtype=float)
    N = n.sum()
    means = np.array([g.mean() for g in groups])
    grand = np.concatenate(groups).mean()
    msb = float((n * (means - grand) ** 2).sum() / (k - 1))
    msw = float(sum(((g - g.mean()) ** 2).sum() for g in groups) / (N - k))
    n0 = (N - (n ** 2).sum() / N) / (k - 1)
    var_b = max(0.0, (msb - msw) / n0)
    from scipy.stats import f as fdist
    F = msb / msw if msw > 0 else math.inf
    p = float(fdist.sf(F, k - 1, N - k)) if math.isfinite(F) else 0.0
    return {"sd_between": math.sqrt(var_b), "sd_within": math.sqrt(msw), "F": F, "p": p, "k": k, "N": int(N)}


def statistics(voices: dict, ref: str, same: str, compare: list[str]) -> dict:
    out = {}
    for k in keys_of(voices):
        ch = chapter_values(voices[ref]["blocks"], k)
        rb = vals(voices[ref]["blocks"], k)
        if ch.size < 3:
            continue
        st = {"area": area_of(k), "ref_med": float(np.median(ch)), "ref_p10": float(np.percentile(ch, 10)),
              "ref_p90": float(np.percentile(ch, 90)), "ref_ch_sd": float(np.std(ch, ddof=1)),
              "ref_block_sd": float(np.std(rb, ddof=1)) if rb.size > 1 else math.nan,
              "ref_block_p10": float(np.percentile(rb, 10)), "ref_block_p90": float(np.percentile(rb, 90)),
              "n_ch": int(ch.size)}
        groups = {v: vals(voices[v]["blocks"], k) for v in [same] + compare}
        st["voice"] = {v: {"mean": float(g.mean()) if g.size else math.nan, "sd": float(g.std(ddof=1)) if g.size > 1 else math.nan,
                           "n": int(g.size)} for v, g in groups.items()}
        st.update(anova(list(groups.values())))
        sd_b, sd_w = st.get("sd_between", 0.0), st.get("sd_within", math.nan)
        if not st.get("k"):
            st["verdict"], st["why"] = "not useful", "too few blocks"
        elif sd_b <= st["ref_ch_sd"]:
            st["verdict"], st["why"] = "not useful", "moves more between the reference's chapters than between voices"
        elif st["p"] >= P_MAX:
            st["verdict"], st["why"] = "unproven", "voices do not differ beyond block noise on this much audio"
        elif sd_b > sd_w:
            st["verdict"], st["why"] = "useful per minute", "one minute of audio tells the voices apart"
        else:
            st["verdict"], st["why"] = "useful", "tells voices apart over a whole reading"
        s0 = st["voice"][same]
        st["text_shift_z"] = ((s0["mean"] - st["ref_med"]) / st["ref_ch_sd"]) if st["ref_ch_sd"] > 0 else math.nan
        for v in [same] + compare:
            g = st["voice"][v]
            yard = math.sqrt(st["ref_ch_sd"] ** 2 + (sd_w ** 2) * (1 / max(g["n"], 1) + 1 / max(s0["n"], 1))) \
                if math.isfinite(sd_w) else math.nan
            g["z"] = (g["mean"] - s0["mean"]) / yard if yard and math.isfinite(yard) else math.nan
            g["in_ref_range"] = bool(st["ref_block_p10"] <= g["mean"] <= st["ref_block_p90"])
        out[k] = st
    return out


def distances(stats: dict, voice: str) -> dict:
    per = collections.defaultdict(list)
    for k, st in stats.items():
        if st["verdict"].startswith("useful") and voice in st["voice"] and math.isfinite(st["voice"][voice]["z"]):
            per[st["area"]].append(abs(st["voice"][voice]["z"]))
    areas = {a: float(np.median(v)) for a, v in per.items()}
    overall = float(np.median(list(areas.values()))) if areas else math.nan
    mean = float(np.mean(list(areas.values()))) if areas else math.nan
    return {"areas": areas, "overall": overall, "mean": mean, "n": {a: len(v) for a, v in per.items()}}


def poisson_ci(k: int, n: int) -> tuple[float, float, float]:
    """Rate per 1000 with an exact 95 % interval."""
    from scipy.stats import chi2
    lo = chi2.ppf(0.025, 2 * k) / 2 if k else 0.0
    hi = chi2.ppf(0.975, 2 * (k + 1)) / 2
    return 1000 * k / n if n else math.nan, 1000 * lo / n if n else math.nan, 1000 * hi / n if n else math.nan


def stress_rate(voice: dict) -> dict:
    k = sum(c["suspects"] for c in voice["chapters"].values())
    n = sum(c["tested"] for c in voice["chapters"].values())
    r, lo, hi = poisson_ci(k, n)
    words = collections.Counter(w for c in voice["chapters"].values() for w in c.get("suspect_words", []))
    return {"suspects": k, "tested": n, "rate": r, "lo": lo, "hi": hi, "words": words}


# ---------------------------------------------------------------- media

def load_smil(dir_: Path, chapter: str) -> dict:
    smil = (dir_ / chapter / f"{chapter}.smil").read_text(encoding="utf-8")
    return {m.group(1): (float(m.group(2)), float(m.group(3)))
            for m in re.finditer(r'#(mo-\d+)"/><audio[^>]*clipBegin="([\d.]+)s" clipEnd="([\d.]+)s"', smil)}


def clip(src: Path, t0: float, t1: float, dst: Path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(t0, 0):.3f}", "-t", f"{t1 - t0:.3f}", "-i", str(src),
                    "-ac", "1", "-c:a", "libmp3lame", "-b:a", "48k", str(dst)], check=True)


def chart(stats: dict, voices: list[str], labels: dict, dst: Path, keys: list[str]):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    keys = [k for k in keys if k in stats]
    if not keys:
        return False
    cols = 3
    rows = math.ceil(len(keys) / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(cols * 4.2, rows * 1.9), squeeze=False)
    colors = ["#1f5fa8", "#d1495b", "#2a9d8f", "#e9a03b", "#6c4ab6", "#555555"]
    for ax, k in zip(axes.flat, keys):
        st = stats[k]
        ax.axvspan(st["ref_p10"], st["ref_p90"], color="#cccccc", alpha=0.6, lw=0)
        ax.axvline(st["ref_med"], color="#888888", lw=1)
        for i, v in enumerate(voices):
            g = st["voice"].get(v)
            if not g or not math.isfinite(g["mean"]):
                continue
            err = g["sd"] if math.isfinite(g["sd"]) else 0
            ax.errorbar(g["mean"], i, xerr=err, fmt="o", color=colors[i % len(colors)], ms=5, capsize=2)
        ax.set_yticks(range(len(voices)))
        ax.set_yticklabels([labels.get(v, v) for v in voices], fontsize=7)
        ax.set_ylim(-0.7, len(voices) - 0.3)
        ax.invert_yaxis()
        title = KEY[k][1] if k in KEY else k[2:]
        ax.set_title(title + ("" if st["verdict"].startswith("useful") else f'  ({st["verdict"]})'), fontsize=8)
        ax.tick_params(axis="x", labelsize=7)
    for ax in list(axes.flat)[len(keys):]:
        ax.axis("off")
    fig.tight_layout()
    fig.savefig(dst, dpi=110)
    plt.close(fig)
    return True


# ---------------------------------------------------------------- html

CSS = """body{font:15px/1.45 -apple-system,system-ui,sans-serif;max-width:1150px;margin:2em auto;padding:0 1em;color:#222}
table{border-collapse:collapse;margin:.6em 0} td,th{border:1px solid #ccc;padding:.2em .5em;text-align:right;vertical-align:top}
th{background:#f4f4f4} td.l,th.l{text-align:left} .near{background:#e3f4e1} .mid{background:#fff3cd} .far{background:#f8d7da}
.dim{color:#999} audio{width:300px;display:block} img{max-width:100%} .desc{background:#f6f8fb;border-left:4px solid #1f5fa8;padding:.4em 1em}
details{margin:.8em 0} code{font-size:90%}"""


def fmt(k: str, x) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "–"
    f = KEY[k][2] if k in KEY else "{:.3g}"
    return f.format(x)


def zcls(z: float) -> str:
    if not math.isfinite(z):
        return "dim"
    return "near" if abs(z) < NEAR else "mid" if abs(z) < FAR else "far"


def page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<style>{CSS}</style></head><body><h1>{html.escape(title)}</h1>{body}</body></html>')


def label_of(v: str, voices: dict) -> str:
    r = voices[v].get("render") or {}
    if r:
        return f'{r.get("engine")} {r.get("model") or ""} {r.get("voice")}'.replace("  ", " ")
    return v


def run(a) -> int:
    voices = {}
    for p in a.features:
        d = json.loads(p.read_text(encoding="utf-8"))
        voices[d["voice"]] = d
    dirs = dict(x.split("=", 1) for x in a.voice_dir)
    for v, d in dirs.items():
        rj = sorted(Path(d).glob("ch*/render.json"))
        if rj and v in voices:
            voices[v]["render"] = json.loads(rj[0].read_text(encoding="utf-8"))
    ref, same = a.reference, a.same_text
    if a.reference_chapters:
        keep = set(a.reference_chapters.split(","))
        dropped = sorted(set(voices[ref]["chapters"]) - keep)
        voices[ref]["blocks"] = [b for b in voices[ref]["blocks"] if b["chapter"] in keep]
        voices[ref]["chapters"] = {c: x for c, x in voices[ref]["chapters"].items() if c in keep}
        voices[ref]["dropped"] = dropped
    compare = [v for v in voices if v not in (ref, same)]
    stats = statistics(voices, ref, same, compare)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "media").mkdir(exist_ok=True)
    labels = {v: label_of(v, voices) for v in voices}
    labels[ref] = "Gemini (whole book)"
    labels[same] = "Gemini (benchmark text)"
    desc = a.description.read_text(encoding="utf-8").strip() if a.description else ""
    useful = [k for k, s in stats.items() if s["verdict"].startswith("useful")]
    dist = {v: distances(stats, v) for v in [same] + compare}
    srate = {v: stress_rate(voices[v]) for v in voices}

    # clips: the same lines by every voice
    clip_ids = [c for c in a.clip_lines.split(",") if c]
    clips = collections.defaultdict(dict)
    if not a.no_clips:
        for v in [same] + compare:
            if v not in dirs:
                continue
            ch = next(iter(voices[v]["chapters"]))
            times = load_smil(Path(dirs[v]), ch)
            for cid in clip_ids:
                if cid in times:
                    t0, t1 = times[cid]
                    name = f"{v}-{cid}.mp3"
                    clip(Path(dirs[v]) / ch / "audio.mp3", t0 - 0.1, min(t1, t0 + 15) + 0.15, a.out / "media" / name)
                    clips[v][cid] = name
        if ref in dirs:  # the reference in other chapters: a little of its range
            for ch in ["ch005", "ch010", "ch016"]:
                if ch in voices[ref]["chapters"]:
                    times = load_smil(Path(dirs[ref]), ch)
                    ids = [i for i, (t0, t1) in times.items() if t0 > 300 and t1 - t0 > 10]
                    if ids:
                        t0, t1 = times[ids[0]]
                        name = f"{ref}-{ch}.mp3"
                        clip(Path(dirs[ref]) / ch / "audio.mp3", t0 - 0.1, min(t1, t0 + 15) + 0.15, a.out / "media" / name)
                        clips[ref][ch] = name

    chart_keys = [k for k in KEY if k in stats]
    has_chart = chart(stats, [same] + compare, labels, a.out / "media" / "key-measures.png", chart_keys)

    # ---------- comparison page
    b = []
    b.append(f'<p>{len(voices) - 1} voices on the same benchmark text (the first {voices[same]["blocks"][-1]["t1"]:.0f} s of '
             f'chapter {next(iter(voices[same]["chapters"]))[2:]} as the book prepared it), against the reference voice: '
             'the Gemini reading of the whole book. Every number is measured on one-minute blocks. '
             'Distance = how many times the normal wobble a voice sits from Gemini on the same text '
             f'(green under {NEAR:g}: like Gemini; yellow {NEAR:g}-{FAR:g}; red over {FAR:g}). Only numbers that passed the '
             'noise test count (see the table at the end).</p>')
    if desc:
        b.append(f'<h2>The reference voice, in words</h2><div class="desc">{"".join(f"<p>{html.escape(x)}</p>" for x in desc.splitlines() if x.strip())}</div>'
                 f'<p><a href="voice-{ref}.html">The reference profile in numbers</a></p>')
    head = "".join(f"<th>{a_}</th>" for a_ in AREAS)
    b.append(f'<h2>Distance to Gemini</h2><table><tr><th class="l">voice</th><th>overall (median of areas)</th><th>mean of areas</th>{head}'
             '<th>stress suspects per 1000 words (95 % CI)</th><th>render speed (x real time, 3 shared CPUs, other jobs running)</th></tr>')
    for v in [same] + compare:
        d = dist[v]
        cells = "".join(f'<td class="{zcls(d["areas"].get(x, math.nan))}">{fmt("", d["areas"].get(x, math.nan))}</td>' for x in AREAS)
        s = srate[v]
        r = voices[v].get("render") or {}
        b.append(f'<tr><td class="l"><a href="voice-{v}.html">{html.escape(labels[v])}</a></td>'
                 f'<td class="{zcls(d["overall"])}"><b>{fmt("", d["overall"])}</b></td><td class="{zcls(d["mean"])}">{fmt("", d["mean"])}</td>{cells}'
                 f'<td>{s["rate"]:.1f} ({s["lo"]:.1f}-{s["hi"]:.1f}), {s["suspects"]}/{s["tested"]}</td>'
                 f'<td>{r.get("speed_x", "–")}</td></tr>')
    s = srate[ref]
    b.append(f'<tr><td class="l"><a href="voice-{ref}.html">{labels[ref]}</a></td><td colspan="{len(AREAS) + 2}" class="dim">reference</td>'
             f'<td>{s["rate"]:.2f} ({s["lo"]:.2f}-{s["hi"]:.2f}), {s["suspects"]}/{s["tested"]}</td><td>–</td></tr></table>')
    if a.note:
        b.append(a.note.read_text(encoding="utf-8"))
    b.append("<p>Gemini on the benchmark text is the yardstick, so its own distance is 0. "
             "The stress check cannot judge homographs that the dictionary allows both ways "
             "(e.g. <i>attacchino</i>): those need an ear or a listening model.</p>")
    if clips:
        b.append("<h2>The same lines</h2><table><tr><th class='l'>voice</th>" + "".join(f"<th>{c}</th>" for c in clip_ids) + "</tr>")
        for v in [same] + compare:
            b.append(f'<tr><td class="l">{html.escape(labels[v])}</td>' + "".join(
                f'<td><audio controls preload="none" src="media/{clips[v][c]}"></audio></td>' if c in clips[v] else "<td>–</td>"
                for c in clip_ids) + "</tr>")
        b.append("</table>")
    if has_chart:
        b.append('<h2>Key numbers</h2><p>Grey band: Gemini over the book (10th-90th percentile of chapters), grey line '
                 'its median; dots: each voice on the benchmark text, whiskers one block SD.</p><img src="media/key-measures.png">')
    b.append(key_table(stats, [same] + compare, labels))
    b.append(noise_table(stats, labels, same))
    b.append(method_note(voices, ref, same, stats))
    (a.out / "index.html").write_text(page(a.title, "".join(b)), encoding="utf-8")

    # ---------- per voice
    for v in [same] + compare:
        (a.out / f"voice-{v}.html").write_text(voice_page(a, v, voices, stats, dist[v], srate[v], clips.get(v, {}), labels, same),
                                               encoding="utf-8")
    (a.out / f"voice-{ref}.html").write_text(ref_page(a, ref, voices, stats, srate[ref], clips.get(ref, {}), desc),
                                             encoding="utf-8")
    summary = {"useful": useful, "distances": dist, "stress": {v: {k: x for k, x in s.items() if k != "words"} for v, s in srate.items()},
               "stats": stats}
    (a.out / "summary.json").write_text(json.dumps(summary, indent=1, default=float), encoding="utf-8")
    print(f"{len(stats)} numbers, {len(useful)} useful; pages in {a.out}")
    return 0


def key_table(stats: dict, vs: list[str], labels: dict) -> str:
    rows = ['<h2>The numbers a person reads</h2><table><tr><th class="l">number</th><th>Gemini book: median (10th-90th pct of chapters)</th>'
            + "".join(f"<th>{html.escape(labels[v])}</th>" for v in vs) + '<th class="l">noise test</th></tr>']
    area = None
    for k in KEY:
        if k not in stats:
            continue
        st = stats[k]
        if st["area"] != area:
            area = st["area"]
            rows.append(f'<tr><th class="l" colspan="{len(vs) + 3}">{area}</th></tr>')
        cells = "".join(f'<td class="{zcls(st["voice"][v]["z"]) if st["verdict"].startswith("useful") else "dim"}">'
                        f'{fmt(k, st["voice"][v]["mean"])}</td>' for v in vs)
        rows.append(f'<tr><td class="l">{html.escape(KEY[k][1])}</td><td>{fmt(k, st["ref_med"])} ({fmt(k, st["ref_p10"])}-{fmt(k, st["ref_p90"])})</td>'
                    f'{cells}<td class="l">{st["verdict"]}</td></tr>')
    rows.append("</table>")
    return "".join(rows)


def noise_table(stats: dict, labels: dict, same: str) -> str:
    n_use = sum(1 for s in stats.values() if s["verdict"].startswith("useful"))
    rows = [f'<details><summary><b>Noise test</b>: {n_use} of {len(stats)} numbers useful (all numbers, with their spreads)</summary>'
            '<p>sd chapters: how much the number moves between chapters of the Gemini book. sd within: between one-minute '
            'blocks of the same voice. sd between: between voices (corrected for block noise). Text shift: how far Gemini on '
            'the benchmark text sits from its book median, in chapter SDs (large = the benchmark text itself moves the number).</p>'
            '<table><tr><th class="l">number</th><th class="l">area</th><th>sd chapters</th><th>sd within</th><th>sd between</th>'
            '<th>F</th><th>p</th><th>text shift</th><th class="l">verdict</th></tr>']
    for k, st in sorted(stats.items(), key=lambda kv: (AREAS.index(kv[1]["area"]), kv[0])):
        rows.append(f'<tr><td class="l">{html.escape(KEY[k][1] if k in KEY else k[2:])}</td><td class="l">{st["area"]}</td>'
                    f'<td>{st["ref_ch_sd"]:.3g}</td><td>{st.get("sd_within", math.nan):.3g}</td><td>{st.get("sd_between", math.nan):.3g}</td>'
                    f'<td>{st.get("F", math.nan):.3g}</td><td>{st.get("p", math.nan):.2g}</td><td>{st["text_shift_z"]:.1f}</td>'
                    f'<td class="l">{st["verdict"]}: {st["why"]}</td></tr>')
    rows.append("</table></details>")
    return "".join(rows)


def method_note(voices: dict, ref: str, same: str, stats: dict) -> str:
    ver = voices[ref].get("versions", {})
    renders = []
    for v, d in voices.items():
        r = d.get("render")
        if r:
            lic = LICENCES.get(r["engine"], "")
            renders.append(f'<li>{html.escape(v)}: {html.escape(json.dumps(r["versions"]))}, {r["threads"]} threads, '
                           f'{r["audio_s"]:.0f} s audio in {r["wall_s"]:.0f} s (+{r["load_s"]:.0f} s load). {html.escape(lic)}</li>')
    nch = next(iter(stats.values()))["n_ch"] if stats else 0
    drop = voices[ref].get("dropped")
    dropped = (f'<li>Left out of the reference: {", ".join(drop)}.</li>' if drop else "")
    return (f'<details><summary><b>Method, versions, licences</b></summary><ul>{dropped}'
            f'<li>Reference: {html.escape(ref)}, {len(voices[ref]["blocks"])} blocks in {len(voices[ref]["chapters"])} chapters '
            f'({nch} with at least {MIN_BLOCKS} blocks count for the chapter spread). {html.escape(LICENCES["gemini"])}</li>'
            f'<li>Blocks: whole lines, at least {voices[ref]["block_s"]:.0f} s. Pauses: gaps of at least {voices[ref]["pause_s"]} s '
            'between two aligned words inside a line (letter aligner MMS_FA, 20 ms frames); pauses between lines are made by the '
            'pipeline and not counted. Local voices: one engine call per line, the book pipeline\'s clean-up and level matching, '
            '0.25 s between lines, MP3 32 kbit/s like the book.</li>'
            f'<li>Measuring tools: {html.escape(json.dumps(ver))}. openSMILE 2.6.0 eGeMAPS v02 (audEERING research licence: '
            'private use only, optional install). UTMOS22 strong (SpeechMOS 1.2.0, MIT), DNSMOS P.835/P.808 (DNS-Challenge '
            'commit 591184a, MIT code, CC BY 4.0), Distill-MOS 0.9.1 (MIT): trained on English ratings, so they rank voices '
            'against each other here, not as absolute scores; three 9 s windows per block.</li>'
            f'<li>Noise test: one-way ANOVA over the voices on the benchmark text; useful when the spread between voices beats '
            f'Gemini\'s chapter-to-chapter SD and p &lt; {P_MAX:g}; "per minute" when it also beats the block-to-block spread.</li>'
            + "".join(renders) + "</ul></details>")


def voice_page(a, v, voices, stats, dist, srate, clips, labels, same) -> str:
    r = voices[v].get("render") or {}
    b = [f'<p><a href="index.html">Comparison</a> · reference: <a href="voice-{a.reference}.html">Gemini, whole book</a></p>']
    if r:
        b.append(f'<p>{html.escape(LICENCES.get(r["engine"], ""))}. Rendered here on the CPU: {r["audio_s"]:.0f} s of audio in '
                 f'{r["wall_s"]:.0f} s ({r["speed_x"]} x real time, {r["threads"]} threads), versions {html.escape(json.dumps(r["versions"]))}.</p>')
    else:
        b.append("<p>The Gemini reading of the same lines, cut from the finished book audio.</p>")
    b.append(f'<p>Overall distance to Gemini on the same text: <b class="{zcls(dist["overall"])}">{fmt("", dist["overall"])}</b>; '
             + ", ".join(f'{x} {fmt("", dist["areas"][x])}' for x in AREAS if x in dist["areas"]) + ".</p>")
    if clips:
        b.append("<p>" + "".join(f'{c}: <audio controls preload="none" src="media/{n}"></audio>' for c, n in clips.items()) + "</p>")
    words = ", ".join(f"{w} ×{n}" if n > 1 else w for w, n in srate["words"].most_common()) or "none"
    b.append(f'<p>Stress check (stress rule S): {srate["suspects"]} suspects in {srate["tested"]} tested words '
             f'({srate["rate"]:.1f} per 1000, 95 % CI {srate["lo"]:.1f}-{srate["hi"]:.1f}): {html.escape(words)}.</p>')
    rows = ['<table><tr><th class="l">number</th><th>this voice (block SD)</th><th>Gemini, same text</th>'
            '<th>Gemini book: median (10th-90th pct of chapters)</th><th>distance</th><th class="l">noise test</th></tr>']
    for k in KEY:
        if k not in stats or v not in stats[k]["voice"]:
            continue
        st = stats[k]
        g, s0 = st["voice"][v], st["voice"][same]
        ok = st["verdict"].startswith("useful")
        rows.append(f'<tr><td class="l">{html.escape(KEY[k][1])}</td><td>{fmt(k, g["mean"])} ({fmt(k, g["sd"])})</td>'
                    f'<td>{fmt(k, s0["mean"])}</td><td>{fmt(k, st["ref_med"])} ({fmt(k, st["ref_p10"])}-{fmt(k, st["ref_p90"])})</td>'
                    f'<td class="{zcls(g["z"]) if ok else "dim"}">{fmt("", g["z"])}</td><td class="l">{st["verdict"]}</td></tr>')
    rows.append("</table>")
    b.append("".join(rows))
    return page(f"{a.title}: {labels[v]}", "".join(b))


def ref_page(a, ref, voices, stats, srate, clips, desc) -> str:
    b = ['<p><a href="index.html">Comparison</a></p>']
    if desc:
        b.append('<div class="desc">' + "".join(f"<p>{html.escape(x)}</p>" for x in desc.splitlines() if x.strip()) + "</div>")
    if clips:
        b.append("<p>" + "".join(f'{c}: <audio controls preload="none" src="media/{n}"></audio>' for c, n in clips.items()) + "</p>")
    b.append(f'<p>Stress check over the book: {srate["suspects"]} suspects in {srate["tested"]} tested words '
             f'({srate["rate"]:.2f} per 1000, 95 % CI {srate["lo"]:.2f}-{srate["hi"]:.2f}).</p>')
    rows = ['<table><tr><th class="l">number</th><th>median of chapters</th><th>10th-90th pct of chapters</th>'
            '<th>chapter SD</th><th>10th-90th pct of one-minute blocks</th><th class="l">noise test</th></tr>']
    for k, st in sorted(stats.items(), key=lambda kv: (kv[0] not in KEY, AREAS.index(kv[1]["area"]),
                                                       list(KEY).index(kv[0]) if kv[0] in KEY else 0, kv[0])):
        rows.append(f'<tr><td class="l">{html.escape(KEY[k][1] if k in KEY else k[2:])}</td><td>{fmt(k, st["ref_med"])}</td>'
                    f'<td>{fmt(k, st["ref_p10"])}-{fmt(k, st["ref_p90"])}</td><td>{fmt(k, st["ref_ch_sd"])}</td>'
                    f'<td>{fmt(k, st["ref_block_p10"])}-{fmt(k, st["ref_block_p90"])}</td><td class="l">{st["verdict"]}</td></tr>')
    rows.append("</table>")
    b.append("".join(rows))
    return page(f"{a.title}: reference profile (Gemini, whole book)", "".join(b))
