import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lexicon  # noqa: E402
import report  # noqa: E402
from stress import expected, syllabify  # noqa: E402


def test_syllabify_common_cases():
    assert syllabify("attacchino") == ["at", "tac", "chi", "no"]
    assert syllabify("ministro") == ["mi", "ni", "stro"]
    assert syllabify("dentro") == ["den", "tro"]
    assert syllabify("acqua") == ["ac", "qua"]
    assert syllabify("sperequazione") == ["spe", "re", "qua", "zio", "ne"]
    assert syllabify("paese") == ["pa", "e", "se"]
    assert syllabify("paùra") == ["pa", "ù", "ra"]
    assert syllabify("cominciò") == ["co", "min", "ciò"]


def test_lexicon_pattern_needs_one_marked_syllable():
    assert lexicon.pattern(["sìn", "da", "co"]) == (("sin", "da", "co"), 0)
    assert lexicon.pattern(["sin", "da", "co"]) is None
    assert lexicon.pattern(["casa"]) is None


def test_expected_sources():
    lex = {"ancora": [[["an", "co", "ra"], 0], [["an", "co", "ra"], 1]]}
    assert expected("Ancora", lex, {}) == (["an", "co", "ra"], {0, 1}, "wiktionary")
    assert expected("cominciò", {}, {}) == (["co", "min", "cio"], {2}, "accent")
    assert expected("indimenticabile", {}, {"indimenticabile": (7, 4)})[1:] == ({4}, "espeak")
    # espeak syllable count disagrees with the rules: unknown
    assert expected("farmacia", {}, {"farmacia": (4, 3)}) is None


def _syl(name, dur, st, db, t):
    return {"syl": name, "t0": t, "t1": t + dur, "dur": dur, "st": st, "db": db}


def _m(words, **kw):
    base = {"chapter": "ch001", "voice": {"st_p10": 0, "st_p90": 12, "st_median": 6},
            "lines": [{"id": "mo-0", "text": "x", "begin": 0, "end": 10}], "words": words,
            "bounds": [], "batch_starts": []}
    base.update(kw)
    return base


def _word(name, allowed, specs):
    """specs: (syllable, vowel-to-vowel seconds, st, dB) in order."""
    syl, t = [], 0.0
    for sy, d, st, db in specs:
        syl.append(_syl(sy, d * 0.6, st, db, t))
        t += d
    return {"w": name, "line": 0, "t0": 0, "t1": t, "src": "wiktionary", "allowed": allowed, "syl": syl,
            "score": 0.99}


def test_stress_suspect_needs_duration_and_a_second_cue():
    # po-LÌ-ti-ca: syllables of one kind (open, one vowel), so durations compare
    good = _word("politica", [1], [("po", .1, 5, 64), ("li", .25, 9, 72), ("ti", .1, 5, 64), ("ca", .2, 4, 62)])
    wrong = _word("politica", [1], [("po", .25, 9, 72), ("li", .1, 5, 64), ("ti", .1, 5, 64), ("ca", .2, 4, 62)])
    only_long = _word("politica", [1], [("po", .25, 9, 70), ("li", .1, 9, 70), ("ti", .1, 9, 70), ("ca", .2, 4, 62)])
    out, info = report.stress_suspects(_m([good, wrong, only_long]))
    assert info["tested"] == 3
    assert [s["heard"] for s in out] == [0]


def test_only_neighbours_compete():
    # a strong first syllable two away from the stress = secondary stress, not an error
    w = _word("semplicemente", [3], [("sem", .3, 9, 72), ("pli", .12, 6, 66), ("ce", .12, 6, 66),
                                     ("men", .2, 7, 68), ("te", .2, 4, 62)])
    out, info = report.stress_suspects(_m([w]))
    assert info["tested"] == 1 and out == []


def test_homograph_is_suspect_only_if_both_stresses_lose():
    w = _word("ancora", [0, 1], [("an", .25, 9, 72), ("co", .1, 5, 64), ("ra", .2, 5, 64)])
    out, _ = report.stress_suspects(_m([w]))
    assert out == []


