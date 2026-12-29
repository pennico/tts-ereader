"""Unit tests for the Mistral Voxtral TTS adapter.

No network: a fake httpx-like client answers from the reply fixtures in tests/fixtures/mistral/ (the guardrail one is
recorded from the Mao reading, the other errors are modeled on Mistral's error shape). All audio is synthetic.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
from app.engines import factory
from app.engines import mistral as M
from app.engines.base import (
    ContentBlocked,
    EngineCreditsError,
    EngineError,
    EngineQuotaError,
    SynthesisResult,
    TTSEngine,
)
from app.engines.mistral import MistralTTSEngine
from app.utils.audio import pcm_to_wav

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "mistral"
KEY = "test-key-not-real"


def _wav(seconds: float, rate: int = 24000, value: int = 0) -> bytes:
    sample = int(value).to_bytes(2, "little", signed=True)
    return pcm_to_wav(sample * int(rate * seconds), rate)


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class _Resp:
    def __init__(self, status_code: int, body, headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        self.headers = dict(headers or {})

    def json(self):
        return json.loads(self.text)


def _from_fixture(name: str) -> _Resp:
    fx = _fixture(name)
    return _Resp(fx["status"], fx["body"], fx["headers"])


def _ok(seconds: float = 1.0, cost: str | None = "34", rate: int = 24000) -> _Resp:
    fx = _fixture("ok")
    body = dict(fx["body"])
    body["audio_data"] = base64.b64encode(_wav(seconds, rate)).decode()
    headers = dict(fx["headers"])
    if cost is None:
        headers.pop(M.BILLED_HEADER)
    else:
        headers[M.BILLED_HEADER] = cost
    return _Resp(200, body, headers)


class _Client:
    """Answers queued replies in order; a reply that is an Exception is raised (a network error); a callable gets
    the request body and returns the reply."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    async def post(self, url, json=None, headers=None):
        self.requests.append({"url": url, "json": json, "headers": headers})
        r = self.replies.pop(0)
        if callable(r) and not isinstance(r, _Resp):
            r = r(json)
        if isinstance(r, Exception):
            raise r
        return r


def _engine(replies, **kw) -> tuple[MistralTTSEngine, _Client, list]:
    client = _Client(replies)
    engine = MistralTTSEngine(api_key=KEY, client=client, **kw)
    waits: list = []

    async def fake_sleep(s):
        waits.append(s)

    engine._sleep = fake_sleep
    return engine, client, waits


SHORT = "Chapter One. The Start."  # 23 characters: slow above max(2.0, 23 / 7.5) = 3.07 s


# ── request body, headers, accounting ──────────────────────────────────────


@pytest.mark.asyncio
async def test_body_headers_and_billing_from_header():
    engine, client, _ = _engine([_ok(1.0, cost="34")])
    res = await engine.synthesize("Hello there, reader.", "Howard")
    assert isinstance(res, SynthesisResult)
    req = client.requests[0]
    assert req["url"] == M.API_URL
    assert req["json"] == {"model": "voxtral-mini-tts-3-1", "input": "Hello there, reader.", "voice_id": "voice_3147",
                           "language": "en", "response_format": "wav"}
    assert req["headers"]["Authorization"] == f"Bearer {KEY}"
    assert KEY not in json.dumps(req["json"])
    assert res.sample_rate == 24000 and res.format == "wav" and res.word_boundaries is None
    assert res.duration_ms == pytest.approx(1000.0)
    assert res.audio[:4] == b"RIFF"
    assert engine.billed_chars == 34 and engine.request_count == 1
    assert res.usage == {"billed_chars": 34, "requests": 1, "takes": 1, "flag": "", "pieces": 1,
                         "blocked_parts": [], "fallback": None}
    assert engine.last_usage == res.usage


@pytest.mark.asyncio
async def test_billing_falls_back_to_text_length_without_header():
    text = "No header on this one."
    engine, _, _ = _engine([_ok(1.0, cost=None)])
    res = await engine.synthesize(text, "david")
    assert engine.billed_chars == len(text) and res.usage["billed_chars"] == len(text)


