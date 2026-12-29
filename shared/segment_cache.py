"""Segment cache names, shared by every reader.

One cached take is one WAV named ``{voice}-{key16}.wav`` where
``key16 = sha1(f"{model}|{voice}|{text}")[:16]``: gemini_readaloud's
``synth_line`` form since issue #17. The Mao reading (Mistral) wrote
the same key16 into its ledger, so its takes land on these names and are
cache hits. The key is the text the line shows, never the text
after pronunciation hints: adding a hint does not buy a line again.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

MIN_WAV_BYTES = 1000  # a smaller file is a failed write, not a take


def segment_key(model: str, voice: str, text: str) -> str:
    """The 16-hex-digit cache key of one take."""
    return hashlib.sha1(f"{model}|{voice}|{text}".encode()).hexdigest()[:16]


def segment_path(cache_dir, model: str, voice: str, text: str) -> Path:
    """Where the take of (model, voice, text) is cached."""
    return Path(cache_dir) / f"{voice}-{segment_key(model, voice, text)}.wav"


def is_cached(path) -> bool:
    """True when path holds a usable take."""
    p = Path(path)
    return p.is_file() and p.stat().st_size > MIN_WAV_BYTES
