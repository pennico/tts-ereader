"""Build an Italian stress lexicon from the Italian Wiktionary (kaikki.org extract).

Input: raw-wiktextract-data.jsonl.gz from https://kaikki.org/itwiktionary/
Output: JSON {word: [[syllable, ...], stressed_index], ...} with every distinct
stress pattern a word can have (homographs such as àncora / ancóra keep both).

Only the syllabification ("hyphenations") is used: Italian Wiktionary marks the
stressed syllable there with a written accent (sìn-da-co, go-vèr-no), and the
syllables are spelled like the text, so they map straight onto aligned letters.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import unicodedata

ACCENTED = set("àèéìíòóùú")


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))


def pattern(parts: list[str]) -> tuple[tuple[str, ...], int] | None:
    """Return (plain syllables, stressed index) or None when no syllable is marked."""
    parts = [p.strip().lower() for p in parts if p.strip()]
    if len(parts) < 2:
        return None
    marked = [i for i, p in enumerate(parts) if any(c in ACCENTED for c in p)]
    if len(marked) != 1:
        return None
    return tuple(strip_accents(p) for p in parts), marked[0]


def build(lines) -> dict[str, list]:
    lex: dict[str, set] = {}
    for line in lines:
        d = json.loads(line)
        if d.get("lang_code") != "it":
            continue
        word = (d.get("word") or "").lower()
        if not word or " " in word or "-" in word:
            continue
        for h in d.get("hyphenations") or []:
            p = pattern(h.get("parts") or [])
            if p is None or "".join(p[0]) != strip_accents(word):
                continue
            lex.setdefault(word, set()).add(p)
    return {w: sorted([list(s), i] for s, i in pats) for w, pats in lex.items()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("wiktextract_gz")
    ap.add_argument("out_json")
    a = ap.parse_args(argv)
    with gzip.open(a.wiktextract_gz, "rt", encoding="utf-8") as f:
        lex = build(f)
    with open(a.out_json, "w", encoding="utf-8") as f:
        json.dump(lex, f, ensure_ascii=False, separators=(",", ":"))
    amb = sum(1 for v in lex.values() if len({i - len(s) for s, i in v}) > 1)
    print(f"{len(lex)} words, {amb} with more than one stress", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