@pytest.mark.asyncio
async def test_reply_audio_kept_as_sent_for_one_request():
    reply = _ok(1.0)
    engine, _, _ = _engine([reply])
    res = await engine.synthesize("Kept as sent.", "howard")
    assert res.audio == base64.b64decode(reply.json()["audio_data"])


@pytest.mark.asyncio
async def test_not_a_wav_reply_is_an_engine_error():
    engine, _, _ = _engine([_Resp(200, {"audio_data": base64.b64encode(b"not audio").decode()})])
    with pytest.raises(EngineError, match="unexpected Mistral reply"):
        await engine.synthesize("Hello.", "howard")
    engine, _, _ = _engine([_Resp(200, {"something": "else"})])
    with pytest.raises(EngineError, match="unexpected Mistral reply"):
        await engine.synthesize("Hello.", "howard")


# ── error classification ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rate_limit_429_retried_then_ok():
    engine, client, waits = _engine([_from_fixture("rate_limit_429"), _from_fixture("rate_limit_429"), _ok()],
                                    rate_limit_delays=(5, 7, 9))
    res = await engine.synthesize("Hello.", "howard")
    assert res.audio[:4] == b"RIFF"
    assert waits == [5, 7] and len(client.requests) == 3
    assert engine.request_count == 3 and res.usage["requests"] == 3
    assert engine.billed_chars == 34  # only the 200 is billed


@pytest.mark.asyncio
async def test_rate_limit_429_exhausted_is_quota_error():
    engine, client, waits = _engine([_from_fixture("rate_limit_429")] * 3, rate_limit_delays=(1, 2))
    with pytest.raises(EngineQuotaError):
        await engine.synthesize("Hello.", "howard")
    assert waits == [1, 2] and len(client.requests) == 3


@pytest.mark.asyncio
async def test_quota_429_stops_at_once():
    engine, client, waits = _engine([_from_fixture("quota_429"), _ok()])
    with pytest.raises(EngineQuotaError) as e:
        await engine.synthesize("Hello.", "howard")
    assert not isinstance(e.value, EngineCreditsError)
    assert len(client.requests) == 1 and waits == []


@pytest.mark.asyncio
async def test_unknown_429_retried_then_quota_error():
    odd = _Resp(429, {"object": "error", "message": "Something odd happened", "type": "unknown"})
    engine, client, waits = _engine([odd, odd, odd, _ok()], rate_limit_delays=(3, 4, 5), unknown_429_retries=2)
    with pytest.raises(EngineQuotaError, match="not understood"):
        await engine.synthesize("Hello.", "howard")
    assert len(client.requests) == 3 and waits == [3, 4]


@pytest.mark.asyncio
async def test_503_retried_then_ok():
    engine, client, waits = _engine([_from_fixture("server_503"), _ok()], server_delays=(11, 22))
    res = await engine.synthesize("Hello.", "howard")
    assert res.audio[:4] == b"RIFF" and waits == [11] and len(client.requests) == 2


@pytest.mark.asyncio
async def test_503_exhausted_is_engine_error_not_quota():
    engine, client, waits = _engine([_from_fixture("server_503")] * 3, server_delays=(1, 2))
    with pytest.raises(EngineError, match="503") as e:
        await engine.synthesize("Hello.", "howard")
    assert not isinstance(e.value, EngineQuotaError)
    assert waits == [1, 2] and len(client.requests) == 3


@pytest.mark.asyncio
async def test_network_error_retried_and_not_counted_as_request():
    engine, client, waits = _engine([ConnectionError("reset by peer"), _ok()], server_delays=(8,))
    res = await engine.synthesize("Hello.", "howard")
    assert res.audio[:4] == b"RIFF" and waits == [8]
    assert len(client.requests) == 2 and engine.request_count == 1  # only the answered one


@pytest.mark.asyncio
async def test_network_error_exhausted_is_engine_error():
    engine, _, _ = _engine([ConnectionError("down")] * 2, server_delays=(0,))
    with pytest.raises(EngineError, match="ConnectionError") as e:
        await engine.synthesize("Hello.", "howard")
    assert not isinstance(e.value, EngineQuotaError)
    assert KEY not in str(e.value)


