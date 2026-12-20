"""Pronunciation hints: respell words in the text sent to the TTS engine
only (owner request 2026-12-08, task C404).

Gemini puts the stress of some Italian words on the wrong syllable
(PRO-cedere for pro-CE-dere) or blurs a word. Writing the stressed vowel
with an accent (procèdere) tells it where the stress goes. The hint is
applied to the request text only: the e-book text, the read-along
highlighting and the segment cache keys stay on the original text, so a
line already read is never bought again because a hint was added.

File format (UTF-8, one hint per line, # starts a comment):

    procedere<TAB>procèdere
    poligrafo<TAB>polìgrafo

The left side matches whole words, case-insensitively (several words
are fine: "mata hari"); the replacement keeps a capital first letter
when the matched word has one.
"""
from __future__ import annotations

import re
from pathlib import Path

HINTS_FILE = "pronunciation.tsv"


def load_hints(path: Path) -> list[tuple[re.Pattern, str]]:
    """Parse a hints file into (pattern, replacement) pairs, longest
    key first so a multi-word hint wins over a one-word hint inside it."""
    pairs = []
    for n, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if "\t" not in line:
            raise ValueError(f"{path}:{n}: expected 'word<TAB>spoken form'")
        word, spoken = (x.strip() for x in line.split("\t", 1))
        if not word or not spoken:
            raise ValueError(f"{path}:{n}: empty word or spoken form")
        pairs.append((word, spoken))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    out = []
    for word, spoken in pairs:
        body = r"\s+".join(re.escape(w) for w in word.split())
        out.append((re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE), spoken))
    return out


def apply_hints(text: str, hints) -> str:
    """Respell every hinted word in text (see module doc)."""
    for pattern, spoken in hints:
        def repl(m, spoken=spoken):
            found = m.group(0)
            if found[:1].isupper() and not spoken[:1].isupper():
                return spoken[:1].upper() + spoken[1:]
            return spoken
        text = pattern.sub(repl, text)
    return text
