"""Voice benchmark: synthetic inputs only (no book text, no real audio)."""
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bench_report
import benchmark
import check


def _lines(durs, gap=0.25):
    out, t = [], 0.0
    for i, d in enumerate(durs):
        out.append({"id": f"mo-{i}", "text": f"riga {i}", "begin": t, "end": t + d})
        t += d + gap
    return out


def test_blocks_are_whole_lines_and_a_short_tail_joins_the_last():
    # 25+25+25 s reach 60 s; the 29 s left over are under half a block and join it
    assert benchmark.make_blocks(_lines([25, 25, 25, 25, 4]), 60) == [(0, 5)]
    # 35 s left over: a block of its own
    assert benchmark.make_blocks(_lines([25, 25, 25, 25, 10]), 60) == [(0, 3), (3, 5)]
    assert benchmark.make_blocks(_lines([40, 30, 40, 30, 40]), 60) == [(0, 2), (2, 4), (4, 5)]


def test_blocks_skip_empty_lines():
    lines = _lines([70, 0.5, 70])
    lines[1]["text"] = " "
    assert benchmark.make_blocks(lines, 60) == [(0, 1), (2, 3)]


def test_punctuation_follows_the_aligner_word_split():
    # elision splits like check.words_of: dell'uomo -> dell, uomo
    text = "Disse, dell’uomo: no. Poi andò via"
    marks = benchmark.punct_after(text)
    assert check.words_of(text) == ["Disse", "dell", "uomo", "no", "Poi", "andò", "via"]
    assert marks == ["comma", "", "comma", "stop", "", "", ""]


def _words(spec, line=0):
    """spec: (word, t0, t1) in order."""
    return [{"line": line, "wi": i, "w": w, "t0": a, "t1": b, "score": 0.9} for i, (w, a, b) in enumerate(spec)]


def test_timing_counts_pauses_inside_lines_only():
    lines = [{"id": "mo-0", "text": "Casa, mare sole. Vento", "begin": 0, "end": 3},
             {"id": "mo-1", "text": "Luna nuova", "begin": 10, "end": 12}]
    words = _words([("Casa", 0.0, 0.5), ("mare", 0.8, 1.2), ("sole", 1.25, 1.7), ("Vento", 1.8, 2.3)])
    words += _words([("Luna", 10.0, 10.4), ("nuova", 10.45, 11.0)], line=1)
    f = benchmark.timing_features(lines, words, 0, 2)
    # speaking time = 2.3 + 1.0 s; the 7.7 s between the lines does not count
    assert f["t.rate_wpm"] == pytest.approx(60 * 6 / 3.3)
    assert f["t.pauses_per_100w"] == pytest.approx(100 / 6)   # one pause: after the comma
    assert f["t.pause_med_s"] == pytest.approx(0.3)
    assert f["t.comma_pause_pct"] == 100.0
    assert f["t.stop_gap_s"] == pytest.approx(0.1)
    assert f["t.plain_pause_pct"] == 0.0
    # ca-sa ma-re so-le ven-to lu-na nuo-va: 12 syllables over speaking time minus the pause
    assert f["t.artic_syl_s"] == pytest.approx(12 / 3.0)


def test_stress_features_by_block_time():
    scored = [{"t0": 1, "c": 1.0}, {"t0": 2, "c": -0.5}, {"t0": 3, "c": 0.2}, {"t0": 70, "c": -3}]
    sus = [{"t0": 70}]
    f = benchmark.stress_features(scored, sus, 0, 60)
    assert f["s.wins_pct"] == pytest.approx(200 / 3) and f["s.suspects_per_1k"] == 0
    f = benchmark.stress_features(scored, sus, 60, 120)
    assert f["s.suspects_per_1k"] == 1000


def test_windows_evenly_spaced_and_none_when_too_short():
    audio = np.zeros(100 * benchmark.SR, dtype=np.float32)
    ws = benchmark.windows(audio, 0, 60, 3)
    assert len(ws) == 3 and all(w.size == int(benchmark.WIN_S * benchmark.SR) for w in ws)
    assert benchmark.windows(audio, 0, 5) == []


def _voice(name, means, sd, n=6, chapters=1, seed=0):
    rng = np.random.default_rng(seed)
    blocks = []
    for c in range(chapters):
        for i in range(n):
            b = {"chapter": f"ch{c:03d}", "block": i, "dur": 60.0}
            for k, (mu, s) in means.items():
                b[k] = float(rng.normal(mu, s))
            blocks.append(b)
    return {"voice": name, "blocks": blocks, "chapters": {f"ch{c:03d}": {"tested": 100, "suspects": 0} for c in range(chapters)}}


def test_noise_test_keeps_numbers_that_separate_voices():
    keys = {"t.rate_wpm": 1, "e.loudnessPeaksPerSec": 2}
    # rate: voices 160 / 190 / 220 with block noise 3 -> useful per minute
    # loudness peaks: same mean everywhere, block noise 1 -> not useful
    ref = _voice("book", {"t.rate_wpm": (160, 3), "e.loudnessPeaksPerSec": (4, 1)}, 0, n=8, chapters=12, seed=1)
    same = _voice("same", {"t.rate_wpm": (160, 3), "e.loudnessPeaksPerSec": (4, 1)}, 0, seed=2)
    v1 = _voice("v1", {"t.rate_wpm": (190, 3), "e.loudnessPeaksPerSec": (4, 1)}, 0, seed=3)
    v2 = _voice("v2", {"t.rate_wpm": (220, 3), "e.loudnessPeaksPerSec": (4, 1)}, 0, seed=4)
    voices = {v["voice"]: v for v in (ref, same, v1, v2)}
    st = bench_report.statistics(voices, "book", "same", ["v1", "v2"])
    assert set(st) == set(keys)
    assert st["t.rate_wpm"]["verdict"] == "useful per minute"
    assert st["e.loudnessPeaksPerSec"]["verdict"] == "not useful"
    assert st["t.rate_wpm"]["voice"]["v2"]["z"] > st["t.rate_wpm"]["voice"]["v1"]["z"] > 4
    assert abs(st["t.rate_wpm"]["voice"]["same"]["z"]) < 1e-9
    d = bench_report.distances(st, "v2")
    assert d["areas"] == {"pace": pytest.approx(st["t.rate_wpm"]["voice"]["v2"]["z"])}


