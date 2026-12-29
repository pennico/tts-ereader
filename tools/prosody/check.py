"""Measure a read-along chapter: word/letter alignment, syllable prosody, seams, Whisper.

    check.py measure CHAPTER_DIR --lexicon LEX.json --out OUT.json [--whisper]

CHAPTER_DIR is a book-daily work/chNNN folder (chNNN.xhtml, chNNN.smil,
audio.mp3, batches.json). Nothing is judged here; report.py turns the
measurements into a list of suspects, so thresholds can change without
re-measuring.

Per word with a known stress (stress.py): for every syllable the vowel's
duration, highest pitch (semitones re 100 Hz) and loudest intensity (dB),
taken on the stretch from the vowel's first letter to the next letter that is
not a vowel (CTC letter alignment, MMS_FA, 20 ms frames).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pins
from stress import VOWELS, espeak_stress, expected, plain

SR = 16000
FRAME = 320 / SR  # MMS_FA emission frame (s)
WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")


# ---------------------------------------------------------------- inputs

def load_lines(ch: Path) -> list[dict]:
    """Read-along lines: id, text, begin, end (s), in reading order."""
    name = ch.name
    xhtml = (ch / f"{name}.xhtml").read_text(encoding="utf-8")
    texts = {}
    for m in re.finditer(r'<span[^>]*\bid="(mo-\d+)"[^>]*>(.*?)</span>', xhtml, re.S):
        texts[m.group(1)] = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
    smil = (ch / f"{name}.smil").read_text(encoding="utf-8")
    lines = []
    for m in re.finditer(r'#(mo-\d+)"/><audio[^>]*clipBegin="([\d.]+)s" clipEnd="([\d.]+)s"', smil):
        mid = m.group(1)
        lines.append({"id": mid, "text": texts.get(mid, ""),
                      "begin": float(m.group(2)), "end": float(m.group(3))})
    return lines


def batch_starts(ch: Path, n_lines: int) -> list[int]:
    """Line indexes where a new Gemini request (batch) starts, first excluded."""
    p = ch / "batches.json"
    if not p.exists():
        return []
    counts = json.loads(p.read_text()).get("counts") or []
    starts, k = [], 0
    for c in counts[:-1]:
        k += c
        if k < n_lines:
            starts.append(k)
    return starts


def decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR),
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def words_of(text: str) -> list[str]:
    # elisions (all’indimenticabile) become two words; letters only
    return WORD_RE.findall(text.replace("’", " ").replace("'", " "))


# ---------------------------------------------------------------- alignment

class Aligner:
    def __init__(self):
        import torch
        import torchaudio
        self.torch = torch
        bundle = torchaudio.pipelines.MMS_FA
        self.dev = "mps" if torch.backends.mps.is_available() else "cpu"
        if self.dev == "cpu" and os.environ.get("PROSODY_THREADS"):
            torch.set_num_threads(int(os.environ["PROSODY_THREADS"]))
        # pinned checkpoint, verified before loading, unpickled without code (pins.py)
        ckpt = pins.mms_fa_checkpoint()
        self.model = bundle.get_model(with_star=False, dl_kwargs=pins.mms_fa_dl_kwargs(ckpt)).to(self.dev).eval()
        self.tokenizer = bundle.get_tokenizer()
        self.aligner = bundle.get_aligner()

    def align(self, audio: np.ndarray, words: list[str]):
        """Per word: list of (start_frame, end_frame, score) per letter, or None on failure."""
        torch = self.torch
        norm = [plain(w).lower() for w in words]
        with torch.inference_mode():
            x = torch.from_numpy(audio).unsqueeze(0).to(self.dev)
            em, _ = self.model(x)
            em = em.cpu()
        try:
            spans = self.aligner(em[0], self.tokenizer(norm))
        except Exception:  # transcript longer than audio, etc.
            return None
        return [[(s.start, s.end, float(s.score)) for s in w] for w in spans]


# ---------------------------------------------------------------- prosody

class Prosody:
    def __init__(self, audio: np.ndarray):
        import parselmouth
        snd = parselmouth.Sound(audio.astype(np.float64), sampling_frequency=SR)
        pitch = snd.to_pitch_ac(time_step=0.01, pitch_floor=60, pitch_ceiling=500)
        self.pt = pitch.xs()
        f0 = pitch.selected_array["frequency"]
        self.st = np.where(f0 > 0, 12 * np.log2(np.maximum(f0, 1e-9) / 100.0), np.nan)
        inten = snd.to_intensity(minimum_pitch=60, time_step=0.01)
        self.it = inten.xs()
        self.db = inten.values[0]

    @staticmethod
    def _win(xs, vals, t0, t1):
        m = (xs >= t0) & (xs <= t1)
        return vals[m]

    def peak_st(self, t0, t1):
        v = self._win(self.pt, self.st, t0, t1)
        v = v[~np.isnan(v)]
        return float(v.max()) if v.size else None

    def peak_db(self, t0, t1):
        v = self._win(self.it, self.db, t0, t1)
        return float(v.max()) if v.size else None

    def median_st(self, t0, t1):
        v = self._win(self.pt, self.st, t0, t1)
        v = v[~np.isnan(v)]
        return float(np.median(v)) if v.size >= 5 else None

    def median_db(self, t0, t1):
        v = self._win(self.it, self.db, t0, t1)
        v = v[v > np.nanmax(self.db) - 35] if v.size else v
        return float(np.median(v)) if v.size >= 5 else None


def syllable_features(word: str, letters, t_line: float, next_start: float | None,
                      pros: Prosody, sylls: list[str]):
    """Per syllable: vowel start/end (s), duration, peak st, peak dB."""
    p = plain(word).lower()
    if "".join(sylls) != p or len(letters) != len(p):
        return None
    starts = [t_line + a * FRAME for a, _, _ in letters]
    ends_hard = [t_line + b * FRAME for _, b, _ in letters]
    out, k = [], 0
    for s in sylls:
        idx = range(k, k + len(s))
        vow = [i for i in idx if p[i] in VOWELS]
        k += len(s)
        if not vow:
            return None
        v0 = starts[vow[0]]
        nxt = vow[-1] + 1
        if nxt < len(p):
            v1 = starts[nxt]
        else:  # word-final vowel: up to the next word, at most 250 ms
            v1 = min(next_start if next_start else ends_hard[-1] + 0.25, ends_hard[-1] + 0.25)
        v1 = max(v1, v0 + FRAME)
        out.append({"syl": s, "t0": round(v0, 3), "t1": round(v1, 3), "dur": round(v1 - v0, 3),
                    "st": pros.peak_st(v0, v1), "db": pros.peak_db(v0, v1)})
    return out


# ---------------------------------------------------------------- whisper

def whisper_words(audio_path: Path, model: str) -> list[dict]:
    """Word timings from Whisper large-v3-turbo: mlx-whisper on a Mac,
    faster-whisper (CPU, int8) elsewhere, e.g. on the server, at the
    pinned revision from a verified local folder (pins.py)."""
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"  # before huggingface_hub is imported
    try:
        import mlx_whisper
    except ImportError:
        mlx_whisper = None
    out = []
    if mlx_whisper is not None:
        if model == "auto":
            model = "mlx-community/whisper-large-v3-turbo"
        r = mlx_whisper.transcribe(str(audio_path), path_or_hf_repo=model, language="it",
                                   word_timestamps=True, condition_on_previous_text=False)
        for seg in r.get("segments", []):
            for w in seg.get("words", []):
                out.append({"w": w["word"].strip(), "t0": round(w["start"], 2),
                            "t1": round(w["end"], 2)})
        return out
    if model in ("auto", "large-v3-turbo", "turbo"):
        # the pinned revision from a verified local folder, offline (pins.py)
        model = str(pins.whisper_model_dir())
    from faster_whisper import WhisperModel
    threads = int(os.environ.get("PROSODY_THREADS") or 0)
    wm = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=threads)
    segs, _info = wm.transcribe(str(audio_path), language="it", word_timestamps=True,
                                condition_on_previous_text=False)
    for seg in segs:
        for w in seg.words or []:
            out.append({"w": w.word.strip(), "t0": round(w.start, 2), "t1": round(w.end, 2)})
    return out


# ---------------------------------------------------------------- main

def measure(ch: Path, lex: dict, whisper_model: str | None) -> dict:
    lines = load_lines(ch)
    audio = decode(ch / "audio.mp3")
    pros = Prosody(audio)
    al = Aligner()
    all_words = sorted({w.lower() for ln in lines for w in words_of(ln["text"])})
    esp = espeak_stress([w for w in all_words if w not in lex])

    words, line_stats, failed = [], [], []
    for li, ln in enumerate(lines):
        ws = words_of(ln["text"])
        b, e = ln["begin"], ln["end"]
        seg = audio[int(b * SR):int(e * SR)]
        if not ws or seg.size < SR // 5:
            line_stats.append(None)
            continue
        spans = al.align(seg, ws)
        if spans is None:
            failed.append(li)
            line_stats.append(None)
            continue
        n_letters = sum(len(s) for s in spans)
        speech = (spans[-1][-1][1] - spans[0][0][0]) * FRAME
        line_stats.append({"rate": round(n_letters / speech, 2) if speech > 0 else None})
        for wi, (w, sp) in enumerate(zip(ws, spans)):
            t0 = b + sp[0][0] * FRAME
            t1 = b + sp[-1][1] * FRAME
            nxt = b + spans[wi + 1][0][0] * FRAME if wi + 1 < len(ws) else None
            rec = {"line": li, "wi": wi, "w": w, "t0": round(t0, 3), "t1": round(t1, 3),
                   "score": round(float(np.mean([s for *_, s in sp])), 3)}
            ex = expected(w, lex, esp)
            if ex:
                sylls, allowed, src = ex
                feats = syllable_features(w, sp, b, nxt, pros, sylls)
                if feats:
                    rec.update({"allowed": sorted(allowed), "src": src, "syl": feats,
                                "final_before_pause": nxt is None or (nxt - t1) > 0.15})
            words.append(rec)

    # line boundaries: 3 s either side, for the seam check
    bounds = []
    for k in range(1, len(lines)):
        a, c = lines[k - 1], lines[k]
        if line_stats[k - 1] is None or line_stats[k] is None:
            continue
        pa0, pa1 = max(a["begin"], a["end"] - 3), a["end"]
        pb0, pb1 = c["begin"], min(c["end"], c["begin"] + 3)
        bounds.append({"k": k, "gap": round(c["begin"] - a["end"], 3),
                       "st_a": pros.median_st(pa0, pa1), "st_b": pros.median_st(pb0, pb1),
                       "db_a": pros.median_db(pa0, pa1), "db_b": pros.median_db(pb0, pb1),
                       "rate_a": line_stats[k - 1]["rate"], "rate_b": line_stats[k]["rate"]})

    out = {"chapter": ch.name, "lines": lines, "batch_starts": batch_starts(ch, len(lines)),
           "words": words, "bounds": bounds, "align_failed": failed,
           "voice": {"st_median": float(np.nanmedian(pros.st)),
                     "st_p10": float(np.nanpercentile(pros.st, 10)),
                     "st_p90": float(np.nanpercentile(pros.st, 90))}}
    if whisper_model:
        out["whisper"] = whisper_words(ch / "audio.mp3", whisper_model)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("chapter_dir", type=Path)
    m.add_argument("--lexicon", type=Path, required=True)
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--whisper", nargs="?", const="auto", default=None,
                   help="also transcribe with Whisper (default: large-v3-turbo; mlx-whisper "
                        "on a Mac, faster-whisper elsewhere)")
    a = ap.parse_args(argv)
    lex = json.loads(a.lexicon.read_text(encoding="utf-8"))
    res = measure(a.chapter_dir, lex, a.whisper)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    n_st = sum(1 for w in res["words"] if "syl" in w)
    print(f"{res['chapter']}: {len(res['lines'])} lines, {len(res['words'])} words aligned, "
          f"{n_st} with stress measured, {len(res['align_failed'])} lines failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