@pytest.mark.asyncio
async def test_401_is_engine_error_not_quota():
    engine, client, _ = _engine([_from_fixture("key_401"), _ok()])
    with pytest.raises(EngineError, match="401") as e:
        await engine.synthesize("Hello.", "howard")
    assert not isinstance(e.value, EngineQuotaError)
    assert KEY not in str(e.value) and len(client.requests) == 1


@pytest.mark.asyncio
async def test_402_is_credits_error():
    engine, client, _ = _engine([_from_fixture("credits_402"), _ok()])
    with pytest.raises(EngineCreditsError):
        await engine.synthesize("Hello.", "howard")
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_other_403_and_400_are_engine_errors():
    engine, _, _ = _engine([_Resp(403, {"message": "Forbidden"})])
    with pytest.raises(EngineError, match="403") as e:
        await engine.synthesize("Hello.", "howard")
    assert not isinstance(e.value, (ContentBlocked, EngineQuotaError))
    engine, client, _ = _engine([_Resp(422, {"message": "bad voice"})])
    with pytest.raises(EngineError, match="Mistral API error 422: .*bad voice"):
        await engine.synthesize("Hello.", "howard")
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_guardrail_retried_once_then_content_blocked():
    text = "A paragraph the filter refuses."
    engine, client, waits = _engine([_from_fixture("guardrail_403")] * 2, guardrail_retry_delay=2.0)
    with pytest.raises(ContentBlocked) as e:
        await engine.synthesize(text, "howard")
    assert e.value.text == text
    recorded = json.dumps(_fixture("guardrail_403")["body"], separators=(",", ":"))
    assert e.value.body == recorded[:600]
    assert "guardrail_violation" in e.value.body
    assert len(client.requests) == 2 and waits == [2.0]
    assert engine.blocked_count == 1 and engine.request_count == 2


@pytest.mark.asyncio
async def test_guardrail_then_ok_on_retry():
    engine, client, _ = _engine([_from_fixture("guardrail_403"), _ok()])
    res = await engine.synthesize("Blocked once, then fine.", "howard")
    assert res.audio[:4] == b"RIFF" and engine.blocked_count == 0 and len(client.requests) == 2


# ── guardrail fallback hook ────────────────────────────────────────────────


class _FallbackEngine(TTSEngine):
    def __init__(self, seconds: float = 0.5, rate: int = 24000):
        self.texts: list[str] = []
        self.seconds = seconds
        self.rate = rate

    @property
    def name(self):
        return "gemini"

    @property
    def display_name(self):
        return "Fake Gemini"

    async def list_voices(self, language=None):
        return []

    async def synthesize(self, text, voice, rate=1.0, pitch=0.0):
        self.texts.append(text)
        return SynthesisResult(audio=_wav(self.seconds, self.rate), sample_rate=self.rate,
                               duration_ms=self.seconds * 1000, format="wav")


@pytest.mark.asyncio
async def test_fallback_reads_only_the_piece_still_blocked():
    s0, s1, s2 = "The first sentence is fine.", "The second one is blocked.", "The third is fine again."
    para = f"{s0} {s1} {s2}"
    guard = _from_fixture("guardrail_403")

    def reply(body):
        if body["input"] == s1 or body["input"] == para:
            return guard
        return _ok(1.0)

    fb = _FallbackEngine(seconds=0.5)
    engine, client, _ = _engine([reply] * 8, fallback=(fb, "Rami"))
    res = await engine.synthesize(para, "howard")
    inputs = [r["json"]["input"] for r in client.requests]
    assert inputs == [para, para, s0, s1, s1, s2]
    assert fb.texts == [s1]
    assert res.usage["blocked_parts"] == [1] and res.usage["fallback"] == "gemini"
    # 1.0 + 0.25 + 0.5 + 0.25 + 1.0 seconds
    assert res.duration_ms == pytest.approx(3000.0)
    assert res.sample_rate == 24000
    assert engine.blocked_count == 2  # the paragraph, then the middle sentence


