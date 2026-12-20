"""Polish applied when a chapter is stitched (C405, owner 2026-12-08/09).

Works on the cached takes as they are (no new requests, the cache is
never changed), so a finished chapter can be rebuilt with it at no cost:

- Join softening. A new Gemini take often starts louder than the
  previous take ended, more than a new line inside one take does
  (Lucidità chapters 1-13, 2026-12-09: median +1.3 to +1.9 dB at joins
  vs 0 to +0.7 dB at line breaks inside a take). Joins are often
  paragraph starts, where a small lift is natural, so only the jump
  above NATURAL_JUMP_DB is taken off (at most MAX_SOFTEN_DB), lowering
  the first seconds of the new take and ramping back to its own level.
- Speed. A few takes are read noticeably faster or slower than the
  rest of the chapter. A take whose speech rate (characters per second
  of speech) is far from the chapter's median is time-stretched towards
  it, at most +/-MAX_STRETCH, pitch unchanged (ffmpeg rubberband, or
  atempo where rubberband is missing).

Pure stdlib + ffmpeg, like audio_clean (Python 3.9 on the owner's Mac).
"""
from __future__ import annotations

import audioop
import math
import shutil
import statistics
import subprocess
import tempfile
import wave
from pathlib import Path

from shared.audio_clean import SPEECH_RMS, THRESH_QUIET, _windows

# Join softening
EDGE_S = 2.0            # speech measured at each side of a boundary
NATURAL_JUMP_DB = 1.0   # a new take (often a new paragraph) may start this much louder
MIN_EXCESS_DB = 0.5     # smaller excess: leave the join alone
MAX_SOFTEN_DB = 2.0
RAMP_S = 2.0            # back to the take's own level over this long
# Speed
MIN_TAKE_CHARS = 60     # shorter takes give no reliable rate
MIN_SPEECH_S = 4.0
PAUSE_MIN_S = 0.15      # silence runs this long are not speech time
OUTLIER_Z = 3.0         # robust z of the take's rate
TARGET_Z = 2.0          # stretched to the edge of the normal band
MIN_SPREAD_FRAC = 0.04  # spread floor: 4 % of the median rate
MAX_STRETCH = 0.10
MIN_STRETCH = 0.03      # a smaller change is not worth the processing


def same_take(a, b) -> bool:
    """True when two segment files were cut from one batch take
    (batch-<key>-NNN.wav with the same key)."""
    na, nb = Path(a).name, Path(b).name
    return (na.startswith("batch-") and nb.startswith("batch-")
            and na.rsplit("-", 1)[0] == nb.rsplit("-", 1)[0])


def group_takes(seg_files) -> list:
    """Indices of seg_files grouped by take, in order."""
    takes = []
    for i, f in enumerate(seg_files):
        if takes and same_take(seg_files[takes[-1][-1]], f):
            takes[-1].append(i)
        else:
            takes.append([i])
    return takes


def _read(path):
    with wave.open(str(path)) as w:
        return w.readframes(w.getnframes()), w.getsampwidth(), w.getframerate()


def _write(path, pcm, width, rate):
    with wave.open(str(path), "w") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(pcm)


def _db(x: float) -> float:
    return 20 * math.log10(x) if x > 0 else -120.0


def _speech_rms(rms, first: bool, seconds: float) -> float:
    """Median RMS of the speech windows in the first (or last) `seconds`
    of speech of a window list (10 ms windows)."""
    speech = [r for r in rms if r > SPEECH_RMS]
    n = int(seconds * 100)
    part = speech[:n] if first else speech[-n:]
    return float(statistics.median(part)) if len(part) >= 20 else 0.0


def edge_levels(pcm, width, rate):
    """(start, end) speech level in dB of one segment."""
    rms, _win = _windows(pcm, width, rate)
    return (_db(_speech_rms(rms, True, EDGE_S)),
            _db(_speech_rms(rms, False, EDGE_S)))


def speech_seconds(pcm, width, rate) -> float:
    """Duration without pauses of PAUSE_MIN_S or more."""
    rms, _win = _windows(pcm, width, rate)
    need = int(PAUSE_MIN_S * 100)
    quiet, run = 0, 0
    for r in rms + [THRESH_QUIET + 1]:
        if r <= THRESH_QUIET:
            run += 1
        else:
            if run >= need:
                quiet += run
            run = 0
    return (len(rms) - quiet) / 100.0


def measure(seg_files, texts):
    """Per take: line indices, chars, speech seconds, rate, and the level
    jump (dB) from the previous take's end to this take's start; plus the
    jumps at line breaks inside takes. texts[i] is the text of line i."""
    takes = group_takes(seg_files)
    levels = []
    out = []
    for idx in takes:
        chars, speech = 0, 0.0
        for i in idx:
            pcm, width, rate = _read(seg_files[i])
            levels.append((i, edge_levels(pcm, width, rate)))
            chars += len(texts[i])
            speech += speech_seconds(pcm, width, rate)
        out.append({"lines": idx, "chars": chars, "speech_s": speech,
                    "rate": chars / speech if speech > 0 else 0.0})
    lv = dict(levels)
    inner = []
    for t, take in enumerate(out):
        idx = take["lines"]
        take["jump_db"] = None
        if t > 0:
            prev_end = lv[out[t - 1]["lines"][-1]][1]
            start = lv[idx[0]][0]
            if prev_end > -100 and start > -100:
                take["jump_db"] = start - prev_end
        for a, b in zip(idx, idx[1:]):
            if lv[a][1] > -100 and lv[b][0] > -100:
                inner.append(lv[b][0] - lv[a][1])
    return out, inner


