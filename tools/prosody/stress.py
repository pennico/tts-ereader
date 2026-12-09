"""Where the stress of an Italian word belongs: syllables + allowed stressed index.

Sources, best first:
  wiktionary  the Italian Wiktionary syllabification (lexicon.py output)
  accent      a written final accent (città, cominciò): final stress, certain
  espeak      espeak-ng's guess, on syllables from syllabify(); less reliable,
              so the report shows the source next to every finding
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import unicodedata

VOWELS = set("aeiou")
STRONG = set("aeo")
ACCENTED = set("àèéìíòóùú")
ONSETS = {"pr", "br", "tr", "dr", "cr", "gr", "fr", "vr", "pl", "bl", "cl", "gl", "fl",
          "ch", "gh", "gn", "sc", "qu", "gu"}


def plain(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c))


def syllabify(word: str) -> list[str]:
    """Orthographic Italian syllables (rule-based; i/u next to a vowel = glide)."""
    w = word.lower()
    p = plain(w)
    n = len(p)
    # nucleus runs: consecutive vowels, split between two strong vowels or at an
    # accented i/u next to another vowel (hiatus: pa-ù-ra)
    nuclei: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if p[i] in VOWELS and not (p[i] == "u" and i > 0 and p[i - 1] in "qg" and i + 1 < n and p[i + 1] in VOWELS):
            j = i + 1
            while j < n and p[j] in VOWELS:
                a, b = p[j - 1], p[j]
                if (a in STRONG and b in STRONG) or w[j] in "ìíù" or w[j - 1] in "ìíù":
                    break
                j += 1
            nuclei.append((i, j))
            i = j
        else:
            i += 1
    if len(nuclei) < 2:
        return [w]
    cuts = []
    for (s0, e0), (s1, _) in zip(nuclei, nuclei[1:]):
        c = p[e0:s1]
        if len(c) <= 1:
            cut = e0
        elif c[0] == c[1] or (c[0] in "lmnr" and c[:2] != "gn"):
            cut = e0 + 1
        elif c[0] == "s":
            cut = e0
        elif c[:2] in ONSETS or (len(c) == 2 and c[1] in "lr"):
            cut = e0
        else:
            cut = e0 + 1
        cuts.append(cut)
    parts, prev = [], 0
    for c in cuts:
        parts.append(w[prev:c])
        prev = c
    parts.append(w[prev:])
    return parts


_IPA_V = re.compile(r"[aeiouɛɔɪʊə]+")


def espeak_stress(words: list[str]) -> dict[str, tuple[int, int]]:
    """word -> (nucleus count, stressed nucleus index) from espeak-ng."""
    exe = (os.environ.get("ESPEAK_NG") or shutil.which("espeak-ng")
           or "/opt/homebrew/bin/espeak-ng")
    words = [w for w in dict.fromkeys(words) if w.isalpha()]
    if not words:
        return {}
    out = subprocess.run([exe, "-v", "it", "-q", "--ipa"], input="\n".join(words) + "\n",
                         capture_output=True, text=True, check=True).stdout.splitlines()
    res = {}
    if len(out) != len(words):
        return res
    for w, ipa in zip(words, out):
        ipa = ipa.strip().replace("ː", "")
        if "ˈ" not in ipa:
            continue
        total = len(_IPA_V.findall(ipa))
        after = len(_IPA_V.findall(ipa[ipa.rindex("ˈ"):]))
        if total >= 2 and after >= 1:
            res[w] = (total, total - after)
    return res


def expected(word: str, lex: dict, esp: dict) -> tuple[list[str], set[int], str] | None:
    """(syllables, allowed stressed indexes, source) or None when unknown/monosyllable."""
    w = word.lower()
    pats = lex.get(w)
    if pats:
        sylls = pats[0][0]
        same = [p for p in pats if p[0] == sylls]
        return sylls, {p[1] for p in same}, "wiktionary"
    sylls = syllabify(w)
    if len(sylls) < 2:
        return None
    if w[-1] in ACCENTED:
        return [plain(s) for s in sylls], {len(sylls) - 1}, "accent"
    e = esp.get(w)
    if e and e[0] == len(sylls):
        return [plain(s) for s in sylls], {e[1]}, "espeak"
    return None
