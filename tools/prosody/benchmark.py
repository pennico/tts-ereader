"""Voice benchmark: numbers that say how a reading sounds, per voice, against a reference.

    benchmark.py lines   MEASURE.json --first N --out LINES.json
    benchmark.py cut     WORK_DIR MEASURE.json --first N --out VOICE_DIR --measure-out M.json
    benchmark.py measure VOICE_DIR --measure-dir M --voice NAME --out FEATURES.json
    benchmark.py report  FEATURES.json [...] --reference NAME --out REPORT_DIR

A reading is cut into blocks of about one minute (whole lines). Every block gets:

  t.*  pace and pauses, from check.py's letter alignment (words and their times):
       speaking rate, articulation rate, pauses inside lines (between-line pauses
       are made by the pipeline, so they are not counted), pauses at commas, and
       the aligner's confidence
  s.*  stress, from report.py's stress rule (S): how often the syllable that
       should be stressed beats its neighbours, and suspects per 1000 words
  e.*  openSMILE eGeMAPS v02 functionals (88: pitch, loudness, rhythm, voice
       quality, spectrum); optional install, see README
  n.*  naturalness scores on 9 s windows: UTMOS22 strong, DNSMOS P.835 + P.808,
       Distill-MOS; all trained on English ratings, so they rank voices against
       each other rather than give an absolute score

report.py's noise test then asks of every number whether it moves more between
chapters of the reference voice than between voices; those are reported as not
useful and left out of the comparison (see README "Voice benchmark").
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from stress import syllabify  # noqa: E402

SR = 16000
BLOCK_S = 60.0      # target block length (s): whole lines until at least this long
PAUSE_S = 0.2       # a gap between two words inside a line at least this long is a pause
WIN_S = 9.01        # DNSMOS input length; the other scorers get the same windows
WINDOWS = 3         # naturalness windows per block (evenly spaced)
WORD_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")
STOP = set(".?!…")
COMMA = set(",;:—–()")

# pinned model files (sha256), checked before use
MODELS = {
    "utmos22": ("utmos22/utmos22_strong_step7459_v1.pt",
                "38aa51ab79e2a4e09a1449758a4b37e9cbb2e8235a49662a732d33a9ba1e9bff"),
    "speechmos": ("utmos22/SpeechMOS-v1.2.0.tar.gz",
                  "bd1af5a61d122b4e0c20d83ceefb941c8bde0e5f44d1cea7ec0fdbfae9b03754"),
    "dnsmos": ("dnsmos/sig_bak_ovr.onnx",
               "269fbebdb513aa23cddfbb593542ecc540284a91849ac50516870e1ac78f6edd"),
    "dnsmos_p808": ("dnsmos/model_v8.onnx",
                    "9246480c58567bc6affd4200938e77eef49468c8bc7ed3776d109c07456f6e91"),
}


# ---------------------------------------------------------------- helpers

def decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR),
                          "-f", "f32le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pinned(models_dir: Path, key: str) -> Path:
    rel, want = MODELS[key]
    p = models_dir / rel
    if not p.exists():
        raise FileNotFoundError(f"{p} missing (see README: Voice benchmark, model files)")
    got = sha256(p)
    if got != want:
        raise ValueError(f"{p}: sha256 {got} is not the pinned {want}")
    return p


def punct_after(text: str) -> list[str]:
    """For each word as check.words_of() splits it: 'stop', 'comma' or '' for what follows it."""
    t = text.replace("’", " ").replace("'", " ")
    ms = list(WORD_RE.finditer(t))
    out = []
    for i, m in enumerate(ms):
        tail = t[m.end():ms[i + 1].start()] if i + 1 < len(ms) else t[m.end():]
        out.append("stop" if any(c in STOP for c in tail) else "comma" if any(c in COMMA for c in tail) else "")
    return out


def make_blocks(lines: list[dict], block_s: float = BLOCK_S) -> list[tuple[int, int]]:
    """Consecutive lines (index ranges [i0, i1)) of at least block_s seconds; a short
    last block joins the one before it."""
    idx = [i for i, ln in enumerate(lines) if ln["text"].strip() and ln["end"] > ln["begin"]]
    blocks, start = [], None
    for i in idx:
        if start is None:
            start = i
        if lines[i]["end"] - lines[start]["begin"] >= block_s:
            blocks.append((start, i + 1))
            start = None
    if start is not None:
        if blocks and lines[idx[-1]]["end"] - lines[start]["begin"] < block_s / 2:
            blocks[-1] = (blocks[-1][0], idx[-1] + 1)
        else:
            blocks.append((start, idx[-1] + 1))
    return blocks


# ---------------------------------------------------------------- t.* and s.*

def timing_features(lines: list[dict], words: list[dict], i0: int, i1: int) -> dict:
    by_line = collections.defaultdict(list)
    for w in words:
        if i0 <= w["line"] < i1:
            by_line[w["line"]].append(w)
    n_words = n_syl = 0
    span = paused = 0.0
    pauses, stop_gaps, scores = [], [], []
    commas = commas_paused = plain = plain_paused = 0
    for li, ws in by_line.items():
        ws.sort(key=lambda w: w["wi"])
        marks = punct_after(lines[li]["text"])
        n_words += len(ws)
        n_syl += sum(len(syllabify(w["w"])) for w in ws)
        scores += [w["score"] for w in ws]
        span += max(ws[-1]["t1"] - ws[0]["t0"], 0.0)
        for a, b in zip(ws, ws[1:]):
            gap = max(b["t0"] - a["t1"], 0.0)
            mark = marks[a["wi"]] if a["wi"] < len(marks) else ""
            if gap >= PAUSE_S:
                pauses.append(gap)
                paused += gap
            if mark == "stop":
                stop_gaps.append(gap)
            elif mark == "comma":
                commas += 1
                commas_paused += gap >= PAUSE_S
            else:
                plain += 1
                plain_paused += gap >= PAUSE_S
    if not n_words or span <= 0:
        return {}
    nan = float("nan")
    return {
        "t.rate_wpm": 60.0 * n_words / span,
        "t.artic_syl_s": n_syl / max(span - paused, 1e-6),
        "t.pauses_per_100w": 100.0 * len(pauses) / n_words,
        "t.pause_med_s": float(np.median(pauses)) if pauses else nan,
        "t.comma_pause_pct": 100.0 * commas_paused / commas if commas else nan,
        "t.stop_gap_s": float(np.median(stop_gaps)) if stop_gaps else nan,
        "t.plain_pause_pct": 100.0 * plain_paused / plain if plain else nan,
        "t.align_score": float(np.mean(scores)),
        "_words": n_words,
    }


def stress_of(m: dict) -> tuple[list[dict], list[dict], dict]:
    """report.py's stress rule on one measured chapter: per-word scores, suspects
    (after dropping words where the dictionaries disagree), chapter summary."""
    import report
    st_s, info = report.stress_suspects(m)
    st_s, disputed = report.drop_disputed(st_s)
    return info["scored"], st_s, {"tested": info["tested"], "suspects": len(st_s), "disputed": len(disputed),
                                  "suspect_words": [s["w"] for s in st_s]}


def stress_features(scored: list[dict], suspects: list[dict], t0: float, t1: float) -> dict:
    cs = [s["c"] for s in scored if t0 <= s["t0"] < t1]
    if not cs:
        return {}
    n_s = sum(1 for s in suspects if t0 <= s["t0"] < t1)
    return {"s.wins_pct": 100.0 * sum(c > 0 for c in cs) / len(cs),
            "s.contrast_med": float(np.median(cs)),
            "s.suspects_per_1k": 1000.0 * n_s / len(cs),
            "_tested": len(cs)}


# ---------------------------------------------------------------- e.* and n.*

def safe_extract(tgz: Path, dst: Path):
    """Unpack a tarball of plain files and folders that all stay inside dst."""
    import tarfile
    root = dst.resolve()
    with tarfile.open(tgz) as t:
        for mem in t.getmembers():
            if not (mem.isfile() or mem.isdir()) or not (root / mem.name).resolve().is_relative_to(root):
                raise ValueError(f"{tgz}: unexpected member {mem.name}")
        t.extractall(dst)


class Egemaps:
    """openSMILE eGeMAPS v02 functionals (audEERING research licence: private,
    non-commercial use; an optional install, never a dependency)."""

    def __init__(self):
        import opensmile
        self.smile = opensmile.Smile(feature_set=opensmile.FeatureSet.eGeMAPSv02,
                                     feature_level=opensmile.FeatureLevel.Functionals)
        self.version = opensmile.__version__

    def __call__(self, x: np.ndarray) -> dict:
        df = self.smile.process_signal(x, SR)
        return {f"e.{k}": float(v) for k, v in df.iloc[0].items()}


class Naturalness:
    """UTMOS22 strong (MIT), DNSMOS P.835 + P.808 (MIT code; ONNX from the
    DNS-Challenge repo, CC BY 4.0) and Distill-MOS (MIT), all on 16 kHz windows."""

    def __init__(self, models_dir: Path, threads: int):
        import onnxruntime as ort
        import torch
        self.torch = torch
        torch.set_num_threads(threads)
        tgz = pinned(models_dir, "speechmos")
        # unpacked fresh from the checked tarball into a folder named by its hash
        dst = tgz.parent / ("speechmos-" + MODELS["speechmos"][1][:12])
        src = dst / "SpeechMOS-1.2.0"
        if not src.exists():
            safe_extract(tgz, dst)
        sys.path.insert(0, str(src))
        from speechmos.utmos22.strong.model import UTMOS22Strong
        self.utmos = UTMOS22Strong()
        self.utmos.load_state_dict(torch.load(pinned(models_dir, "utmos22"), map_location="cpu"))
        self.utmos.eval()
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        self.dns = ort.InferenceSession(str(pinned(models_dir, "dnsmos")), so)
        self.p808 = ort.InferenceSession(str(pinned(models_dir, "dnsmos_p808")), so)
        import distillmos
        self.distill = distillmos.ConvTransformerSQAModel().eval()
        from importlib.metadata import version
        self.versions = {"speechmos": "1.2.0", "distillmos": version("distillmos"),
                         "onnxruntime": ort.__version__, "torch": torch.__version__}

    def _dnsmos(self, x: np.ndarray) -> tuple[float, float, float, float]:
        import librosa
        sig, bak, ovr = self.dns.run(None, {"input_1": x[np.newaxis, :].astype(np.float32)})[0][0]
        mel = librosa.feature.melspectrogram(y=x[:-160], sr=SR, n_fft=321, hop_length=160, n_mels=120)
        mel = ((librosa.power_to_db(mel, ref=np.max) + 40) / 40).T
        p808 = self.p808.run(None, {"input_1": mel[np.newaxis].astype(np.float32)})[0][0][0]
        # DNS-Challenge dnsmos_local.py calibration (non-personalised model)
        sig = np.poly1d([-0.08397278, 1.22083953, 0.0052439])(sig)
        bak = np.poly1d([-0.13166888, 1.60915514, -0.39604546])(bak)
        ovr = np.poly1d([-0.06766283, 1.11546468, 0.04602535])(ovr)
        return float(sig), float(bak), float(ovr), float(p808)

    def __call__(self, wins: list[np.ndarray]) -> dict:
        if not wins:
            return {}
        torch = self.torch
        with torch.no_grad():
            batch = torch.from_numpy(np.stack(wins).astype(np.float32))
            ut = self.utmos(batch, SR).reshape(-1).tolist()
            dm = self.distill(batch).reshape(-1).tolist()
        dn = np.array([self._dnsmos(w) for w in wins])
        return {"n.utmos": float(np.mean(ut)), "n.distillmos": float(np.mean(dm)),
                "n.dnsmos_sig": float(dn[:, 0].mean()), "n.dnsmos_bak": float(dn[:, 1].mean()),
                "n.dnsmos_ovrl": float(dn[:, 2].mean()), "n.dnsmos_p808": float(dn[:, 3].mean())}


def windows(audio: np.ndarray, t0: float, t1: float, k: int = WINDOWS) -> list[np.ndarray]:
    n = int(WIN_S * SR)
    a, b = int(t0 * SR), min(int(t1 * SR), audio.size)
    if b - a < n:
        return []
    k = max(1, min(k, (b - a) // n))
    starts = np.linspace(a, b - n, k).astype(int) if k > 1 else [a + (b - a - n) // 2]
    return [audio[s:s + n] for s in starts]


# ---------------------------------------------------------------- commands

def cmd_lines(a) -> int:
    m = json.loads(a.measure.read_text(encoding="utf-8"))
    lines = [{"id": ln["id"], "text": ln["text"]} for ln in m["lines"][:a.first] if ln["text"].strip()]
    a.out.write_text(json.dumps(lines, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"{len(lines)} lines, {sum(len(x['text']) for x in lines)} characters", file=sys.stderr)
    return 0


def cmd_cut(a) -> int:
    """The reference voice on the benchmark text: the first N lines of a book
    chapter (its audio, read-along files and alignment), so it is measured exactly
    like the local voices."""
    m = json.loads(a.measure.read_text(encoding="utf-8"))
    ch = m["chapter"]
    lines = m["lines"][:a.first]
    end = lines[-1]["end"]
    dst = a.out / ch
    dst.mkdir(parents=True, exist_ok=True)
    src = a.work_dir / ch
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src / "audio.mp3"), "-t", f"{end + 0.3:.3f}",
                    "-c", "copy", str(dst / "audio.mp3")], check=True)
    keep = {ln["id"] for ln in lines}
    smil = (src / f"{ch}.smil").read_text(encoding="utf-8")
    pars = [p for p in re.findall(r"\s*<par [^\n]*?</par>", smil) if re.search(r'#(mo-\d+)"', p).group(1) in keep]
    head, _, _ = smil.partition("<par ")
    (dst / f"{ch}.smil").write_text(head.rstrip() + "".join(pars) + "\n</body>\n</smil>\n", encoding="utf-8")
    shutil.copy(src / f"{ch}.xhtml", dst / f"{ch}.xhtml")
    n = len(lines)
    sub = dict(m, lines=lines, words=[w for w in m["words"] if w["line"] < n],
               bounds=[b for b in m["bounds"] if b["k"] < n],
               batch_starts=[k for k in m.get("batch_starts", []) if k < n],
               align_failed=[k for k in m.get("align_failed", []) if k < n])
    sub.pop("whisper", None)
    a.measure_out.parent.mkdir(parents=True, exist_ok=True)
    a.measure_out.write_text(json.dumps(sub, ensure_ascii=False), encoding="utf-8")
    print(f"{ch}: {n} lines, {end:.0f} s", file=sys.stderr)
    return 0


def cmd_measure(a) -> int:
    chapters = sorted(p.stem for p in a.measure_dir.glob("ch*.json"))
    if a.chapters:
        chapters = [c for c in chapters if c in set(a.chapters.split(","))]
    ege = None
    if not a.no_egemaps:
        try:
            ege = Egemaps()
        except ImportError:
            print("openSMILE not installed: e.* left out (pip install opensmile; see README)", file=sys.stderr)
    nat = None if a.no_naturalness else Naturalness(a.models_dir, a.threads)
    out = {"voice": a.voice, "block_s": a.block, "pause_s": PAUSE_S, "blocks": [], "chapters": {},
           "naturalness_every": {}, "versions": {"opensmile": ege.version if ege else None, **(nat.versions if nat else {})}}
    if a.resume and a.out.exists():  # keep the chapters a stopped run finished
        old = json.loads(a.out.read_text(encoding="utf-8"))
        for k in ("voice", "block_s", "pause_s", "versions"):
            if old.get(k) != out[k]:
                raise SystemExit(f"--resume: {a.out} was made with another {k} ({old.get(k)!r}); start a new file")
        out["chapters"] = old["chapters"]
        out["naturalness_every"] = old.get("naturalness_every", {})
        out["blocks"] = [b for b in old["blocks"] if b["chapter"] in old["chapters"]]
    for ch in chapters:
        if ch in out["chapters"]:
            continue
        m = json.loads((a.measure_dir / f"{ch}.json").read_text(encoding="utf-8"))
        audio = decode(a.voice_dir / ch / "audio.mp3")
        lines = m["lines"]
        scored, suspects, st_info = stress_of(m)
        blocks = make_blocks(lines, a.block)
        for bi, (i0, i1) in enumerate(blocks):
            t0, t1 = lines[i0]["begin"], lines[i1 - 1]["end"]
            f = {"chapter": ch, "block": bi, "t0": round(t0, 2), "t1": round(t1, 2), "dur": round(t1 - t0, 2)}
            f.update(timing_features(lines, m["words"], i0, i1))
            f.update(stress_features(scored, suspects, t0, t1))
            if ege:
                f.update(ege(audio[int(t0 * SR):int(t1 * SR)]))
            if nat and bi % a.naturalness_every == 0:
                f.update(nat(windows(audio, t0, t1)))
            out["blocks"].append(f)
        out["naturalness_every"][ch] = a.naturalness_every if nat else 0
        out["chapters"][ch] = {"blocks": len(blocks), "duration": round(lines[-1]["end"], 1), **st_info}
        print(f"{a.voice} {ch}: {len(blocks)} blocks, stress {st_info['suspects']}/{st_info['tested']}",
              file=sys.stderr, flush=True)
        a.out.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")  # partial results survive
    a.out.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("lines", help="the first N lines of a measured chapter, as the text to render")
    p.add_argument("measure", type=Path)
    p.add_argument("--first", type=int, required=True)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("cut", help="the reference voice on the benchmark text")
    p.add_argument("work_dir", type=Path)
    p.add_argument("measure", type=Path)
    p.add_argument("--first", type=int, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--measure-out", type=Path, required=True)
    p = sub.add_parser("measure", help="block features of one voice")
    p.add_argument("voice_dir", type=Path, help="folder with chNNN/audio.mp3")
    p.add_argument("--measure-dir", type=Path, required=True, help="check.py measure JSONs (chNNN.json)")
    p.add_argument("--voice", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--chapters", default="", help="comma-separated chapter names (default: all)")
    p.add_argument("--block", type=float, default=BLOCK_S)
    p.add_argument("--models-dir", type=Path, default=Path(os.environ.get("VOICE_BENCH_MODELS", "models")))
    p.add_argument("--threads", type=int, default=int(os.environ.get("BENCH_THREADS", "3")))
    p.add_argument("--no-egemaps", action="store_true")
    p.add_argument("--no-naturalness", action="store_true")
    p.add_argument("--naturalness-every", type=int, default=1, metavar="N",
                   help="score naturalness on every Nth block only (the slow part; a long book needs fewer)")
    p.add_argument("--resume", action="store_true", help="keep chapters already in --out")
    p = sub.add_parser("report", help="per-voice pages and the comparison page")
    from bench_report import add_args
    add_args(p)
    a = ap.parse_args(argv)
    if a.cmd == "report":
        from bench_report import run
        return run(a)
    return {"lines": cmd_lines, "cut": cmd_cut, "measure": cmd_measure}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