def plan(takes):
    """Decide, per take, the start softening (dB, >= 0) and the tempo
    factor (1.0 = unchanged; > 1 faster). Returns a list of dicts."""
    rates = [t["rate"] for t in takes
             if t["chars"] >= MIN_TAKE_CHARS and t["speech_s"] >= MIN_SPEECH_S]
    med = statistics.median(rates) if rates else 0.0
    if len(rates) >= 8:
        mad = statistics.median(abs(r - med) for r in rates)
        spread = max(1.4826 * mad, MIN_SPREAD_FRAC * med)
    else:
        spread = 0.0          # too few takes to call any one an outlier
    decisions = []
    for t in takes:
        soften = 0.0
        if t["jump_db"] is not None:
            excess = t["jump_db"] - NATURAL_JUMP_DB
            if excess >= MIN_EXCESS_DB:
                soften = min(excess, MAX_SOFTEN_DB)
        tempo = 1.0
        if (spread and t["chars"] >= MIN_TAKE_CHARS
                and t["speech_s"] >= MIN_SPEECH_S):
            z = (t["rate"] - med) / spread
            if abs(z) >= OUTLIER_Z:
                target = med + math.copysign(TARGET_Z * spread, z)
                tempo = target / t["rate"]
                tempo = min(max(tempo, 1 - MAX_STRETCH), 1 + MAX_STRETCH)
                if abs(tempo - 1) < MIN_STRETCH:
                    tempo = 1.0
        decisions.append({"lines": t["lines"], "soften_db": round(soften, 2),
                          "tempo": round(tempo, 3), "rate": t["rate"],
                          "jump_db": t["jump_db"]})
    return decisions, med


def soften_start(pcm, width, rate, db):
    """Lower the start by `db`, ramping linearly (in dB) to 0 over RAMP_S."""
    step = rate // 100                      # 10 ms blocks
    n_blocks = int(RAMP_S * 100)
    out = []
    for k in range(n_blocks):
        a, b = k * step * width, (k + 1) * step * width
        if a >= len(pcm):
            break
        gain = 10 ** (-db * (1 - k / n_blocks) / 20)
        out.append(audioop.mul(pcm[a:b], width, gain))
    out.append(pcm[n_blocks * step * width:])
    return b"".join(out)


def _ffmpeg():
    return shutil.which("ffmpeg")


def stretch(pcm, width, rate, tempo):
    """Time-stretch raw PCM by `tempo` (pitch kept). Returns the PCM, or
    the input unchanged when ffmpeg is missing or fails."""
    exe = _ffmpeg()
    if not exe or width != 2:
        return pcm
    for filt in (f"rubberband=tempo={tempo:.4f}", f"atempo={tempo:.4f}"):
        cmd = [exe, "-v", "error", "-f", "s16le", "-ar", str(rate),
               "-ac", "1", "-i", "pipe:0", "-af", filt,
               "-f", "s16le", "-ar", str(rate), "-ac", "1", "pipe:1"]
        try:
            res = subprocess.run(cmd, input=pcm, capture_output=True,
                                 timeout=120, check=True)
        except (subprocess.SubprocessError, OSError):
            continue
        if res.stdout:
            return res.stdout[:len(res.stdout) // width * width]
    return pcm


def polish(seg_files, texts, workdir=None, log=print):
    """Apply the plan to a chapter's segments. Returns (files, summary,
    tmpdir): files are the paths to stitch (polished copies in tmpdir
    for changed lines, the cached files otherwise); remove tmpdir after
    stitching (None when nothing changed)."""
    takes, inner = measure(seg_files, texts)
    decisions, med = plan(takes)
    files = list(seg_files)
    tmp = None
    softened, retimed = 0, []
    for d in decisions:
        if not d["soften_db"] and d["tempo"] == 1.0:
            continue
        if tmp is None:
            tmp = Path(tempfile.mkdtemp(prefix="polish-", dir=workdir))
        for n, i in enumerate(d["lines"]):
            pcm, width, rate = _read(seg_files[i])
            if d["tempo"] != 1.0:
                pcm = stretch(pcm, width, rate, d["tempo"])
            if n == 0 and d["soften_db"]:
                pcm = soften_start(pcm, width, rate, d["soften_db"])
            dest = tmp / f"{i:04d}.wav"
            _write(dest, pcm, width, rate)
            files[i] = dest
        softened += bool(d["soften_db"])
        if d["tempo"] != 1.0:
            retimed.append(d["tempo"])
    summary = {"takes": len(takes), "softened": softened,
               "retimed": retimed, "median_rate": round(med, 2),
               "inner_jump_db": (round(statistics.median(inner), 2)
                                 if inner else None)}
    log(f"  polish: {len(takes)} takes, {softened} join(s) softened, "
        f"{len(retimed)} take(s) re-timed"
        + (f" ({', '.join(f'x{t:.2f}' for t in retimed)})" if retimed else ""))
    return files, summary, tmp