@pytest.mark.asyncio
async def test_fallback_reads_a_single_sentence_whole():
    text = "One sentence that stays blocked."
    fb = _FallbackEngine(seconds=0.8)
    engine, client, _ = _engine([_from_fixture("guardrail_403")] * 2, fallback=(fb, "Rami"))
    res = await engine.synthesize(text, "howard")
    assert fb.texts == [text] and len(client.requests) == 2
    assert res.usage["blocked_parts"] == [0] and res.usage["fallback"] == "gemini"
    assert res.duration_ms == pytest.approx(800.0)


@pytest.mark.asyncio
async def test_fallback_with_another_sample_rate_is_refused():
    fb = _FallbackEngine(rate=16000)
    engine, _, _ = _engine([_from_fixture("guardrail_403")] * 2, fallback=(fb, "Rami"))
    with pytest.raises(EngineError, match="16000"):
        await engine.synthesize("Blocked.", "howard")


# ── short-segment and cut-off checks ───────────────────────────────────────


@pytest.mark.asyncio
async def test_short_babble_retaken_and_normal_take_kept():
    engine, client, _ = _engine([_ok(6.0), _ok(1.5)])
    res = await engine.synthesize(SHORT, "howard")
    assert len(client.requests) == 2 and engine.retake_count == 1
    assert res.duration_ms == pytest.approx(1500.0)
    assert res.usage["takes"] == 2 and res.usage["flag"] == "" and res.usage["billed_chars"] == 68


@pytest.mark.asyncio
async def test_short_always_slow_keeps_the_shortest_and_flags():
    engine, client, _ = _engine([_ok(6.0), _ok(5.0), _ok(7.0), _ok(5.5)])
    res = await engine.synthesize(SHORT, "howard")
    assert len(client.requests) == M.MAX_TAKES and engine.retake_count == M.MAX_TAKES - 1
    assert res.duration_ms == pytest.approx(5000.0)
    assert res.usage["flag"] == "slow-short" and res.usage["takes"] == M.MAX_TAKES


@pytest.mark.asyncio
async def test_short_check_bounds():
    assert not MistralTTSEngine._slow(SHORT, 3.0)  # 23 / 7.5 = 3.07 s allowed
    assert MistralTTSEngine._slow(SHORT, 3.1)
    assert not MistralTTSEngine._slow("Hi.", 1.9) and MistralTTSEngine._slow("Hi.", 2.1)  # 2 s floor
    assert not MistralTTSEngine._slow("x" * 81, 60.0)  # only short texts
    engine, client, _ = _engine([_ok(6.0)], short_check=False)
    res = await engine.synthesize(SHORT, "howard")
    assert len(client.requests) == 1 and res.usage["flag"] == ""


@pytest.mark.asyncio
async def test_long_fast_take_retaken_once_and_longer_kept():
    text = ("Word " * 60).strip() + "."  # 300 characters: fast below 300 / 35 = 8.57 s
    engine, client, _ = _engine([_ok(4.0), _ok(15.0)])
    res = await engine.synthesize(text, "howard")
    assert len(client.requests) == 2 and engine.retake_count == 1
    assert res.duration_ms == pytest.approx(15000.0) and res.usage["flag"] == ""
    engine, client, _ = _engine([_ok(4.0), _ok(3.0)])
    res = await engine.synthesize(text, "howard")
    assert len(client.requests) == 2
    assert res.duration_ms == pytest.approx(4000.0) and res.usage["flag"] == "fast-long"


# ── character budget ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_budget_refuses_before_sending():
    engine, client, _ = _engine([_ok()], char_budget=10)
    with pytest.raises(EngineQuotaError, match="character budget reached"):
        await engine.synthesize("Longer than ten characters.", "howard")
    assert client.requests == [] and engine.request_count == 0


