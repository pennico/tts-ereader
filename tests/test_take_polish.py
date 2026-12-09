"""Tests for shared/take_polish.py (C405): join softening and speed
correction at stitch time, on synthetic takes."""
from __future__ import annotations

import audioop
import math
import shutil
import struct
import sys
import wave
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from shared import take_polish as tp  # noqa: E402

RATE = 24000
WIDTH = 2


def _speech(ms, amp=4000):
    """Tone in 300 ms syllables with 50 ms gaps (short gaps = speech time)."""
    out, left = [], ms
    while left > 0:
        on = min(300, left)
        n = RATE * on // 1000
        out.append(b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * 220 * i / RATE)))
                            for i in range(n)))
        left -= on
        gap = min(50, left)
        out.append(b"\x00" * (RATE * gap // 1000 * WIDTH))
        left -= gap
    return b"".join(out)


def _wav(path, pcm):
    with wave.open(str(path), "w") as w:
        w.setnchannels(1)
        w.setsampwidth(WIDTH)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return path


def test_group_takes_by_batch_key():
    files = ["batch-aaa-000.wav", "batch-aaa-001.wav", "Rami-x.wav",
             "batch-bbb-000.wav", "batch-ccc-000.wav", "batch-ccc-001.wav"]
    assert tp.group_takes(files) == [[0, 1], [2], [3], [4, 5]]


def _take(rate, jump=None, chars=200):
    return {"lines": [0], "chars": chars, "speech_s": chars / rate,
            "rate": rate, "jump_db": jump}


def test_plan_softens_only_the_excess_jump():
    takes = [_take(19.0), _take(19.0, jump=0.8), _take(19.0, jump=2.0),
             _take(19.0, jump=5.0)]
    dec, _med = tp.plan(takes)
    assert [d["soften_db"] for d in dec] == [0.0, 0.0, 1.0, tp.MAX_SOFTEN_DB]


def test_plan_retimes_only_clear_outliers_within_the_cap():
    rates = [18.5, 19.0, 19.2, 18.8, 19.5, 19.1, 18.9, 19.3, 19.0, 19.4]
    takes = [_take(r) for r in rates] + [_take(23.0), _take(19.8), _take(12.0)]
    dec, med = tp.plan(takes)
    tempos = [d["tempo"] for d in dec]
    assert tempos[:10] == [1.0] * 10
    assert tempos[11] == 1.0                      # inside the band
    assert 0.9 <= tempos[10] < 1.0                # fast take slowed down
    assert tempos[12] == 1 + tp.MAX_STRETCH       # far too slow: capped
    assert 18.9 < med < 19.3


def test_plan_leaves_short_takes_and_small_chapters_alone():
    takes = [_take(19.0) for _ in range(5)] + [_take(30.0)]
    dec, _ = tp.plan(takes)                       # < 8 measurable takes
    assert all(d["tempo"] == 1.0 for d in dec)
    takes = [_take(19.0) for _ in range(10)] + [_take(30.0, chars=20)]
    dec, _ = tp.plan(takes)                       # too few chars to judge
    assert dec[-1]["tempo"] == 1.0


def test_soften_start_ramps_back_to_full_level():
    pcm = _speech(4000)
    out = tp.soften_start(pcm, WIDTH, RATE, 2.0)
    assert len(out) == len(pcm)
    head = audioop.rms(out[:RATE // 10 * WIDTH], WIDTH)
    ref = audioop.rms(pcm[:RATE // 10 * WIDTH], WIDTH)
    assert 0.75 < head / ref < 0.85               # about -2 dB at the start
    tail = slice(int(3.0 * RATE) * WIDTH, int(3.2 * RATE) * WIDTH)
    assert out[tail] == pcm[tail]                 # untouched after the ramp


def test_measure_sees_a_join_jump(tmp_path):
    files = [_wav(tmp_path / "batch-aaa-000.wav", _speech(3000, 3000)),
             _wav(tmp_path / "batch-aaa-001.wav", _speech(3000, 3000)),
             _wav(tmp_path / "batch-bbb-000.wav", _speech(3000, 4500))]
    takes, inner = tp.measure(files, ["x" * 50] * 3)
    assert len(takes) == 2
    assert takes[0]["jump_db"] is None
    assert takes[1]["jump_db"] == pytest.approx(20 * math.log10(1.5), abs=0.3)
    assert inner and abs(inner[0]) < 0.3


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_stretch_changes_duration_not_much_else():
    pcm = _speech(3000)
    out = tp.stretch(pcm, WIDTH, RATE, 1.1)
    assert len(out) / len(pcm) == pytest.approx(1 / 1.1, abs=0.03)
    assert len(out) % WIDTH == 0


def test_polish_writes_copies_and_keeps_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(tp, "_ffmpeg", lambda: None)   # stretch = no-op
    files = [_wav(tmp_path / "batch-aaa-000.wav", _speech(3000, 2500)),
             _wav(tmp_path / "batch-bbb-000.wav", _speech(3000, 5000))]
    before = [f.read_bytes() for f in files]
    out, summary, tmp = tp.polish(files, ["x" * 50] * 2, workdir=tmp_path,
                                  log=lambda *_: None)
    assert [f.read_bytes() for f in files] == before
    assert out[0] == files[0] and out[1] != files[1]
    assert summary["softened"] == 1 and tmp is not None
    shutil.rmtree(tmp)


def test_polish_without_changes_needs_no_tmpdir(tmp_path):
    files = [_wav(tmp_path / "Rami-a.wav", _speech(2000)),
             _wav(tmp_path / "Rami-b.wav", _speech(2000))]
    out, summary, tmp = tp.polish(files, ["x" * 40] * 2, log=lambda *_: None)
    assert out == files and tmp is None and summary["softened"] == 0
