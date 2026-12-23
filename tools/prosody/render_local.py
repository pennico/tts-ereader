"""Read a list of lines with a local TTS engine into a read-along chapter folder.

    render_local.py --engine pocket --voice giovanni --model italian \
        --lines LINES.json --chapter ch002 --out VOICE_DIR

LINES.json is a list of {"id": "mo-N", "text": ...} (benchmark.py lines writes
it from a measured chapter). Each line is one engine call; every take goes
through the book pipeline's own clean-up and level matching
(shared/audio_clean.py), the takes are joined with a fixed pause and encoded
like the book (mono MP3, 24 kHz, 32 kbit/s), and VOICE_DIR/chNNN gets the
files check.py and benchmark.py read: chNNN.xhtml, chNNN.smil, batches.json,
audio.mp3, plus render.json (engine, versions, time per line).

Engines (CPU, no account; optional installs, see README "Voice benchmark"):
  kokoro  kokoro-onnx (MIT) + Kokoro-82M v1.0 (Apache-2.0); --model-dir with
          kokoro-v1.0.onnx and voices-v1.0.bin
  pocket  Kyutai Pocket TTS (MIT code, CC-BY-4.0 weights); --model italian or
          italian_24l; weights come from Hugging Face (HF_HOME)
"""
from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from shared.audio_clean import clean_pcm, match_level  # noqa: E402

RATE = 24000
GAP_S = 0.25      # pause between lines, as the book pipeline puts between requests
MP3_ARGS = ["-ac", "1", "-ar", str(RATE), "-c:a", "libmp3lame", "-b:a", "32k"]


def to_pcm16(x: np.ndarray) -> bytes:
    x = np.clip(np.asarray(x, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (x * 32767.0).astype("<i2").tobytes()


def resample(x: np.ndarray, sr: int) -> np.ndarray:
    if sr == RATE:
        return x
    from scipy.signal import resample_poly
    g = np.gcd(sr, RATE)
    return resample_poly(x, RATE // g, sr // g).astype(np.float32)


class Kokoro:
    def __init__(self, voice: str, model: str, model_dir: Path):
        from kokoro_onnx import Kokoro as K
        self.k = K(str(model_dir / "kokoro-v1.0.onnx"), str(model_dir / "voices-v1.0.bin"))
        self.voice = voice

    def say(self, text: str) -> np.ndarray:
        x, sr = self.k.create(text, voice=self.voice, speed=1.0, lang="it")
        return resample(np.asarray(x, dtype=np.float32), sr)


class Pocket:
    def __init__(self, voice: str, model: str, model_dir: Path):
        import torch
        from pocket_tts import TTSModel
        self.torch = torch
        self.m = TTSModel.load_model(language=model or "italian")
        self.state = self.m.get_state_for_audio_prompt(voice)
        self.sr = self.m.sample_rate

    def say(self, text: str) -> np.ndarray:
        with self.torch.no_grad():
            a = self.m.generate_audio(self.state, text)
        return resample(np.asarray(a.numpy(), dtype=np.float32).reshape(-1), self.sr)


ENGINES = {"kokoro": Kokoro, "pocket": Pocket}


def versions(engine: str) -> dict:
    from importlib.metadata import PackageNotFoundError, version
    out = {}
    for p in {"kokoro": ["kokoro-onnx", "onnxruntime"], "pocket": ["pocket-tts", "torch", "tokenizers"]}[engine]:
        try:
            out[p] = version(p)
        except PackageNotFoundError:
            out[p] = None
    return out


def write_chapter(dst: Path, chapter: str, lines: list[dict], pcm_takes: list[bytes]) -> list[dict]:
    """Join the takes with GAP_S of silence; write audio.mp3, xhtml, smil, batches.json."""
    dst.mkdir(parents=True, exist_ok=True)
    gap = b"\x00\x00" * int(GAP_S * RATE)
    t, parts, timed = 0.0, [], []
    for i, (ln, pcm) in enumerate(zip(lines, pcm_takes)):
        if i:
            parts.append(gap)
            t += GAP_S
        dur = len(pcm) / 2 / RATE
        timed.append({"id": ln["id"], "text": ln["text"], "begin": round(t, 3), "end": round(t + dur, 3)})
        parts.append(pcm)
        t += dur
    wav = dst / "audio.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(parts))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), *MP3_ARGS, str(dst / "audio.mp3")], check=True)
    wav.unlink()
    spans = "\n".join(f'<p><span id="{x["id"]}">{html.escape(x["text"])}</span></p>' for x in timed)
    (dst / f"{chapter}.xhtml").write_text(
        f'<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml"><body>\n{spans}\n</body></html>\n',
        encoding="utf-8")
    pars = "\n".join(f'  <par id="par-{i}"><text src="{chapter}.xhtml#{x["id"]}"/><audio src="audio/{chapter}.mp3" '
                     f'clipBegin="{x["begin"]:.3f}s" clipEnd="{x["end"]:.3f}s"/></par>' for i, x in enumerate(timed))
    (dst / f"{chapter}.smil").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0">\n'
        f'<body>\n{pars}\n</body>\n</smil>\n', encoding="utf-8")
    # one engine call per line: every line is its own "request"
    (dst / "batches.json").write_text(json.dumps({"counts": [1] * len(timed)}), encoding="utf-8")
    return timed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", choices=sorted(ENGINES), required=True)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--model", default="", help="pocket: italian or italian_24l")
    ap.add_argument("--model-dir", type=Path, default=Path("."), help="kokoro: folder with the model files")
    ap.add_argument("--lines", type=Path, required=True)
    ap.add_argument("--chapter", required=True, help="chapter folder name, e.g. ch002")
    ap.add_argument("--out", type=Path, required=True, help="voice folder; the chapter goes into OUT/CHAPTER")
    ap.add_argument("--threads", type=int, default=int(os.environ.get("BENCH_THREADS", "3")))
    a = ap.parse_args(argv)
    try:
        import torch
        torch.set_num_threads(a.threads)
    except ImportError:
        pass
    lines = json.loads(a.lines.read_text(encoding="utf-8"))
    t0 = time.time()
    eng = ENGINES[a.engine](a.voice, a.model, a.model_dir)
    load_s = time.time() - t0
    takes, per_line = [], []
    for ln in lines:
        t1 = time.time()
        x = eng.say(ln["text"])
        wall = time.time() - t1
        pcm = match_level(clean_pcm(to_pcm16(x), 2, RATE), 2, RATE)
        takes.append(pcm)
        per_line.append({"id": ln["id"], "chars": len(ln["text"]), "wall_s": round(wall, 2),
                         "audio_s": round(len(pcm) / 2 / RATE, 2)})
        print(f'{ln["id"]}: {per_line[-1]["audio_s"]} s audio in {wall:.1f} s', file=sys.stderr, flush=True)
    timed = write_chapter(a.out / a.chapter, a.chapter, lines, takes)
    wall = sum(p["wall_s"] for p in per_line)
    audio = sum(p["audio_s"] for p in per_line)
    info = {"engine": a.engine, "voice": a.voice, "model": a.model, "versions": versions(a.engine),
            "threads": a.threads, "load_s": round(load_s, 1), "wall_s": round(wall, 1), "audio_s": round(audio, 1),
            "speed_x": round(audio / wall, 2) if wall else None, "lines": per_line,
            "duration": timed[-1]["end"] if timed else 0}
    (a.out / a.chapter / "render.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    print(f"{a.engine}/{a.voice}: {audio:.0f} s audio in {wall:.0f} s (+{load_s:.0f} s load)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