@pytest.mark.asyncio
async def test_budget_stops_a_retake_but_keeps_the_bought_take():
    # The first take bills 23 (header), the retake would need 23 more: 46 > 40.
    # The retake is not sent; the billed take is returned, flagged, not thrown away.
    engine, client, _ = _engine([_ok(6.0, cost="23"), _ok(1.0)], char_budget=40)
    res = await engine.synthesize(SHORT, "howard")
    assert len(client.requests) == 1 and engine.billed_chars == 23
    assert res.usage["flag"] == "slow-short-budget" and res.usage["takes"] == 1
    assert res.duration_ms == pytest.approx(6000, abs=50)
    # the next text does not fit at all: refused before sending
    with pytest.raises(EngineQuotaError, match="character budget reached"):
        await engine.synthesize(SHORT, "howard")
    assert len(client.requests) == 1


# ── context limit ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_text_over_the_limit_read_in_pieces_and_joined():
    sentences = [f"Sentence number {i} is here." for i in range(12)]
    text = " ".join(sentences)
    engine, client, _ = _engine([_ok(1.0)] * 10, max_input_chars=100)
    res = await engine.synthesize(text, "howard")
    inputs = [r["json"]["input"] for r in client.requests]
    assert len(inputs) > 1 and all(len(x) <= 100 for x in inputs)
    assert " ".join(inputs) == text
    n = len(inputs)
    assert res.usage["pieces"] == n and res.usage["requests"] == n
    assert res.duration_ms == pytest.approx(n * 1000.0 + (n - 1) * M.PART_GAP_MS)


@pytest.mark.asyncio
async def test_pieces_of_different_rates_are_not_joined():
    text = "First sentence here. Second sentence here."
    engine, _, _ = _engine([_ok(1.0, rate=24000), _ok(1.0, rate=22050)], max_input_chars=25)
    with pytest.raises(EngineError, match="different formats"):
        await engine.synthesize(text, "howard")


def _kit_pieces(text: str, maxc: int) -> list[str]:
    """The Mao reading's build_job.pieces() (MAXC made a parameter): the reference split_for_context keeps."""
    sent = re.compile(r"(?<=[.!?…”])\s+(?=[“A-Z(\[])")
    if len(text) <= maxc:
        return [text]
    out, cur = [], ""
    for s in sent.split(text):
        if cur and len(cur) + 1 + len(s) > maxc:
            out.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    return out + [cur]


def test_split_for_context_matches_build_job_pieces():
    parts = []
    for i in range(400):
        q = "“Quoted words,” he said." if i % 7 == 0 else f"Plain sentence {i} with some words in it!"
        parts.append(q if i % 5 else f"(Aside {i}) {q}")
    text = "  ".join(parts[:200]) + " " + " ".join(parts[200:]) + "\n[Note] The end…"
    for maxc in (3000, 500, 120):
        assert M.split_for_context(text, maxc) == _kit_pieces(text, maxc)
    assert M.split_for_context("short", 3000) == ["short"]
    assert M.split_for_context("x" * 3000) == ["x" * 3000]


def test_split_for_context_cuts_an_overlong_sentence():
    long_sentence = " ".join(["word"] * 200)  # 999 characters, no sentence end
    text = "Start here. " + long_sentence + ". End."
    pieces = M.split_for_context(text, 100)
    assert all(len(p) <= 100 for p in pieces)
    assert " ".join(pieces).split() == text.split()
    pieces = M.split_for_context("y" * 250, 100)
    assert pieces == ["y" * 100, "y" * 100, "y" * 50]


def test_patterns_are_the_mao_readings():
    assert M.SEGMENT_SENT.pattern == r"(?<=[.!?…”])\s+(?=[“A-Z(\[])"
    assert M.GUARDRAIL_SPLIT.pattern == r"(?<=[.!?…”’])\s+(?=[“‘A-Z(\[])"
    # The guardrail split also cuts at single quotes; the segment split does not.
    text = "He said ‘no.’ ‘Yes.’ Then. "
    assert M.guardrail_pieces(text) == ["He said ‘no.’", "‘Yes.’", "Then. "]
    assert M.SEGMENT_SENT.split(text) == [text]


