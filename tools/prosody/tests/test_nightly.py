import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import nightly

LEX = {
    "procedere": [[["pro", "ce", "de", "re"], 1]],
    "scheda": [[["sche", "da"], 0]],
    "decine": [[["de", "ci", "ne"], 1]],
    "chiesa": [[["chie", "sa"], 0]],
    "guardia": [[["guar", "dia"], 0]],
    "citta": [[["cit", "ta"], 1]],
    "ancora": [[["an", "co", "ra"], 0], [["an", "co", "ra"], 1]],
}


def test_spoken_form_marks_the_stressed_vowel():
    assert nightly.spoken_form("procedere", LEX) == "procèdere"
    assert nightly.spoken_form("scheda", LEX) == "schèda"
    assert nightly.spoken_form("decine", LEX) == "decìne"
    assert nightly.spoken_form("chiesa", LEX) == "chièsa"      # i is a glide
    assert nightly.spoken_form("guardia", LEX) == "guàrdia"    # u is a glide


def test_spoken_form_skips_final_stress_homographs_and_unknown():
    assert nightly.spoken_form("citta", LEX) is None
    assert nightly.spoken_form("ancora", LEX) is None
    assert nightly.spoken_form("boh", LEX) is None


def test_take_of_finds_the_whole_batch():
    files = ["c/batch-a-000.wav", "c/batch-a-001.wav", "c/Rami-x.wav", "c/batch-b-000.wav"]
    assert nightly.take_of(files, 1) == [Path(files[0]), Path(files[1])]
    assert nightly.take_of(files, 2) == [Path(files[2])]


def test_model_for_older_chapters():
    a = argparse.Namespace(model="new", model_before="2:old")
    assert [nightly.model_for(a, i) for i in (0, 1, 2, 9)] == ["old", "old", "new", "new"]


def test_queue_takes_top_suspects_once_per_chapter():
    a = argparse.Namespace(model="new", model_before="2:old", per_chapter=2)
    state = {"queue": [], "queued_chapters": [], "compare": {}, "hints": {}}
    rep = {"chapters": {
        "ch005": [{"kind": "S", "line": 3, "score": 3.0, "w": "x", "src": "wiktionary"},
                  {"kind": "S", "line": 4, "score": 8.0, "w": "f", "src": "espeak"},
                  {"kind": "W", "line": 6, "score": 4.0, "text": "slip"},
                  {"kind": "W", "line": 7, "score": 9.0, "text": "y"},
                  {"kind": "J", "line": 9, "score": 20.0},
                  {"kind": "S", "line": 1, "score": 2.6, "w": "z", "systematic": True}],
        "ch001": [{"kind": "S", "line": 2, "score": 5.0, "w": "q"}]}}
    assert nightly.queue_rereads(a, state, rep, [5, 1]) == 2
    assert [(q["ch"], q["line"]) for q in state["queue"]] == [(5, 1), (5, 7)]
    assert nightly.queue_rereads(a, state, rep, [5]) == 0       # never twice


def test_restore_puts_old_takes_back(tmp_path):
    cache, aside = tmp_path / "cache", tmp_path / "aside"
    cache.mkdir()
    aside.mkdir()
    (cache / "batch-a-000.wav").write_text("new")
    (aside / "batch-a-000.wav").write_text("old")
    nightly.restore([{"from": str(cache / "batch-a-000.wav"), "to": str(aside / "batch-a-000.wav")}])
    assert (cache / "batch-a-000.wav").read_text() == "old"
    assert (aside / "batch-a-000.wav.rejected").read_text() == "new"


def test_update_hints_adds_and_drops(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "pronunciation.tsv").write_text("scheda\tschèda\n", encoding="utf-8")
    a = argparse.Namespace(work_dir=str(work))
    monkeypatch.setattr(nightly, "unread_words", lambda _a, _d: {"procedere", "decine", "chiesa"})
    state = {"hints": {"chiesa": {"auto": True, "status": "active", "from_ch": 6}}}
    (work / "pronunciation.tsv").write_text("scheda\tschèda\nchiesa\tchièsa\t# auto\n",
                                            encoding="utf-8")
    rep = {"systematic": ["procedere", "scheda", "ancora", "decine"],
           "per_word": {"procedere": [-2.0, -1.5, -1.2]},
           "chapters": {"ch006": [{"kind": "S", "w": "chiesa", "score": 3}],
                        "ch007": [{"kind": "S", "w": "Chiesa", "score": 3}]}}
    added, dropped = nightly.update_hints(a, state, rep, 7, LEX)
    assert added == ["procèdere", "decìne"]
    assert dropped == ["chiesa"]
    text = (work / "pronunciation.tsv").read_text(encoding="utf-8")
    assert "procedere\tprocèdere" in text and "chiesa" not in text
    assert state["hints"]["procedere"]["from_ch"] == 8


def test_main_hands_on_absolute_paths(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(nightly, "cmd_check", lambda a: seen.update(vars(a)) or 0)
    monkeypatch.chdir(tmp_path)
    assert nightly.main(["check", "--epub", "b.epub", "--work-dir", "w", "--output", "o.epub",
                         "--last-ch", "3", "--state", "s.json", "--measure-dir", "m",
                         "--report-dir", "r", "--lexicon", "l.json"]) == 0
    for k in ("epub", "work_dir", "output", "state", "measure_dir", "report_dir", "lexicon", "ledger"):
        assert Path(seen[k]).is_absolute(), k
    assert seen["log"] == "/dev/null"


def _status_args(tmp_path, state):
    work, meas = tmp_path / "work", tmp_path / "m"
    (work / "ch000").mkdir(parents=True)
    meas.mkdir()
    (work / "ch000" / "chapter.json").write_text('{"idx": 0}')
    (work / "ch000" / "audio.mp3").write_text("x")
    (meas / "ch000.json").write_text("{}")
    st = tmp_path / "state.json"
    st.write_text(json.dumps(state))
    return argparse.Namespace(state=str(st), work_dir=str(work), measure_dir=str(meas))


def test_status_done_and_pending(tmp_path, capsys):
    a = _status_args(tmp_path, {"queue": [], "queued_chapters": [], "compare": {}, "hints": {}})
    assert nightly.cmd_status(a) == 0
    assert "POLISH DONE" in capsys.readouterr().out
    st = {"queue": [{"ch": 0, "line": 1}], "queued_chapters": [0], "compare": {"0": {}}, "hints": {}}
    a = _status_args(tmp_path / "b", st)
    assert nightly.cmd_status(a) == 3
    assert "1 line(s) to re-read, 1 chapter(s) to judge" in capsys.readouterr().out


def test_status_pending_while_a_chapter_is_unchecked(tmp_path):
    a = _status_args(tmp_path, {"queue": [], "queued_chapters": [], "compare": {}, "hints": {}})
    mp3 = Path(a.work_dir) / "ch000" / "audio.mp3"
    os.utime(mp3, (time.time() + 60, time.time() + 60))     # rebuilt after its check
    assert nightly.cmd_status(a) == 3