def test_a_number_that_moves_between_reference_chapters_is_not_useful():
    # chapters of the reference differ by much more than the voices do
    rng = np.random.default_rng(5)
    ref = {"voice": "book", "chapters": {}, "blocks": []}
    for c in range(10):
        mu = rng.normal(5, 2)
        ref["blocks"] += [{"chapter": f"ch{c:03d}", "dur": 60.0, "n.utmos": float(rng.normal(mu, 0.05))} for _ in range(6)]
    same = _voice("same", {"n.utmos": (5.0, 0.05)}, 0, seed=6)
    v1 = _voice("v1", {"n.utmos": (5.3, 0.05)}, 0, seed=7)
    st = bench_report.statistics({"book": ref, "same": same, "v1": v1}, "book", "same", ["v1"])
    assert st["n.utmos"]["verdict"] == "not useful"
    assert "chapters" in st["n.utmos"]["why"]


def test_anova_between_sd_is_corrected_for_block_noise():
    rng = np.random.default_rng(8)
    groups = [rng.normal(0, 1, 2000) for _ in range(4)]  # no real difference
    a = bench_report.anova(groups)
    assert a["sd_between"] < 0.1 and a["sd_within"] == pytest.approx(1, abs=0.05) and a["p"] > 0.001


def test_poisson_interval():
    r, lo, hi = bench_report.poisson_ci(0, 1000)
    assert r == 0 and lo == 0 and hi == pytest.approx(3.689, abs=0.01)
    r, lo, hi = bench_report.poisson_ci(5, 1000)
    assert lo < r < hi


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_rendered_chapter_reads_back_with_check_loaders(tmp_path):
    import render_local
    sr = render_local.RATE
    t = np.arange(int(0.8 * sr)) / sr
    tone = (0.3 * np.sin(2 * np.pi * 180 * t)).astype(np.float32)
    lines = [{"id": "mo-0", "text": "Uno."}, {"id": "mo-1", "text": "Due & tre <quattro>"}]
    takes = [render_local.to_pcm16(tone), render_local.to_pcm16(tone[: sr // 2])]
    timed = render_local.write_chapter(tmp_path / "ch900", "ch900", lines, takes)
    back = check.load_lines(tmp_path / "ch900")
    assert [x["text"] for x in back] == ["Uno.", "Due & tre <quattro>"]
    assert back[1]["begin"] == pytest.approx(0.8 + render_local.GAP_S)
    assert back[1]["end"] == pytest.approx(timed[1]["end"])
    assert check.batch_starts(tmp_path / "ch900", 2) == [1]
    assert (tmp_path / "ch900" / "audio.mp3").stat().st_size > 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_cut_keeps_the_first_lines_and_their_alignment(tmp_path):
    import render_local
    sr = render_local.RATE
    tone = render_local.to_pcm16((0.2 * np.sin(2 * np.pi * 150 * np.arange(sr) / sr)).astype(np.float32))
    lines = [{"id": f"mo-{i}", "text": f"riga {i}"} for i in range(4)]
    timed = render_local.write_chapter(tmp_path / "work" / "ch901", "ch901", lines, [tone] * 4)
    m = {"chapter": "ch901", "lines": timed, "voice": {}, "batch_starts": [1, 2, 3], "align_failed": [3],
         "words": [{"line": i, "wi": 0, "w": "riga", "t0": x["begin"], "t1": x["end"], "score": 1} for i, x in enumerate(timed)],
         "bounds": [{"k": k} for k in range(1, 4)], "whisper": []}
    mp = tmp_path / "ch901.json"
    mp.write_text(json.dumps(m))
    rc = benchmark.main(["cut", str(tmp_path / "work"), str(mp), "--first", "2", "--out", str(tmp_path / "v"),
                         "--measure-out", str(tmp_path / "m" / "ch901.json")])
    assert rc == 0
    sub = json.loads((tmp_path / "m" / "ch901.json").read_text())
    assert len(sub["lines"]) == 2 and {w["line"] for w in sub["words"]} == {0, 1}
    assert sub["batch_starts"] == [1] and sub["align_failed"] == [] and "whisper" not in sub
    assert [x["id"] for x in check.load_lines(tmp_path / "v" / "ch901")] == ["mo-0", "mo-1"]
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                str(tmp_path / "v" / "ch901" / "audio.mp3")], capture_output=True, text=True).stdout)
    assert dur == pytest.approx(timed[1]["end"] + 0.3, abs=0.1)


def test_safe_extract_refuses_paths_outside(tmp_path):
    import io
    import tarfile
    for name, ok in (("SpeechMOS-1.2.0/a.py", True), ("../evil.py", False)):
        tgz = tmp_path / "t.tar.gz"
        with tarfile.open(tgz, "w:gz") as t:
            info = tarfile.TarInfo(name)
            info.size = 3
            t.addfile(info, io.BytesIO(b"x=1"))
        dst = tmp_path / ("ok" if ok else "bad")
        if ok:
            benchmark.safe_extract(tgz, dst)
            assert (dst / name).read_text() == "x=1"
        else:
            with pytest.raises(ValueError):
                benchmark.safe_extract(tgz, dst)
            assert not (tmp_path / "evil.py").exists()