def test_wav_seconds():
    assert M.wav_seconds(_wav(1.5)) == pytest.approx(1.5)
    assert M.wav_seconds(b"nope") is None
    streamed = bytearray(_wav(1.0))
    streamed[40:44] = (0xFFFFFFFF).to_bytes(4, "little")  # data size unknown: to the end
    assert M.wav_seconds(bytes(streamed)) == pytest.approx(1.0)


# ── phoneme hints ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_phoneme_hints_only_for_words_present():
    hints = {"Mao": ["m", "aʊ"], "Hunan": ["h", "u", "n", "a", "n"], "Yan": ["j", "ɛ", "n"]}
    engine, client, _ = _engine([_ok(), _ok()], phoneme_hints={"Mao": ["m", "aʊ"]})
    await engine.synthesize("Mao went to Hunan, not Yanan.", "howard", phoneme_hints=hints)
    assert client.requests[0]["json"]["phoneme_hints"] == {"Mao": ["m", "aʊ"], "Hunan": ["h", "u", "n", "a", "n"]}
    await engine.synthesize("Nothing to hint here, mao.", "howard")
    assert "phoneme_hints" not in client.requests[1]["json"]


def test_load_phoneme_hints(tmp_path):
    p = tmp_path / "hints.tsv"
    p.write_text("# names\nMao\tm aʊ\n\nHunan\th u n a n  # province\n", encoding="utf-8")
    assert M.load_phoneme_hints(p) == {"Mao": ["m", "aʊ"], "Hunan": ["h", "u", "n", "a", "n"]}
    p.write_text("Mao\tm aʊ\nbroken line\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"hints\.tsv:2:"):
        M.load_phoneme_hints(p)
    p.write_text("# x\n\nMao\t   \n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"hints\.tsv:3:"):
        M.load_phoneme_hints(p)
    ok = tmp_path / "ok.tsv"
    ok.write_text("Mao\tm aʊ\n", encoding="utf-8")
    assert MistralTTSEngine(api_key=KEY, phoneme_hints=str(ok)).phoneme_hints == {"Mao": ["m", "aʊ"]}


# ── models, voices, availability ───────────────────────────────────────────


def test_deprecated_models_refused():
    with pytest.raises(EngineError):
        MistralTTSEngine(model="voxtral-mini-tts-2603")
    with pytest.raises(EngineError):
        MistralTTSEngine(model="voxtral-mini-tts-latest")
    assert MistralTTSEngine().model == M.DEFAULT_MODEL


@pytest.mark.asyncio
async def test_unknown_voice_refused_and_raw_ids_passed():
    engine, client, _ = _engine([_ok(), _ok()])
    with pytest.raises(EngineError, match="howard"):
        await engine.synthesize("Hello.", "Rami")
    assert client.requests == []
    await engine.synthesize("Hello.", "voice_9999")
    await engine.synthesize("Hello.", "gb_jane_neutral")
    assert [r["json"]["voice_id"] for r in client.requests] == ["voice_9999", "gb_jane_neutral"]
    assert M.resolve_voice("HOWARD") == "voice_3147" and M.resolve_voice("jane") == "gb_jane_neutral"


@pytest.mark.asyncio
async def test_list_voices_and_availability(monkeypatch):
    engine = MistralTTSEngine()
    voices = await engine.list_voices()
    assert len(voices) == len(M.VOICES)
    howard = next(v for v in voices if v["name"] == "howard")
    assert howard == {"name": "howard", "display_name": "Howard", "gender": "Male", "locale": "en-GB"}
    us = await engine.list_voices("en-US")
    assert {v["name"] for v in us} == {"sheila", "margaret", "rob", "james", "paul"}
    assert await engine.list_voices("it") == []
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    assert not engine.is_available()
    monkeypatch.setenv("MISTRAL_API_KEY", KEY)
    assert engine.is_available()
    assert engine.name == "mistral" and engine.display_name == "Mistral Voxtral TTS"


def test_factory_registers_mistral():
    assert isinstance(factory.get_engine("mistral"), MistralTTSEngine)
    assert factory._FALLBACK_ORDER == ["gemini", "edge"]