def test_word_suspects_ignore_split_and_digits():
    m = _m([], lines=[{"id": "mo-0", "text": "Disse che cento persone erano già andate via.", "begin": 0, "end": 5}],
           whisper=[{"w": w, "t0": i * .3, "t1": i * .3 + .25} for i, w in
                    enumerate("Disse che 100 persone erano andate via".split())])
    out, slips = report.word_suspects(m)
    assert [(s["op"], s["text"]) for s in out] == [("delete", "gia")]
    assert slips == 0


def test_word_difference_the_aligner_found_cleanly_is_whispers_slip():
    m = _m([{"line": 0, "wi": i, "w": w, "t0": i, "t1": i + .5, "score": 0.99}
            for i, w in enumerate("Noi avremmo detto di no".split())],
           lines=[{"id": "mo-0", "text": "Noi avremmo detto di no", "begin": 0, "end": 5}],
           whisper=[{"w": w, "t0": i * .3, "t1": i * .3 + .25} for i, w in enumerate("Noi avremo detto no".split())])
    m["words"][3]["score"] = 0.02  # "di": the aligner did not find it -> really not read
    out, slips = report.word_suspects(m)
    assert slips == 1
    assert [(s["op"], s["text"]) for s in out] == [("delete", "di")]


def test_join_suspect_against_ordinary_line_breaks():
    bounds = []
    for k in range(1, 30):
        bounds.append({"k": k, "gap": 0.25 + (k % 3) * 0.01, "st_a": 6.0, "st_b": 6.0 + (k % 5 - 2) * 0.2,
                       "db_a": 70.0, "db_b": 70.0 + (k % 4 - 1.5) * 0.3, "rate_a": 14.0, "rate_b": 14.0 + (k % 3 - 1) * 0.3})
    bounds[19]["st_b"] = 10.0  # k = 20: a batch start with a pitch jump
    lines = [{"id": f"mo-{i}", "text": "x", "begin": i * 5.0, "end": i * 5.0 + 4.7} for i in range(30)]
    out = report.join_suspects(_m([], lines=lines, bounds=bounds, batch_starts=[10, 20]))
    assert [s["line"] for s in out] == [20]
    assert "st" in out[0]["z"]


def test_closed_stressed_syllable_is_not_judged_on_vowel_length():
    # sa-RÈB-be-ro: the stressed vowel before "bb" is short; that alone is no error
    w = _word("sarebbero", [1], [("sa", .3, 6, 70), ("reb", .12, 6, 70), ("be", .2, 6, 70), ("ro", .2, 5, 66)])
    out, _ = report.stress_suspects(_m([w]))
    assert out == []


def test_merged_vowel_and_spelled_initials_are_not_listed():
    text = "Disse che la pi di emme e anche io andammo"
    m = _m([], lines=[{"id": "mo-0", "text": text, "begin": 0, "end": 5}],
           whisper=[{"w": w, "t0": i * .3, "t1": i * .3 + .25} for i, w in
                    enumerate("Disse che la PDM anche io andammo".split())])
    out, slips = report.word_suspects(m)
    assert out == [] and slips >= 1


def test_open_syllable_rule():
    S = lambda *names: [{"syl": x} for x in names]
    assert report.open_v(S("po", "li", "ti", "ca"), 0)
    assert not report.open_v(S("con", "teg", "gio"), 0)
    assert not report.open_v(S("bi", "so", "gno"), 1)
    assert not report.open_v(S("e", "ra", "no"), 0)
    assert not report.open_v(S("pia", "ne", "ta"), 0)


def test_stress_the_other_dictionary_agrees_with_is_not_listed():
    sus = [{"w": "registratori", "src": "wiktionary", "syl": [{}] * 5, "heard": 3},
           {"w": "decine", "src": "wiktionary", "syl": [{}] * 3, "heard": 0}]
    keep, disputed = report.drop_disputed(sus, esp={"registratori": (5, 3), "decine": (3, 1)})
    assert [s["w"] for s in keep] == ["decine"] and disputed == ["registratori"]
