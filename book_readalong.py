#!/usr/bin/env python3
"""book_readalong: an English book read by Mistral, as a read-along in the
book's OWN EPUB.

The way "Mao: The Real Story" was read and wrapped by one-off scripts
(December 2026, "the Mao reading" below), as one pipeline in the repo:

1. extract   the book's chapters as plain paragraphs (shared/book_text.py:
             note markers dropped, the heading said as one line);
2. prepare   one LLM pass per chapter on the sentences that need it
             (numbers, dates, money, Roman numerals, abbreviations written
             out as JSON edits, applied and checked by script; no
             respellings: they did not help Mistral);
3. read      one Mistral request per paragraph (pieces of at most 3,000
             characters), in the chosen voice (Howard). A paragraph the
             guardrail blocks (403 guardrail_violation, a block of that
             text, not of the account) is read sentence by sentence; a
             sentence still blocked is read by the fallback voice (Gemini
             Rami). Short takes that come back slow (Mistral
             adds made-up audio after short texts) are read again by the
             engine. Every take is cleaned and cached as
             {voice}-{key16}.wav, the names the Mao reading's ledger uses;
4. build     EPUB 3 Media Overlays in the book's own EPUB
             (shared/readalong_build.py: sentence spans, one SMIL and MP3
             per chapter, pauses scored by distance and length).

Spending: the billed characters of every run go into the quota ledger
(model, requests, chars); --max-billed-chars caps a run (book-daily.sh
passes what is left of the night's and the month's caps). Reaching the cap
stops the reading resumably: exit 75, like Gemini's request budget; Mistral
credits used up (402) exit 76. Nothing already bought is ever bought again.

Work dir (one per book and voice):

    text/chapters.json     the chapters to read, in order (id, index, href)
    text/plain|prepared|edits|prep-check/   see shared/book_text.py
    cache/<model>/<voice>-<key16>.wav       cleaned takes (fallback takes
                           under the fallback model's folder)
    guardrail.jsonl        texts the guardrail blocked: never sent again
    reads.jsonl            one line per take bought
    left-out.jsonl         sentences no voice could read (no audio)
    build/                 per-chapter build cache (MP3 + JSON)

Usage:
    python3 book_readalong.py list-chapters --epub book.epub
    python3 book_readalong.py prepare --epub book.epub --work W --first-ch 5 --last-ch 40
    python3 book_readalong.py night --epub book.epub --work W --first-ch 5 --last-ch 40 \\
        --max-billed-chars 100000 --output out/book-readalong.epub
    python3 book_readalong.py read --work W [--chapter ch01 ...] [--cache-only | --offline]
    python3 book_readalong.py build --epub book.epub --work W --output out.epub
    python3 book_readalong.py status --work W
    python3 book_readalong.py import-reading --data <reading data dir> --work W --epub book.epub

Requires: MISTRAL_API_KEY (reading), GEMINI_API_KEY (the fallback voice),
the claude CLI or MISTRAL_API_KEY for the preparation LLM, ffmpeg (build).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import sys
import time
import wave
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(SCRIPT_DIR / "backend"))

from app.engines.base import (  # noqa: E402
    ContentBlocked,
    EngineCreditsError,
    EngineError,
    EngineQuotaError,
)
from app.engines.mistral import (  # noqa: E402
    DEFAULT_MODEL,
    MistralTTSEngine,
    guardrail_pieces,
    load_phoneme_hints,
)

import gemini_readaloud as GR  # noqa: E402
from shared import book_text as BT  # noqa: E402
from shared.quota_ledger import char_totals, put_entry  # noqa: E402
from shared.segment_cache import is_cached, segment_key, segment_path  # noqa: E402

EXIT_QUOTA = GR.EXIT_QUOTA      # 75: cap or quota reached, resumable
EXIT_CREDITS = GR.EXIT_CREDITS  # 76: credits used up, resumable after a top-up
DEFAULT_VOICE = "howard"        # picked by ear, blind against David
FALLBACK_MODEL = "gemini-3.8-flash-tts"
FALLBACK_VOICE = "Rami"         # the Gemini reference voice
PHONEME_HINTS_FILE = "phoneme_hints.tsv"
MONTHLY_CHARS = 2058000         # 95 % of Mistral's estimated monthly limit
MISTRAL_TTS_PREFIX = "voxtral"  # the monthly cap counts every Mistral TTS model (one account)


class NotCached(RuntimeError):
    """A take the run needs is not in the cache (--cache-only/--offline)."""


class OfflineClient:
    """An httpx-like client that fails every request (--offline): proves a
    run reads only from the cache. attempts counts what was tried."""

    def __init__(self):
        self.attempts = 0

    async def post(self, *_a, **_kw):
        self.attempts += 1
        raise RuntimeError("offline: no network call allowed")

    async def aclose(self):
        return None


def model_dir(model):
    """Cache folder name of a model (gemini_readaloud's form)."""
    return model.replace(".", "_")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _append_jsonl(path, rec):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


class Guardrail:
    """The texts Mistral's guardrail blocked, by (model, sha256 of the
    text). In the Mao reading, of 68 blocked texts one passed on a retry,
    so a blocked text is split (or read by the fallback voice) at once on
    every later run instead of being sent again."""

    def __init__(self, path):
        self.path = Path(path)
        self._seen = set()
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    self._seen.add((r.get("model"), r["sha256"]))

    def blocked(self, model, text):
        return (model, sha256(text)) in self._seen

    def add(self, model, text, body="", source="read"):
        key = (model, sha256(text))
        if key in self._seen:
            return
        self._seen.add(key)
        _append_jsonl(self.path, {"sha256": key[1], "model": model, "at": _now(),
                                  "source": source, "chars": len(text), "body": str(body)[:600]})

    def __len__(self):
        return len(self._seen)


def save_take(path, wav_bytes):
    """Write a take atomically, as the provider sent it (format checked).
    No cleaning or levelling: the Mao reading kept its takes raw and the
    builder trims each take's ends when it stitches a chapter, so a book
    read here sounds and is timed exactly like the Mao read-along."""
    with wave.open(io.BytesIO(wav_bytes)) as w:
        rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
        pcm = w.readframes(w.getnframes())
    if channels != 1 or width != 2:
        raise RuntimeError(f"unexpected audio format ({channels} channels, {width * 8}-bit)")
    cleaned = pcm[:len(pcm) // 2 * 2]
    if not cleaned:
        raise RuntimeError(f"empty audio for {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with wave.open(str(tmp), "w") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(cleaned)
    tmp.replace(path)
    return path


_GEMINI_REFUSAL = re.compile(
    r'"finish_reasons": \[[^\]]*"(OTHER|SAFETY|PROHIBITED_CONTENT|BLOCKLIST|SPII|RECITATION)"'
    r'|"blockReason"')


def gemini_refused(exc):
    """True when Gemini refused the text (content filter, not an outage):
    the recitation block, or a 200 with no audio and a SAFETY /
    PROHIBITED_CONTENT / BLOCKLIST / SPII finish reason or a prompt block.
    Such a sentence is left out instead of failing every night."""
    return GR._is_content_filter(exc) or bool(_GEMINI_REFUSAL.search(str(exc)))


class Reader:
    """Reads segments into the cache, or finds them there.

    A segment's audio is a list: one take (the paragraph read whole), or
    its sentence parts in order after a guardrail block; None in the list
    is a sentence nobody could read (left out). The same decisions run in
    read() (may buy) and resolve() (cache only, no engine needed), so the
    build sees exactly what a reading would make.
    """

    MISSING = object()

    def __init__(self, work, model, voice, fallback_model=None, fallback_voice=None,
                 eng=None, fallback_eng=None, cache_only=False, fallback_retries=5, log=print,
                 on_bought=None):
        self.work = Path(work)
        self.model, self.voice = model, voice
        self.fb_model, self.fb_voice = fallback_model, fallback_voice
        self.eng, self.fb_eng = eng, fallback_eng
        self.cache_only = cache_only
        self.fallback_retries = fallback_retries  # gemini_readaloud's 429/5xx policy; 1 = no retry (offline)
        self.cache = self.work / "cache" / model_dir(model)
        self.fb_cache = self.work / "cache" / model_dir(fallback_model) if fallback_model else None
        self.guard = Guardrail(self.work / "guardrail.jsonl")
        self.log = log
        self._left_out = self._load_left_out()
        self.bought = 0          # takes bought this run
        self.fallback_used = 0   # fallback takes bought or found
        self.on_bought = on_bought  # called after every bought take (the ledger is written then)

    # ------------------------------------------------------------ paths
    def main_path(self, text):
        return segment_path(self.cache, self.model, self.voice, text)

    def fb_path(self, text):
        return segment_path(self.fb_cache, self.fb_model, self.fb_voice, text)

    def _load_left_out(self):
        f = self.work / "left-out.jsonl"
        if not f.is_file():
            return set()
        return {json.loads(line)["sha256"] for line in f.read_text(encoding="utf-8").splitlines()
                if line.strip()}

    def _leave_out(self, seg, text, why):
        if sha256(text) not in self._left_out:
            self._left_out.add(sha256(text))
            _append_jsonl(self.work / "left-out.jsonl", {"at": _now(), "id": seg["id"], "sha256": sha256(text),
                                                        "why": why, "chars": len(text)})
            self.log(f"    {seg['id']}: sentence left out ({why}): {text[:80]!r}")
        return None

    # ------------------------------------------------------------ cache only
    def resolve(self, seg):
        """The segment's audio from the cache only, or MISSING."""
        text = seg["text"]
        p = self.main_path(text)
        if is_cached(p):
            return [p]
        if not self.guard.blocked(self.model, text):
            return self.MISSING
        parts = guardrail_pieces(text)
        if len(parts) < 2:
            r = self._resolve_fallback(text)
            return self.MISSING if r is self.MISSING else [r]
        out = []
        for s in parts:
            ps = self.main_path(s)
            if is_cached(ps):
                out.append(ps)
            elif self.guard.blocked(self.model, s):
                r = self._resolve_fallback(s)
                if r is self.MISSING:
                    return self.MISSING
                out.append(r)
            else:
                return self.MISSING
        return out

    def _resolve_fallback(self, text):
        if self.fb_model:
            p = self.fb_path(text)
            if is_cached(p):
                return p
        if sha256(text) in self._left_out:
            return None
        return self.MISSING

    # ------------------------------------------------------------ reading
    async def read(self, seg):
        """The segment's audio, buying what the cache lacks."""
        text = seg["text"]
        p = self.main_path(text)
        if is_cached(p):
            return [p]
        if not self.guard.blocked(self.model, text):
            try:
                return [await self._buy(seg, text, p)]
            except ContentBlocked as e:
                self.guard.add(self.model, text, e.body)
                self.log(f"    {seg['id']}: blocked by the guardrail, reading it sentence by sentence")
        parts = guardrail_pieces(text)
        if len(parts) < 2:
            return [await self._fallback(seg, text)]
        out = []
        for k, s in enumerate(parts):
            ps = self.main_path(s)
            if is_cached(ps):
                out.append(ps)
                continue
            if not self.guard.blocked(self.model, s):
                try:
                    out.append(await self._buy(seg, s, ps, part=f"s{k:02d}"))
                    continue
                except ContentBlocked as e:
                    self.guard.add(self.model, s, e.body)
            out.append(await self._fallback(seg, s))
        return out

    async def _buy(self, seg, text, path, part=""):
        if self.cache_only or self.eng is None:
            raise NotCached(f"{seg['id']}{'/' + part if part else ''} is not cached")
        res = await self.eng.synthesize(text, voice=self.voice)
        save_take(path, res.audio)
        self.bought += 1
        if self.on_bought:
            self.on_bought()
        u = res.usage or {}
        rec = {"at": _now(), "id": seg["id"] + (f"/{part}" if part else ""), "engine": "mistral",
               "model": self.model, "voice": self.voice, "key16": segment_key(self.model, self.voice, text),
               "sha256": sha256(text), "chars": len(text), "billed": u.get("billed_chars"),
               "audio_s": round(res.duration_ms / 1000, 3), "takes": u.get("takes", 1), "flag": u.get("flag", "")}
        _append_jsonl(self.work / "reads.jsonl", rec)
        if rec["flag"]:
            self.log(f"    {rec['id']}: kept a take flagged {rec['flag']} after {rec['takes']} takes")
        return path

    async def _fallback(self, seg, text):
        if not self.fb_model:
            return self._leave_out(seg, text, "blocked, no fallback voice")
        p = self.fb_path(text)
        if is_cached(p):
            self.fallback_used += 1
            return p
        if self.cache_only or self.fb_eng is None:
            raise NotCached(f"{seg['id']}: fallback take is not cached")
        try:
            res = await GR._request_with_quota_retries(
                lambda: self.fb_eng.synthesize(text, voice=self.fb_voice), self.fallback_retries)
        except EngineError as e:
            if gemini_refused(e):
                return self._leave_out(seg, text, "blocked by both voices")
            raise
        save_take(p, res.audio)
        self.bought += 1
        self.fallback_used += 1
        if self.on_bought:
            self.on_bought()
        _append_jsonl(self.work / "reads.jsonl", {
            "at": _now(), "id": seg["id"], "engine": "fallback", "model": self.fb_model, "voice": self.fb_voice,
            "key16": segment_key(self.fb_model, self.fb_voice, text), "sha256": sha256(text), "chars": len(text),
            "tokens": (res.usage or {}).get("total"), "audio_s": round(res.duration_ms / 1000, 3)})
        self.log(f"    {seg['id']}: blocked sentence read by {self.fb_voice}: {text[:80]!r}")
        return p


# ---------------------------------------------------------------- the book

def text_dir(work):
    return Path(work) / "text"


def load_chapters(work):
    f = text_dir(work) / "chapters.json"
    return json.loads(f.read_text(encoding="utf-8"))["chapters"] if f.is_file() else None


def ensure_chapters(work, epub, first, last):
    """text/chapters.json for spine indices first..last, written once; a
    later run with another book or range is refused (the work dir is that
    book's cache)."""
    f = text_dir(work) / "chapters.json"
    sp = BT.spine(epub)
    if not 0 <= first <= last < len(sp):
        raise SystemExit(f"ERROR: chapters {first}-{last} out of range (0-{len(sp) - 1}, see list-chapters)")
    want = [{"id": c["id"], "index": c["index"], "href": c["href"]} for c in sp[first:last + 1]]
    book = Path(epub).name
    if f.is_file():
        have = json.loads(f.read_text(encoding="utf-8"))
        if [c["id"] for c in have["chapters"]] != [c["id"] for c in want]:
            raise SystemExit(f"ERROR: {f} lists other chapters ({have.get('book')} "
                             f"{have.get('first')}-{have.get('last')}); use another --work")
        return have["chapters"]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"book": book, "first": first, "last": last, "chapters": want},
                            ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return want


def ensure_plain(work, epub, ch):
    f = text_dir(work) / "plain" / f"{ch['id']}.jsonl"
    if not f.is_file():
        recs = BT.extract_chapter(epub, ch["href"], ch["id"])
        BT.write_jsonl(f, recs)
    return f


def ensure_prepared(work, epub, ch, client, prep_llm, log=print):
    """The chapter's prepared paragraphs; prepares them when missing. A
    check that leaves digits is reported, not fatal: the voice reads
    digits itself, the list is in prep-check/<ch>.txt."""
    f = text_dir(work) / "prepared" / f"{ch['id']}.jsonl"
    if f.is_file():
        return BT.read_jsonl(f)
    ensure_plain(work, epub, ch)
    if client is None:
        raise SystemExit(f"ERROR: {ch['id']} is not prepared and no preparation LLM is available")
    book = GR.source_metadata(epub) if epub else None
    check = BT.prepare_chapter(client, prep_llm, text_dir(work), ch["id"], book=book)
    if not check.get("ok"):
        log(f"  {ch['id']}: preparation check: {len(check.get('left', []))} sentence(s) still with digits "
            f"(see text/prep-check/{ch['id']}.txt)")
    return BT.read_jsonl(f)


def chapter_segments(work, ch):
    """The chapter's segments, each with the book's text of its paragraph
    ("plain") for the read-along; None when not prepared yet."""
    f = text_dir(work) / "prepared" / f"{ch['id']}.jsonl"
    if not f.is_file():
        return None
    prepared = BT.read_jsonl(f)
    plain = {r["n"]: r.get("plain", r["text"]) for r in prepared}
    segs = BT.chapter_segments(prepared)
    by_n = {}
    for s in segs:
        by_n.setdefault(s["n"], []).append(s)
    for n, parts in by_n.items():
        for s, t in zip(parts, plain_parts(plain[n], [s["text"] for s in parts])):
            s["plain"] = t
    return segs


def plain_parts(plain, pieces):
    """The book's text of a paragraph cut like its prepared pieces (a
    paragraph over the context limit is read in several segments; each
    segment highlights only its own sentences). The pieces were cut at
    sentence ends, and the edits never add or remove one, so the plain
    sentences are dealt out by count; if the counts differ, by length."""
    if len(pieces) == 1:
        return [plain]
    sents = [x for x in BT.SENT.split(plain) if x]
    counts = [len([x for x in BT.SENT.split(p) if x]) for p in pieces]
    if sum(counts) != len(sents):
        total = sum(len(p) for p in pieces)
        counts, at, used = [], 0, 0
        for p in pieces[:-1]:
            at += len(p)
            k = max(used + 1, min(len(sents) - (len(pieces) - len(counts) - 1),
                                  round(len(sents) * at / total)))
            counts.append(k - used)
            used = k
        counts.append(len(sents) - used)
    out, i = [], 0
    for c in counts:
        out.append(" ".join(sents[i:i + c]))
        i += c
    return out


def chapter_complete(work, ch, reader):
    segs = chapter_segments(work, ch)
    return bool(segs) and all(reader.resolve(s) is not Reader.MISSING for s in segs)


def prep_client(prep_llm):
    from shared.claude_cli import ClaudeCLIClient, is_claude_model
    if is_claude_model(prep_llm):
        return ClaudeCLIClient()
    if not os.environ.get("MISTRAL_API_KEY"):
        return None
    try:
        from mistralai import Mistral
    except ImportError:  # mistralai 2.x
        from mistralai.client import Mistral
    return Mistral(api_key=os.environ["MISTRAL_API_KEY"])


def phoneme_hints(args, work):
    path = args.phoneme_hints
    if path is None:
        path = Path(work) / PHONEME_HINTS_FILE
        if not path.is_file():
            return {}
    hints = load_phoneme_hints(path)
    print(f"phoneme hints: {len(hints)} from {path}", flush=True)
    return hints


def make_reader(args, eng=None, fb_eng=None, cache_only=False, on_bought=None):
    fb_model = None if args.fallback == "none" else args.fallback_model
    fb_voice = None if args.fallback == "none" else args.fallback_voice
    return Reader(args.work, args.model, args.voice, fb_model, fb_voice, eng=eng,
                  fallback_eng=fb_eng, cache_only=cache_only,
                  fallback_retries=1 if getattr(args, "offline", False) else 5, on_bought=on_bought)


def make_engines(args, offline=False):
    """The Mistral engine (with the run's character cap) and the fallback
    engine. offline: both get a client that fails every request and no
    retry waits, so a missing take shows at once."""
    from app.engines.gemini import GeminiTTSEngine
    client = OfflineClient() if offline else None
    kw = {"server_delays": (), "rate_limit_delays": (), "unknown_429_retries": 0} if offline else {}
    cap = args.max_billed_chars if getattr(args, "max_billed_chars", 0) else None
    eng = MistralTTSEngine(model=args.model, client=client, char_budget=cap,
                           phoneme_hints=phoneme_hints(args, args.work),
                           api_key="offline" if offline else None, **kw)
    fb = None
    if args.fallback != "none":
        fb = GeminiTTSEngine(model=args.fallback_model, style="", client=client,
                             api_key="offline" if offline else None)
    return eng, fb, client


def month_left(args):
    """Characters left of the monthly cap (default 2,058,000) this
    calendar month, from the quota ledger; None without a cap. The night's
    cap becomes the smaller of the two, and the engine refuses a request
    before it would cross it, so the month is never overspent."""
    cap = getattr(args, "monthly_chars", 0) or 0
    if cap <= 0:
        return None
    spent = char_totals(args.quota_ledger, model_prefix=MISTRAL_TTS_PREFIX, month=time.strftime("%Y-%m"))["chars"]
    return max(0, cap - spent)


def apply_month_cap(args):
    """The run's cap: the smaller of --max-billed-chars (0 = none) and what
    is left of the month. Returns False when nothing may be bought."""
    left = month_left(args)
    if left is None:
        return True
    if not args.max_billed_chars or left < args.max_billed_chars:
        print(f"  month cap: {left} characters left of {args.monthly_chars} this month", flush=True)
        args.max_billed_chars = left
    return args.max_billed_chars > 0


def new_run_id():
    return time.strftime("%Y-%m-%dT%H:%M:%S") + f"-{os.getpid()}"


def record_usage(args, eng, fb, run_id, quiet=False):
    """This run's entries in the quota ledger (put_entry: written after
    every bought take and once more at the end, so a killed run still
    counts what it bought)."""
    if eng is not None and eng.request_count:
        put_entry(args.quota_ledger, model=eng.model, run_id=run_id, requests=eng.request_count,
                  tokens=0, chars=eng.billed_chars)
    if fb is not None and fb.request_count:
        put_entry(args.quota_ledger, model=fb.model, run_id=run_id, requests=fb.request_count,
                  tokens=fb.token_count)
    if quiet:
        return
    if eng is not None and eng.request_count:
        month = char_totals(args.quota_ledger, model_prefix=MISTRAL_TTS_PREFIX, month=time.strftime("%Y-%m"))
        print(f"  quota: {eng.request_count} Mistral requests, {eng.billed_chars} characters billed this run; "
              f"{month['chars']} this month (ledger: {args.quota_ledger})", flush=True)
    if fb is not None and fb.request_count:
        print(f"  quota: {fb.request_count} {fb.model} requests (fallback voice)", flush=True)


async def read_chapters(reader, work, chapters, epub=None, client=None, prep_llm=None, log=print):
    """Read the chapters in order; returns the ids completed now. Stops at
    the first cap, quota or missing take (the exception reaches the
    caller)."""
    done = []
    for ch in chapters:
        segs = chapter_segments(work, ch)
        if segs is None:
            ensure_prepared(work, epub, ch, client, prep_llm, log)
            segs = chapter_segments(work, ch)
        if all(reader.resolve(s) is not Reader.MISSING for s in segs):
            continue
        log(f"\n=== {ch['id']}: {len(segs)} segments, {sum(len(s['text']) for s in segs)} characters ===")
        for s in segs:
            await reader.read(s)
        done.append(ch["id"])
        log(f"  {ch['id']} read")
    return done


def build(args, reader, chapters):
    """The read-along EPUB from every complete chapter; returns the summary
    or None when no chapter is complete."""
    from shared import readalong_build as RB
    out_dir = Path(args.work) / "build"
    builds = []
    for ch in chapters:
        segs = chapter_segments(args.work, ch)
        if not segs or not all(reader.resolve(s) is not Reader.MISSING for s in segs):
            continue
        # a segment no voice could read (left-out.jsonl) has no audio: its text stays in the page, unhighlighted
        voiced = [s for s in segs if any(p is not None for p in reader.resolve(s))]
        if not voiced:
            print(f"  build: {ch['id']} has no audio at all (every segment left out); not narrated", flush=True)
            continue
        builds.append(RB.build_chapter(args.epub, ch["id"], ch["href"], voiced, reader.resolve, out_dir,
                                       bitrate=args.bitrate))
    if not builds:
        print("  build: no complete chapter yet", flush=True)
        return None
    narrator = f"{args.voice.title()} (Mistral {args.model})"
    if reader.fb_model and _uses_fallback(reader, chapters):
        narrator += f"; some sentences {reader.fb_voice} (Gemini)"
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    summary = RB.package(args.epub, out, builds, narrator=narrator)
    print(f"  build: {len(builds)} chapter(s), {summary['hours']} h -> {out}", flush=True)
    return summary


def _uses_fallback(reader, chapters):
    for ch in chapters:
        for s in chapter_segments(reader.work, ch) or []:
            got = reader.resolve(s)
            if got is not Reader.MISSING and any(p is not None and reader.fb_cache in p.parents for p in got):
                return True
    return False


def _exit_for(e):
    """Exit code and message for a resumable stop."""
    if isinstance(e, EngineCreditsError):
        return EXIT_CREDITS, f"CREDITS DEPLETED: Mistral (resumable after a top-up, exit {EXIT_CREDITS}): {e}"
    if isinstance(e, GR.CreditsDepleted):
        return EXIT_CREDITS, (f"CREDITS DEPLETED: Gemini, the fallback voice (resumable after a top-up, "
                              f"exit {EXIT_CREDITS}): {e}")
    if isinstance(e, GR.QuotaExhausted):
        return EXIT_QUOTA, f"STOPPED (resumable, exit {EXIT_QUOTA}): Gemini quota of the fallback voice: {e}"
    return EXIT_QUOTA, f"STOPPED (resumable, exit {EXIT_QUOTA}): {e}"


# ---------------------------------------------------------------- commands

def cmd_list_chapters(args):
    for c in BT.spine(args.epub):
        print(f"  [{c['index']:2d}] {c['id']:<16} {c['chars']:>7} chars  {c['first']}")


def cmd_prepare(args):
    GR.load_env()
    chapters = ensure_chapters(args.work, args.epub, args.first_ch, args.last_ch)
    client = prep_client(args.prep_llm)
    for ch in chapters:
        ensure_prepared(args.work, args.epub, ch, client, args.prep_llm)
        segs = chapter_segments(args.work, ch)
        print(f"  {ch['id']}: {len(segs)} segments, {sum(len(s['text']) for s in segs)} characters", flush=True)


def _selected(args):
    chapters = load_chapters(args.work)
    if chapters is None:
        raise SystemExit(f"ERROR: no {text_dir(args.work) / 'chapters.json'} (run prepare or night first)")
    if getattr(args, "chapter", None):
        want = set(args.chapter)
        chapters = [c for c in chapters if c["id"] in want]
    return chapters


def cmd_read(args):
    """Read (or with --cache-only / --offline only check) chapters that are
    already prepared."""
    chapters = _selected(args)
    if args.cache_only:
        reader = make_reader(args, cache_only=True)
        missing, total = [], 0
        for ch in chapters:
            for s in chapter_segments(args.work, ch) or []:
                total += 1
                if reader.resolve(s) is Reader.MISSING:
                    missing.append(s["id"])
        print(f"cache only: {total - len(missing)} of {total} segments cached, {len(missing)} missing"
              + (f" (first: {', '.join(missing[:10])})" if missing else ""))
        return EXIT_QUOTA if missing else 0
    GR.load_env()
    if not args.offline and not apply_month_cap(args):
        print(f"STOPPED (resumable, exit {EXIT_QUOTA}): the month's character cap is spent", flush=True)
        return EXIT_QUOTA
    eng, fb, client = make_engines(args, offline=args.offline)
    run_id = new_run_id()
    reader = make_reader(args, eng, fb, on_bought=None if args.offline else
                         (lambda: record_usage(args, eng, fb, run_id, quiet=True)))
    code = 0
    try:
        asyncio.run(read_chapters(reader, args.work, chapters))
    except (EngineQuotaError, GR.QuotaExhausted) as e:
        code, msg = _exit_for(e)
        print("\n" + msg, flush=True)
    except (NotCached, EngineError) as e:
        if not args.offline:
            raise
        print(f"\nOFFLINE: a take is missing: {e}", flush=True)
        code = EXIT_QUOTA
    finally:
        if not args.offline:
            record_usage(args, eng, fb, run_id)
    if args.offline:
        segs = sum(len(chapter_segments(args.work, c) or []) for c in chapters)
        print(f"offline: {len(chapters)} chapters, {segs} segments, {client.attempts} network requests "
              f"attempted, {eng.request_count + (fb.request_count if fb else 0)} answered, "
              f"{reader.fallback_used} fallback takes used")
        if client.attempts:
            code = EXIT_QUOTA
    return code


def cmd_build(args):
    chapters = _selected(args)
    summary = build(args, make_reader(args, cache_only=True), chapters)
    return 0 if summary else 1


def cmd_status(args):
    chapters = load_chapters(args.work)
    if chapters is None:
        print("NOT STARTED: no chapters.json")
        return 0
    reader = make_reader(args, cache_only=True)
    complete = [c["id"] for c in chapters if chapter_complete(args.work, c, reader)]
    print(f"chapters complete: {len(complete)} of {len(chapters)}"
          + (f" (last: {complete[-1]})" if complete else ""))
    if len(complete) == len(chapters):
        print(f"BOOK COMPLETE: all {len(chapters)} chapters are read.")
    return 0


def cmd_night(args):
    """One night of book-daily: read the next chapters in order until the
    character cap, then rebuild the read-along with every complete
    chapter. Exit 0 (a good night, or nothing left), 75 (cap reached,
    resumable), 76 (credits used up), else a failure."""
    GR.load_env()
    chapters = ensure_chapters(args.work, args.epub, args.first_ch, args.last_ch)
    if args.max_billed_chars <= 0:
        raise SystemExit("ERROR: --max-billed-chars must be a positive number of characters")
    if not apply_month_cap(args):
        print(f"STOPPED (resumable, exit {EXIT_QUOTA}): the month's character cap is spent", flush=True)
        build(args, make_reader(args, cache_only=True), chapters)
        return EXIT_QUOTA
    client = prep_client(args.prep_llm)
    eng, fb, _client = make_engines(args)
    run_id = new_run_id()
    reader = make_reader(args, eng, fb, on_bought=lambda: record_usage(args, eng, fb, run_id, quiet=True))
    code, msg = 0, None
    try:
        done = asyncio.run(read_chapters(reader, args.work, chapters, args.epub, client, args.prep_llm))
        print(f"\nnight: {len(done)} chapter(s) read: {', '.join(done) or 'none'}", flush=True)
    except (EngineQuotaError, GR.QuotaExhausted) as e:
        code, msg = _exit_for(e)
        print("\n" + msg, flush=True)
    finally:
        record_usage(args, eng, fb, run_id)
    build(args, make_reader(args, cache_only=True), chapters)
    complete = sum(chapter_complete(args.work, c, reader) for c in chapters)
    print(f"chapters complete: {complete} of {len(chapters)}", flush=True)
    return code


def cmd_import_reading(args):
    """Bring a reading made by the Mao reading's scripts (ledger + WAVs +
    text) into a work dir: texts copied, every take cleaned into the cache
    under its key16 name, the guardrail's blocks remembered. Checks that
    the work dir's own segmenting gives exactly that reading's segments and
    every key16."""
    data, work = Path(args.data), Path(args.work)
    td = text_dir(work)
    for sub in ("plain", "prepared", "edits"):
        src = data / "text" / sub
        if src.is_dir():
            for f in sorted(src.iterdir()):
                dst = td / sub / f.name
                if dst.is_file():
                    if dst.read_bytes() != f.read_bytes():
                        raise SystemExit(f"ERROR: {dst} differs from {f}: use an empty --work")
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, dst)
    segs = BT.read_jsonl(data / "text" / "segments.jsonl")
    order = list(dict.fromkeys(s["ch"] for s in segs))
    mine = []
    for ch in order:
        mine += BT.chapter_segments(BT.read_jsonl(td / "prepared" / f"{ch}.jsonl"))
    if [(s["id"], s["text"]) for s in mine] != [(s["id"], s["text"]) for s in segs]:
        bad = next(i for i, (a, b) in enumerate(zip(mine + [{}] * len(segs), segs)) if a.get("text") != b["text"])
        raise SystemExit(f"ERROR: the segments differ from {data / 'text/segments.jsonl'} at {segs[bad]['id']}")
    hrefs = {c["id"]: c for c in BT.spine(args.epub)} if args.epub else {}
    chapters = [{"id": ch, "index": hrefs.get(ch, {}).get("index"), "href": hrefs.get(ch, {}).get("href")}
                for ch in order]
    (td / "chapters.json").write_text(json.dumps({"book": Path(args.epub).name if args.epub else None,
                                                  "source": "import-reading", "chapters": chapters},
                                                 ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    by_id = {s["id"]: s for s in segs}
    rows = [json.loads(line) for line in (data / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    guard = Guardrail(work / "guardrail.jsonl")
    latest = {}
    for r in rows:
        latest[(r["voice"], r["id"])] = r      # the last row of an id counts (fills, retakes)
    stats = {"rows": len(rows), "takes": 0, "copied": 0, "present": 0, "blocked_texts": 0, "skipped": 0}

    def text_of(r):
        sid, _, part = r["id"].partition("/")
        seg = by_id.get(sid)
        if seg is None:
            return None
        if not part:
            return seg["text"]
        if not part.startswith("s"):
            raise SystemExit(f"ERROR: {r['id']}: part {part!r} is not a sentence part (unsupported)")
        pieces = guardrail_pieces(seg["text"])
        if r.get("parts_total", 1) == 1 and len(pieces) == 1:
            return seg["text"]
        k = int(part[1:])
        if r.get("parts_total") != len(pieces) or k >= len(pieces):
            raise SystemExit(f"ERROR: {r['id']}: {r.get('parts_total')} parts, the split gives {len(pieces)}")
        return pieces[k]

    for r in rows:   # every block ever seen, also the ones a fill replaced later
        t = text_of(r)
        if t is None:
            continue
        if r.get("blocked") or r.get("flag") == "blocked":
            guard.add(r["model"], t, r.get("body", ""), source="import")
        if "/" in r["id"]:
            guard.add(r["model"], by_id[r["id"].split("/")[0]]["text"], source="import")
    stats["blocked_texts"] = len(guard)
    for (_voice, _id), r in sorted(latest.items(), key=lambda kv: kv[0]):
        t = text_of(r)
        if t is None or not r.get("file"):
            stats["skipped"] += 1
            continue
        if sha256(t) != r["sha256"]:
            raise SystemExit(f"ERROR: {r['id']}: text sha256 differs from the ledger")
        fill = r.get("flag") == "gemini-fill"
        model, voice = (r["fill_engine"], r["fill_voice"]) if fill else (r["model"], r["voice"])
        if segment_key(model, voice, t) != r["key16"]:
            raise SystemExit(f"ERROR: {r['id']}: key16 {r['key16']} is not {segment_key(model, voice, t)}")
        dst = segment_path(work / "cache" / model_dir(model), model, voice, t)
        stats["takes"] += 1
        if is_cached(dst):
            stats["present"] += 1
            continue
        save_take(dst, (data / r["file"]).read_bytes())
        stats["copied"] += 1
    print("import: " + json.dumps(stats))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="book_readalong: an English book read by Mistral into its own EPUB")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, epub=False, chapters=False):
        if epub:
            sp.add_argument("--epub", required=True, help="The book's EPUB")
        sp.add_argument("--work", required=True, help="Work dir of this book and voice (the cache)")
        sp.add_argument("--model", default=DEFAULT_MODEL, help="Mistral TTS model (default %(default)s)")
        sp.add_argument("--voice", default=DEFAULT_VOICE, help="Mistral voice name (default %(default)s)")
        sp.add_argument("--engine", choices=["mistral"], default="mistral",
                        help="Reading engine (Gemini books use gemini_readaloud.py)")
        sp.add_argument("--fallback", choices=["gemini", "none"], default="gemini",
                        help="Who reads a sentence Mistral's guardrail blocks (default gemini; none = left out)")
        sp.add_argument("--fallback-model", default=FALLBACK_MODEL)
        sp.add_argument("--fallback-voice", default=FALLBACK_VOICE, help="Default %(default)s")
        sp.add_argument("--phoneme-hints", type=Path, default=None,
                        help=f"word<TAB>IPA symbols, sent as Mistral phoneme_hints (default <work>/{PHONEME_HINTS_FILE})")
        sp.add_argument("--quota-ledger", default=str(SCRIPT_DIR / "out" / "quota_ledger.json"))
        sp.add_argument("--prep-llm", default="claude-sonnet-5-5", help="Preparation LLM (default %(default)s)")
        sp.add_argument("--bitrate", default="48k", help="MP3 bitrate of the read-along audio")
        if chapters:
            sp.add_argument("--first-ch", type=int, required=True, help="First spine index to read")
            sp.add_argument("--last-ch", type=int, required=True, help="Last spine index to read")

    sp = sub.add_parser("list-chapters", help="The EPUB's spine with chapter ids")
    sp.add_argument("--epub", required=True)
    sp.set_defaults(func=cmd_list_chapters)
    sp = sub.add_parser("prepare", help="Extract and prepare chapters (no reading)")
    common(sp, epub=True, chapters=True)
    sp.set_defaults(func=cmd_prepare)
    sp = sub.add_parser("read", help="Read prepared chapters into the cache")
    common(sp)
    sp.add_argument("--chapter", action="append", help="Chapter id (repeatable; default all)")
    sp.add_argument("--max-billed-chars", type=int, default=0,
                    help="Character cap of this run (0 = only the monthly cap)")
    sp.add_argument("--monthly-chars", type=int, default=MONTHLY_CHARS,
                    help="Billed characters a calendar month, all Voxtral models together (default %(default)s, "
                         "0 = no monthly cap)")
    sp.add_argument("--cache-only", action="store_true", help="Only count what is cached (exit 75 when not all)")
    sp.add_argument("--offline", action="store_true",
                    help="The real reading path with a client that fails every network call (proves a cache)")
    sp.set_defaults(func=cmd_read)
    sp = sub.add_parser("build", help="Build the read-along EPUB from the complete chapters")
    common(sp, epub=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--chapter", action="append")
    sp.set_defaults(func=cmd_build)
    sp = sub.add_parser("night", help="book-daily's night: read until the cap, then build")
    common(sp, epub=True, chapters=True)
    sp.add_argument("--output", required=True)
    sp.add_argument("--max-billed-chars", type=int, required=True, help="Character cap of this night")
    sp.add_argument("--monthly-chars", type=int, default=MONTHLY_CHARS,
                    help="Billed characters a calendar month, from the quota ledger (default %(default)s, "
                         "0 = no monthly cap)")
    sp.set_defaults(func=cmd_night)
    sp = sub.add_parser("status", help="Chapters complete; BOOK COMPLETE when all are")
    common(sp)
    sp.set_defaults(func=cmd_status)
    sp = sub.add_parser("import-reading", help="Bring a reading made by the Mao reading's scripts into a work dir")
    sp.add_argument("--data", required=True, help="The reading's data dir (ledger.jsonl, text/, wav/)")
    sp.add_argument("--work", required=True)
    sp.add_argument("--epub", default=None, help="The book's EPUB (chapter hrefs for the build)")
    sp.set_defaults(func=cmd_import_reading)
    args = p.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
