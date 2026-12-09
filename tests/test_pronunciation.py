"""Pronunciation hints (C404): respell words in the request text only."""
from __future__ import annotations

import types

import pytest
from test_request_efficiency import _batch_pcm, _FakeEngine, _speech_pcm, _wav

import gemini_readaloud as gr
from shared.pronunciation import apply_hints, load_hints


def _hints(tmp_path, body):
    f = tmp_path / "pronunciation.tsv"
    f.write_text(body, encoding="utf-8")
    return load_hints(f)


def test_whole_words_case_kept(tmp_path):
    h = _hints(tmp_path, "# stress\nprocedere\tprocèdere\ndecine\tdecìne\n")
    assert apply_hints("Procedere a decine, decinemila no.", h) == \
        "Procèdere a decìne, decinemila no."


def test_multiword_wins_and_spacing(tmp_path):
    h = _hints(tmp_path, "mata\tmàta\nmata hari\tMàta Hàri\n")
    assert apply_hints("come mata  hari e mata", h) == "come Màta Hàri e màta"


def test_elision_and_punctuation_boundaries(tmp_path):
    h = _hints(tmp_path, "scheda\tschèda\n")
    assert apply_hints("la scheda, l'altra «scheda» e schedario", h) == \
        "la schèda, l'altra «schèda» e schedario"


def test_bad_line_is_an_error(tmp_path):
    with pytest.raises(ValueError, match=":2:"):
        _hints(tmp_path, "a\tb\nno tab here\n")


@pytest.mark.asyncio
async def test_request_text_hinted_cache_key_not(tmp_path):
    h = _hints(tmp_path, "decine\tdecìne\n")
    plain = gr._per_line_seg(tmp_path, types.SimpleNamespace(
        model="gemini-3.8-flash-tts"), "Rami", "Erano decine.")
    eng = _FakeEngine([_wav(_speech_pcm(1.0)),
                       _wav(_batch_pcm([1.0, 1.0]))])
    gr._apply_pronunciation(eng, h)
    path = await gr.synth_line(eng, "Rami", "Erano decine.", tmp_path, pace=0)
    assert path == plain                       # cache keyed on the book text
    await gr.synth_batch(eng, [("Rami", "Decine di schede."),
                               ("Rami", "Poi niente.")], tmp_path, pace=0)
    assert eng.calls[0] == ("line", "Rami", "Erano decìne.")
    assert eng.calls[1][1] == (("Rami", "Decìne di schede."),
                               ("Rami", "Poi niente."))


def test_work_dir_file_is_default(tmp_path):
    args = types.SimpleNamespace(pronunciation=None)
    assert gr.pronunciation_hints(args, tmp_path) == []
    (tmp_path / "pronunciation.tsv").write_text("decine\tdecìne\n")
    assert len(gr.pronunciation_hints(args, tmp_path)) == 1
