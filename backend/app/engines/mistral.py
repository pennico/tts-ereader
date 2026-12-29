"""Mistral Voxtral TTS adapter: the engine of the English read-along books.

Brings the one-off reader of the Mao reading (the first book read by Mistral, Howard voice, with scripts outside
this repo) into the repo. One REST call per text to `POST /v1/audio/speech` with MISTRAL_API_KEY; the reply is JSON
with the audio as base64 of a 24 kHz 16-bit mono RIFF WAV, and the billed characters come back in the
`x-ratelimit-input-characters-query-cost` header. Mistral gives no word timestamps (word_boundaries is None) and has
no rate or pitch control: rate/pitch are accepted for the TTSEngine interface and ignored.

What the Mao reading taught, and this module keeps:

- Errors are told apart by status and body, because they need different answers: a content-guardrail 403 is a block
  of this text (retry once, then the caller splits the text or another engine reads it), a 401 is the key, a 402 the
  prepaid credits, a 429 is either a per-minute rate limit (wait and retry) or a spending quota (stop at once, resume
  another day), and 5xx/network errors are transient (back off and retry).
- Short texts (headings, poem lines) sometimes come back with made-up words after the text; the sign is slow speech,
  so a short take that is too long is taken again. Long takes that are far too fast were cut off: one more take.
- Callers cache by the voice NAME ("howard"); the engine maps it to Mistral's voice id only for the request, so the
  cache keys of the Mao reading (sha1 of model|voice name|text) stay valid.

The key is read at call time and never put into a message, log line or exception.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from pathlib import Path

from app.engines.base import (
    ContentBlocked,
    EngineCreditsError,
    EngineError,
    EngineQuotaError,
    SynthesisResult,
    TTSEngine,
)
from app.utils.audio import pcm_to_wav

logger = logging.getLogger("tts_ereader.mistral")

API_URL = "https://api.mistral.ai/v1/audio/speech"
DEFAULT_MODEL = "voxtral-mini-tts-3-1"
# Refused at construction: the 2603 model is deprecated, and the "-latest" aliases are deprecated on 2027-02-28
# (an alias would also change voice under a running book).
DEPRECATED_MODELS = ("voxtral-mini-tts-2603",)
BILLED_HEADER = "x-ratelimit-input-characters-query-cost"

# The reply's audio: 24 kHz 16-bit mono. A fallback engine's audio must match it to sit in the same book.
SAMPLE_RATE = 24000

# The request context is 4096 tokens; the Mao reading sent paragraphs of up to 2,552 characters whole without
# trouble.
MAX_INPUT_CHARS = 3000

# Short-segment check (the Mao reading: on 6 short segments Mistral read the text and then added made-up words; the
# sign is slow speech). A take of a text of at most SHORT_MAX_CHARS is slow when it lasts longer than
# max(SHORT_MIN_SUSPECT_S, chars / SHORT_MIN_CPS) seconds; up to MAX_TAKES takes in all.
SHORT_MAX_CHARS = 80
SHORT_MIN_CPS = 7.5
SHORT_MIN_SUSPECT_S = 2.0
MAX_TAKES = 4
# Cut-off check (read_book.py's retry-short): a text over LONG_MIN_CHARS read faster than FAST_MAX_CPS characters a
# second lost its end; one more take, the longer one is kept.
LONG_MIN_CHARS = 200
FAST_MAX_CPS = 35.0
# Silence between the parts of a text read in several requests (context pieces, guardrail pieces).
PART_GAP_MS = 250

# Words in a 429 body (read_book.py): a billing refusal stops the run, a rate limit is waited out.
RATE_WORDS = ("rate limit", "capacity", "too many requests", "per minute", "requests per")
BILL_WORDS = ("quota", "billing", "budget", "credit", "payment", "spend", "exceeded your", "monthly", "limit reached",
              "insufficient", "subscription", "plan")
SERVER_STATUSES = (500, 502, 503, 504)

# English presets: lower-case name -> (voice id, gender, locale). Howard is the voice for English books
# (picked by ear in a blind test against David). The last three are the Voxtral 2 presets.
VOICES: dict[str, tuple[str, str, str]] = {
    "sheila": ("voice_478", "f", "en-US"),
    "margaret": ("voice_447", "f", "en-US"),
    "rob": ("voice_485", "m", "en-US"),
    "james": ("voice_3150", "m", "en-US"),
    "mary": ("voice_1787", "f", "en-GB"),
    "sky": ("voice_1786", "f", "en-GB"),
    "david": ("voice_1788", "m", "en-GB"),
    "harriet": ("voice_590", "f", "en-GB"),
    "fred": ("voice_591", "m", "en-GB"),
    "hugo": ("voice_3149", "m", "en-GB"),
    "howard": ("voice_3147", "m", "en-GB"),
    "paul": ("en_paul_neutral", "m", "en-US"),
    "jane": ("gb_jane_neutral", "f", "en-GB"),
    "oliver": ("gb_oliver_neutral", "m", "en-GB"),
}
_RAW_PRESET_ID = re.compile(r"^[a-z]{2}_[a-z]+_[a-z]+$")

# Sentence ends for cutting a text over the context limit: exactly build_job.py's SENT (the Mao reading's segmenting
# rule), so a book segmented here splits where the Mao reading did.
SEGMENT_SENT = re.compile(r"(?<=[.!?…”])\s+(?=[“A-Z(\[])")
# Sentence ends for reading a guardrail-blocked paragraph in parts: exactly read_book.py's SENT (it also cuts after a
# closing single quote and before an opening one), so the parts match the Mao reading's cached parts.
GUARDRAIL_SPLIT = re.compile(r"(?<=[.!?…”’])\s+(?=[“‘A-Z(\[])")


def resolve_voice(voice: str) -> str:
    """Mistral voice id for a preset name (any case) or a raw id ("voice_…" or a "gb_jane_neutral"-style preset id).
    Anything else is refused with the known names, so a typo never buys audio in a default voice."""
    v = (voice or "").strip()
    if v.lower() in VOICES:
        return VOICES[v.lower()][0]
    if v.startswith("voice_") or _RAW_PRESET_ID.match(v):
        return v
    raise EngineError(f"unknown Mistral voice {voice!r}; known voices: {', '.join(sorted(VOICES))}")


def _hard_cut(sentence: str, max_chars: int) -> list[str]:
    """A single sentence over max_chars: cut at the last whitespace before the limit (hard cut when there is none)."""
    out: list[str] = []
    rest = sentence
    while len(rest) > max_chars:
        head = rest[:max_chars + 1]
        cut = max(head.rfind(" "), head.rfind("\n"), head.rfind("\t"))
        if cut <= 0:
            out.append(rest[:max_chars])
            rest = rest[max_chars:]
        else:
            out.append(rest[:cut].rstrip())
            rest = rest[cut:].lstrip()
    if rest:
        out.append(rest)
    return out


def split_for_context(text: str, max_chars: int = MAX_INPUT_CHARS) -> list[str]:
    """Pieces of at most max_chars for one request each: the Mao reading's build_job.pieces() (a text within the
    limit whole; else its sentences packed greedily, joined with one space), plus a cut inside a sentence longer than
    the limit so no piece is ever over it."""
    if len(text) <= max_chars:
        return [text]
    out: list[str] = []
    cur = ""
    for sentence in SEGMENT_SENT.split(text):
        parts = _hard_cut(sentence, max_chars) if len(sentence) > max_chars else [sentence]
        for s in parts:
            if cur and len(cur) + 1 + len(s) > max_chars:
                out.append(cur)
                cur = s
            else:
                cur = (cur + " " + s).strip()
    return out + [cur]


def guardrail_pieces(text: str) -> list[str]:
    """The sentence parts the Mao reading split a blocked paragraph into (read_book.py: s00, s01, …), so cached
    parts keep their names."""
    return [x for x in GUARDRAIL_SPLIT.split(text) if x.strip()]


def _wav_parts(b: bytes) -> tuple[int, int, int, bytes] | None:
    """(sample rate, channels, bytes per sample, PCM data) of a RIFF/WAVE blob, by walking its chunks; a data size of
    0 or 0xFFFFFFFF (streamed WAV) means "to the end". None when it is not a WAV with fmt and data."""
    if len(b) < 12 or b[:4] != b"RIFF" or b[8:12] != b"WAVE":
        return None
    i, rate, channels, width = 12, None, None, None
    while i + 8 <= len(b):
        cid, size = b[i:i + 4], int.from_bytes(b[i + 4:i + 8], "little")
        if cid == b"fmt ":
            channels = int.from_bytes(b[i + 10:i + 12], "little")
            rate = int.from_bytes(b[i + 12:i + 16], "little")
            bits = int.from_bytes(b[i + 22:i + 24], "little")
            width = bits // 8
        elif cid == b"data":
            n = min(size, len(b) - i - 8) if size not in (0, 0xFFFFFFFF) else len(b) - i - 8
            if not rate or not channels or not width:
                return None
            return rate, channels, width, b[i + 8:i + 8 + n]
        i += 8 + size + (size & 1)
    return None


def wav_seconds(b: bytes) -> float | None:
    """Duration of a RIFF/WAVE reply (any sample format) from its fmt and data chunks (read_book.wav_seconds)."""
    parts = _wav_parts(b)
    if parts is None:
        return None
    rate, channels, width, pcm = parts
    return round(len(pcm) / (rate * channels * width), 3)


def load_phoneme_hints(path: str | Path) -> dict[str, list[str]]:
    """Read a hints file: UTF-8, one hint a line `word<TAB>IPA symbols separated by spaces` (IPA without stress
    marks), `#` starts a comment, blank lines are skipped. A bad line raises ValueError naming path:line."""
    hints: dict[str, list[str]] = {}
    p = Path(path)
    for n, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if "\t" not in line:
            raise ValueError(f"{p}:{n}: expected 'word<TAB>IPA symbols', got {raw!r}")
        word, ipa = line.split("\t", 1)
        word, symbols = word.strip(), ipa.split()
        if not word or not symbols:
            raise ValueError(f"{p}:{n}: empty word or IPA side in {raw!r}")
        hints[word] = symbols
    return hints


def hints_for(text: str, hints: dict[str, list[str]] | None) -> dict[str, list[str]]:
    """The hints whose word occurs in text as a whole word (case-sensitive): a request only carries what it needs."""
    if not hints:
        return {}
    return {w: s for w, s in hints.items() if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", text)}


def _header(resp, name: str) -> str | None:
    """A response header by name, case-insensitive (httpx headers are; a test's plain dict may not be)."""
    headers = getattr(resp, "headers", None) or {}
    value = headers.get(name)
    if value is None:
        for k, v in headers.items():
            if k.lower() == name:
                return v
    return value


class _Call:
    """Per-synthesize() accounting, so concurrent calls on one engine do not mix their usage."""

    def __init__(self):
        self.billed = 0
        self.requests = 0
        self.takes = 0
        self.flag = ""
        self.pieces = 0
        self.blocked_parts: list[int] = []
        self.fallback: str | None = None

    def usage(self) -> dict:
        return {"billed_chars": self.billed, "requests": self.requests, "takes": self.takes, "flag": self.flag,
                "pieces": self.pieces, "blocked_parts": list(self.blocked_parts), "fallback": self.fallback}


class MistralTTSEngine(TTSEngine):
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        language: str = "en",
        api_key: str | None = None,
        client=None,
        phoneme_hints: dict[str, list[str]] | str | Path | None = None,
        char_budget: int | None = None,
        fallback: tuple[TTSEngine, str] | None = None,
        short_check: bool = True,
        max_input_chars: int = MAX_INPUT_CHARS,
        rate_limit_delays: tuple[float, ...] = (20, 40, 60, 90, 120, 180, 240, 300),
        server_delays: tuple[float, ...] = (15, 30, 60, 120, 240, 300),
        guardrail_retry_delay: float = 2.0,
        unknown_429_retries: int = 2,
        timeout: float = 300.0,
    ):
        """client: injectable httpx-like async client (tests pass a fake). phoneme_hints: a dict or the path of a
        hints file (load_phoneme_hints). char_budget: the most billed characters this engine may spend (checked
        before every request, retakes included). fallback: (engine, voice) that reads what the guardrail keeps
        blocking; None = ContentBlocked reaches the caller. The delay tuples are the waits between retries (tests
        pass zeros or record them through self._sleep)."""
        if model in DEPRECATED_MODELS or model.endswith("-latest"):
            raise EngineError(f"Mistral model {model!r} is deprecated or an alias; use {DEFAULT_MODEL!r}")
        if fallback is not None and (len(fallback) != 2 or not isinstance(fallback[0], TTSEngine)):
            raise EngineError("fallback must be a (TTSEngine, voice) pair")
        self.model = model
        self.language = language
        self._api_key = api_key
        self._client = client
        if isinstance(phoneme_hints, (str, Path)):
            phoneme_hints = load_phoneme_hints(phoneme_hints)
        self.phoneme_hints: dict[str, list[str]] = dict(phoneme_hints or {})
        self.char_budget = char_budget
        self.fallback = fallback
        self.short_check = short_check
        self.max_input_chars = max_input_chars
        self.rate_limit_delays = tuple(rate_limit_delays)
        self.server_delays = tuple(server_delays)
        self.guardrail_retry_delay = guardrail_retry_delay
        self.unknown_429_retries = unknown_429_retries
        self.timeout = timeout
        self._sleep = asyncio.sleep
        # Instrumentation for the quota ledger: requests that got an HTTP answer (any status), billed characters,
        # guardrail blocks raised, extra takes of the short/fast checks, and the last call's usage.
        self.request_count = 0
        self.billed_chars = 0
        self.blocked_count = 0
        self.retake_count = 0
        self.last_usage: dict | None = None

    @property
    def name(self) -> str:
        return "mistral"

    @property
    def display_name(self) -> str:
        return "Mistral Voxtral TTS"

    def _key(self) -> str | None:
        return self._api_key or os.environ.get("MISTRAL_API_KEY")

    def is_available(self) -> bool:
        if not self._key():
            return False
        try:
            import httpx  # noqa: F401
        except ImportError:
            return False
        return True

    async def list_voices(self, language: str | None = None) -> list[dict]:
        out = []
        for name, (_vid, gender, locale) in VOICES.items():
            if language and not locale.lower().startswith(language.lower()):
                continue
            out.append({"name": name, "display_name": name.title(),
                        "gender": "Male" if gender == "m" else "Female", "locale": locale})
        return out

    # ── one request ────────────────────────────────────────────────────────

    def _budget_allows(self, text: str) -> bool:
        return self.char_budget is None or self.billed_chars + len(text) <= self.char_budget

    def _check_budget(self, text: str) -> None:
        if self.char_budget is not None and self.billed_chars + len(text) > self.char_budget:
            raise EngineQuotaError(
                f"character budget reached: {self.billed_chars} billed + {len(text)} would pass {self.char_budget}")

    async def _send(self, body: dict):
        """POST once; the HTTP response, or the exception the client raised (network errors are retried)."""
        key = self._key()
        if not key:
            raise EngineError("MISTRAL_API_KEY not set")
        client = self._client
        if client is None:
            import httpx

            client = httpx.AsyncClient(timeout=self.timeout)
        try:
            return await client.post(API_URL, json=body,
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        finally:
            if self._client is None:
                await client.aclose()

    async def _request(self, text: str, voice_id: str, hints: dict[str, list[str]], call: _Call) -> bytes:
        """Read text in one request, sorting the replies as the Mao reading did. Returns the reply's WAV bytes."""
        body = {"model": self.model, "input": text, "voice_id": voice_id, "language": self.language,
                "response_format": "wav"}
        if hints:
            body["phoneme_hints"] = hints
        rate_tries = unknown_tries = server_tries = 0
        guard_retried = False
        while True:
            self._check_budget(text)
            try:
                resp = await self._send(body)
            except EngineError:
                raise
            except Exception as e:
                # Network error, no HTTP answer: back off like a 5xx.
                if server_tries >= len(self.server_delays):
                    raise EngineError(f"Mistral request failed: {type(e).__name__}: {str(e)[:200]}") from e
                logger.warning("Mistral network error (%s), retry in %ss", type(e).__name__,
                               self.server_delays[server_tries])
                await self._sleep(self.server_delays[server_tries])
                server_tries += 1
                continue
            self.request_count += 1
            call.requests += 1
            status = resp.status_code
            if status == 200:
                return self._audio_of(resp, text, call)
            msg = resp.text or ""
            low = msg.lower()
            if status == 403 and "guardrail" in low:
                if not guard_retried:
                    guard_retried = True
                    await self._sleep(self.guardrail_retry_delay)
                    continue
                self.blocked_count += 1
                raise ContentBlocked(f"Mistral guardrail blocked the text ({len(text)} characters)",
                                     text=text, body=msg[:600])
            if status == 401:
                raise EngineError(f"Mistral refused the API key (401): {msg[:300]}")
            if status == 402:
                raise EngineCreditsError(f"Mistral credits used up (402): {msg[:300]}")
            if status == 403:
                raise EngineError(f"Mistral API error 403: {msg[:300]}")
            if status == 429:
                billing = any(w in low for w in BILL_WORDS)
                rate = any(w in low for w in RATE_WORDS)
                if billing and not rate:
                    raise EngineQuotaError(f"Mistral quota refusal (429): {msg[:300]}")
                if rate:
                    if rate_tries >= len(self.rate_limit_delays):
                        raise EngineQuotaError(f"Mistral rate limit still hit after {rate_tries} waits: {msg[:300]}")
                    delay = self.rate_limit_delays[rate_tries]
                    rate_tries += 1
                else:
                    if unknown_tries >= self.unknown_429_retries or not self.rate_limit_delays:
                        raise EngineQuotaError(f"Mistral 429 not understood after {unknown_tries} retries: {msg[:300]}")
                    delay = self.rate_limit_delays[min(unknown_tries, len(self.rate_limit_delays) - 1)]
                    unknown_tries += 1
                logger.warning("Mistral 429, retry in %ss: %s", delay, msg[:160])
                await self._sleep(delay)
                continue
            if status in SERVER_STATUSES:
                if server_tries >= len(self.server_delays):
                    raise EngineError(f"Mistral API error {status} after {server_tries} retries: {msg[:300]}")
                logger.warning("Mistral %s, retry in %ss", status, self.server_delays[server_tries])
                await self._sleep(self.server_delays[server_tries])
                server_tries += 1
                continue
            raise EngineError(f"Mistral API error {status}: {msg[:300]}")

    def _audio_of(self, resp, text: str, call: _Call) -> bytes:
        try:
            data = resp.json()
            audio = base64.b64decode(data["audio_data"])
        except Exception as e:
            raise EngineError(f"unexpected Mistral reply: no audio_data ({type(e).__name__})") from e
        if _wav_parts(audio) is None:
            raise EngineError("unexpected Mistral reply: audio_data is not a RIFF WAV")
        cost = _header(resp, BILLED_HEADER)
        try:
            billed = int(cost) if cost is not None else len(text)
        except ValueError:
            billed = len(text)
        self.billed_chars += billed
        call.billed += billed
        return audio

    # ── takes: the short and fast checks ───────────────────────────────────

    @staticmethod
    def _slow(text: str, secs: float) -> bool:
        return len(text) <= SHORT_MAX_CHARS and secs > max(SHORT_MIN_SUSPECT_S, len(text) / SHORT_MIN_CPS)

    @staticmethod
    def _fast(text: str, secs: float) -> bool:
        return len(text) > LONG_MIN_CHARS and secs < len(text) / FAST_MAX_CPS

    async def _take(self, text: str, voice_id: str, hints: dict[str, list[str]], call: _Call) -> bytes:
        """One text, one or more takes: a slow short take is taken again (up to MAX_TAKES in all; first good one,
        else the shortest, flagged slow-short), a fast long take once more (the longer kept, fast-long if still).
        A retake the character budget cannot pay for is not tried: the take already bought is kept, flagged
        "<check>-budget", so nothing billed is thrown away (the caller may retake it on a later run)."""
        audio = await self._request(text, voice_id, hints, call)
        call.takes += 1
        if not self.short_check:
            return audio
        secs = wav_seconds(audio) or 0.0
        if self._slow(text, secs):
            takes = [(secs, audio)]
            while len(takes) < MAX_TAKES:
                if not self._budget_allows(text):
                    call.flag = call.flag or "slow-short-budget"
                    return min(takes, key=lambda t: t[0])[1]
                again = await self._request(text, voice_id, hints, call)
                call.takes += 1
                self.retake_count += 1
                s = wav_seconds(again) or 0.0
                if not self._slow(text, s):
                    return again
                takes.append((s, again))
            call.flag = call.flag or "slow-short"
            logger.warning("Mistral short text still slow after %d takes (%d characters)", len(takes), len(text))
            return min(takes, key=lambda t: t[0])[1]
        if self._fast(text, secs):
            if not self._budget_allows(text):
                call.flag = call.flag or "fast-long-budget"
                return audio
            again = await self._request(text, voice_id, hints, call)
            call.takes += 1
            self.retake_count += 1
            s = wav_seconds(again) or 0.0
            best_s, best = (s, again) if s > secs else (secs, audio)
            if self._fast(text, best_s):
                call.flag = call.flag or "fast-long"
            return best
        return audio

    # ── guardrail fallback ─────────────────────────────────────────────────

    async def _read_guarded(self, text: str, voice_id: str, hints: dict[str, list[str]], call: _Call,
                            offset: int) -> list[bytes]:
        """WAVs that together read text. Without a fallback engine a guardrail block propagates. With one, a blocked
        text is read in guardrail_pieces(): Mistral reads each, a piece blocked again goes to the fallback engine
        (its index, counted from offset, lands in blocked_parts); a text of one piece goes to the fallback whole."""
        try:
            return [await self._take(text, voice_id, hints, call)]
        except ContentBlocked:
            if self.fallback is None:
                raise
        fb_engine, fb_voice = self.fallback
        call.fallback = fb_engine.name
        pieces = guardrail_pieces(text) or [text]
        if len(pieces) == 1:
            call.blocked_parts.append(offset)
            return [await self._fallback_read(text)]
        out = []
        for i, piece in enumerate(pieces):
            try:
                out.append(await self._take(piece, voice_id, hints_for(piece, hints), call))
            except ContentBlocked:
                call.blocked_parts.append(offset + i)
                out.append(await self._fallback_read(piece))
        return out

    async def _fallback_read(self, text: str) -> bytes:
        fb_engine, fb_voice = self.fallback
        res = await fb_engine.synthesize(text, fb_voice)
        parts = _wav_parts(res.audio) if res.format == "wav" else None
        if parts is None:
            raise EngineError(f"fallback engine {fb_engine.name} gave {res.format}, not a WAV to join")
        if parts[:3] != (SAMPLE_RATE, 1, 2):
            raise EngineError(f"fallback engine {fb_engine.name} gave {parts[0]} Hz/{parts[1]} ch/{parts[2] * 8} bit, "
                              f"not Mistral's {SAMPLE_RATE} Hz 16-bit mono")
        return res.audio

    # ── synthesize ─────────────────────────────────────────────────────────

    async def synthesize(
        self,
        text: str,
        voice: str,
        rate: float = 1.0,
        pitch: float = 0.0,
        phoneme_hints: dict[str, list[str]] | None = None,
    ) -> SynthesisResult:
        """Read text in voice (a VOICES name or a raw id). rate and pitch are ignored: Mistral has no such control.
        phoneme_hints are merged over the engine's; only those whose word is in the text are sent. A text over
        max_input_chars is read in split_for_context() pieces and joined with PART_GAP_MS of silence.
        usage: billed_chars, requests, takes, flag ("", "slow-short", "fast-long"), pieces, blocked_parts (the
        guardrail pieces the fallback engine read, numbered across the context pieces), fallback (its name)."""
        voice_id = resolve_voice(voice)
        merged = dict(self.phoneme_hints)
        merged.update(phoneme_hints or {})
        call = _Call()
        pieces = split_for_context(text, self.max_input_chars)
        call.pieces = len(pieces)
        wavs: list[bytes] = []
        offset = 0
        for piece in pieces:
            wavs += await self._read_guarded(piece, voice_id, hints_for(piece, merged), call, offset)
            offset += len(guardrail_pieces(piece)) or 1
        audio = wavs[0] if len(wavs) == 1 else self._join(wavs)
        sample_rate, channels, width, pcm = _wav_parts(audio)
        usage = call.usage()
        self.last_usage = usage
        return SynthesisResult(
            audio=audio,
            sample_rate=sample_rate,
            duration_ms=len(pcm) / (sample_rate * channels * width) * 1000.0,
            format="wav",
            word_boundaries=None,
            usage=usage,
        )

    @staticmethod
    def _join(wavs: list[bytes]) -> bytes:
        """One WAV of several, PART_GAP_MS of silence between them; all must share rate, channels and width."""
        parts = [_wav_parts(w) for w in wavs]
        if any(p is None for p in parts):
            raise EngineError("cannot join: a part is not a WAV")
        rate, channels, width = parts[0][:3]
        if any(p[:3] != (rate, channels, width) for p in parts):
            shapes = sorted({f"{p[0]} Hz/{p[1]} ch/{p[2] * 8} bit" for p in parts})
            raise EngineError(f"cannot join parts of different formats: {', '.join(shapes)}")
        gap = b"\x00" * (int(rate * PART_GAP_MS / 1000) * channels * width)
        return pcm_to_wav(gap.join(p[3] for p in parts), rate, channels, width)
