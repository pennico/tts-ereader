"""book_readalong: the reading path, the cache, the guardrail memory,
the import of a Mao-style reading and a whole night, all on synthetic text and audio.

No network: Mistral and the fallback voice are fakes (or the real engines
with a client that fails every call); the preparation LLM is a fake client.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import struct
import sys
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))

from app.engines.base import ContentBlocked, EngineQuotaError, SynthesisResult  # noqa: E402
from app.engines.mistral import MistralTTSEngine  # noqa: E402

import book_readalong as BR  # noqa: E402
from shared import book_text as BT  # noqa: E402
from shared.segment_cache import segment_key  # noqa: E402

MODEL = "voxtral-mini-tts-3-1"
RATE = 24000


def tone_wav(seconds=1.0, gaps=(), rate=RATE):
    """A WAV of a tone (speech stand-in); gaps: (start, end) seconds of silence."""
    n = int(seconds * rate)
    frames = bytearray()
    for i in range(n):
        t = i / rate
        quiet = t < 0.1 or t > seconds - 0.1 or any(a <= t < b for a, b in gaps)
        v = 0 if quiet else int(6000 * math.sin(2 * math.pi * 220 * t))
        frames += struct.pack("<h", v)
    out = io.BytesIO()
    with wave.open(out, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return out.getvalue()


def result(seconds=1.0):
    wav = tone_wav(seconds)
    return SynthesisResult(audio=wav, sample_rate=RATE, duration_ms=seconds * 1000,
                           usage={"billed_chars": 10, "takes": 1, "flag": ""})


class FakeMistral:
    """Blocks every text that contains one of `blocked`; records calls."""

    def __init__(self, blocked=(), model=MODEL):
        self.model = model
        self.blocked = tuple(blocked)
        self.calls = []

    async def synthesize(self, text, voice, rate=1.0, pitch=0.0):
        self.calls.append(text)
        if any(b in text for b in self.blocked):
            raise ContentBlocked("Request blocked by guardrail policy", text=text,
                                 body='{"type":"guardrail_violation"}')
        return result(0.3 + len(text) / 40)


class FakeGemini:
    model = "gemini-3.8-flash-tts"

    def __init__(self):
        self.calls = []
        self.request_count = 0
        self.token_count = 0

    async def synthesize(self, text, voice, rate=1.0, pitch=0.0):
        self.calls.append((voice, text))
        self.request_count += 1
        return result(0.3 + len(text) / 40)


PARA = "The first sentence is fine. The SECOND one is blocked. The third is fine too."


def seg(text=PARA, sid="ch01-001-0", n=1, kind="para"):
    return {"id": sid, "ch": "ch01", "n": n, "seg": 0, "kind": kind, "text": text, "plain": text}


def reader(tmp_path, eng=None, fb=None, fallback=True, cache_only=False):
    return BR.Reader(tmp_path, MODEL, "howard", "gemini-3.8-flash-tts" if fallback else None,
                     "Rami" if fallback else None, eng=eng, fallback_eng=fb, cache_only=cache_only,
                     fallback_retries=1, log=lambda *_a: None)


def test_cache_names_are_the_mao_reading_key16(tmp_path):
    r = reader(tmp_path)
    text = "Introduction. Myths and Realities."
    key = hashlib.sha1(f"{MODEL}|howard|{text}".encode()).hexdigest()[:16]
    assert r.main_path(text).name == f"howard-{key}.wav"
    assert r.main_path(text).parent == tmp_path / "cache" / "voxtral-mini-tts-3-1"
    fkey = hashlib.sha1(f"gemini-3.8-flash-tts|Rami|{text}".encode()).hexdigest()[:16]
    assert r.fb_path(text).name == f"Rami-{fkey}.wav"
    assert r.fb_path(text).parent == tmp_path / "cache" / "gemini-3_8-flash-tts"


def test_guardrail_block_reads_sentences_and_fills_with_fallback(tmp_path):
    eng, fb = FakeMistral(blocked=("SECOND",)), FakeGemini()
    r = reader(tmp_path, eng, fb)
    paths = asyncio.run(r.read(seg()))
    s0, s1, s2 = BR.guardrail_pieces(PARA)
    assert paths == [r.main_path(s0), r.fb_path(s1), r.main_path(s2)]
    assert all(p.is_file() for p in paths)
    # the paragraph once, then each sentence; the blocked sentence once
    assert eng.calls == [PARA, s0, s1, s2]
    assert fb.calls == [("Rami", s1)]
    blocked = [json.loads(x)["sha256"] for x in (tmp_path / "guardrail.jsonl").read_text().splitlines()]
    assert blocked == [BR.sha256(PARA), BR.sha256(s1)]
    # a later run decides from the cache and the guardrail memory alone
    again = reader(tmp_path, cache_only=True)
    assert again.resolve(seg()) == paths
    eng2 = FakeMistral()
    assert asyncio.run(reader(tmp_path, eng2, FakeGemini()).read(seg())) == paths
    assert eng2.calls == []


def test_single_sentence_block_goes_to_fallback(tmp_path):
    text = "A single SECOND sentence."
    eng, fb = FakeMistral(blocked=("SECOND",)), FakeGemini()
    r = reader(tmp_path, eng, fb)
    assert asyncio.run(r.read(seg(text))) == [r.fb_path(text)]
    assert eng.calls == [text] and fb.calls == [("Rami", text)]


def test_no_fallback_leaves_the_sentence_out(tmp_path):
    eng = FakeMistral(blocked=("SECOND",))
    r = reader(tmp_path, eng, fallback=False)
    paths = asyncio.run(r.read(seg()))
    assert paths[1] is None and paths[0].is_file() and paths[2].is_file()
    left = json.loads((tmp_path / "left-out.jsonl").read_text())
    assert left["id"] == "ch01-001-0" and left["sha256"] == BR.sha256(BR.guardrail_pieces(PARA)[1])
    assert reader(tmp_path, fallback=False, cache_only=True).resolve(seg()) == paths


def test_fallback_content_filter_leaves_out(tmp_path):
    class Refusing(FakeGemini):
        async def synthesize(self, text, voice, rate=1.0, pitch=0.0):
            from app.engines.base import EngineError
            raise EngineError('Gemini recitation block (finishReason OTHER, no content): '
                              '{"finish_reasons": ["OTHER"]}')
    r = reader(tmp_path, FakeMistral(blocked=("SECOND",)), Refusing())
    paths = asyncio.run(r.read(seg()))
    assert paths[1] is None
    assert (tmp_path / "left-out.jsonl").is_file()


def test_cache_only_never_buys(tmp_path):
    r = reader(tmp_path, FakeMistral(), cache_only=True)
    assert r.resolve(seg()) is BR.Reader.MISSING
    with pytest.raises(BR.NotCached):
        asyncio.run(r.read(seg()))


def test_reads_log_one_line_per_take(tmp_path):
    asyncio.run(reader(tmp_path, FakeMistral(), FakeGemini()).read(seg("Just one take here.")))
    rec = json.loads((tmp_path / "reads.jsonl").read_text())
    assert rec["engine"] == "mistral" and rec["voice"] == "howard"
    assert rec["key16"] == segment_key(MODEL, "howard", "Just one take here.")


class _Resp:
    def __init__(self, status, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text or json.dumps(payload or {})

    def json(self):
        return self._payload


class _Client:
    def __init__(self):
        self.bodies = []

    async def post(self, url, json=None, headers=None, **_kw):
        import base64
        self.bodies.append(json)
        return _Resp(200, {"audio_data": base64.b64encode(tone_wav(1.5)).decode()},
                     {"x-ratelimit-input-characters-query-cost": str(len(json["input"]))})


def test_character_cap_stops_resumably(tmp_path):
    client = _Client()
    eng = MistralTTSEngine(api_key="k", client=client, char_budget=60, short_check=False)
    r = reader(tmp_path, eng, FakeGemini())
    segs = [seg("A" * 40 + ".", "ch01-001-0"), seg("B" * 40 + ".", "ch01-002-0", n=2)]

    async def run():
        for s in segs:
            await r.read(s)
    with pytest.raises(EngineQuotaError):
        asyncio.run(run())
    assert len(client.bodies) == 1 and eng.billed_chars == 41
    code, msg = BR._exit_for(EngineQuotaError("character budget reached"))
    assert code == 75 and "resumable" in msg


# ── import + offline proof ──────────────────────────────────────────────────

PARAS = [
    ("head", "Chapter One. A Made-Up Story."),
    ("para", "This paragraph was read whole. It has two sentences."),
    ("para", "Fine first part. Blocked middle part. Fine last part."),
    ("para", "Short."),
]


def make_reading(tmp_path):
    """A small Mao-style reading data dir: text, segments, ledger, raw WAVs."""
    data = tmp_path / "reading"
    (data / "text" / "plain").mkdir(parents=True)
    (data / "text" / "prepared").mkdir(parents=True)
    plain = [{"ch": "ch01", "n": n, "kind": k, "text": t} for n, (k, t) in enumerate(PARAS)]
    BT.write_jsonl(data / "text" / "plain" / "ch01.jsonl", plain)
    prepared = [dict(p, plain=p["text"]) for p in plain]
    BT.write_jsonl(data / "text" / "prepared" / "ch01.jsonl", prepared)
    segs = BT.chapter_segments(prepared)
    BT.write_jsonl(data / "text" / "segments.jsonl", segs)
    rows = []

    def row(sid, text, part="", total=0, **kw):
        r = {"id": sid, "ch": "ch01", "n": int(sid.split("-")[1][:3]), "seg": 0, "part": part, "parts_total": total,
             "kind": "para", "sha256": BR.sha256(text), "key16": segment_key(MODEL, "howard", text),
             "chars": len(text), "billed": len(text), "audio_s": 1.0, "voice": "howard", "voice_id": "voice_3147",
             "model": MODEL, "flag": "", "blocked": False}
        r.update(kw)
        if r.get("file"):
            f = data / r["file"]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(tone_wav(1.0))
        rows.append(r)
    s = {x["n"]: x for x in segs}
    row("ch01-000-0", s[0]["text"], file="wav/howard/ch01/000-0.wav")
    row("ch01-001-0", s[1]["text"], file="wav/howard/ch01/001-0.wav")
    p0, p1, p2 = BR.guardrail_pieces(s[2]["text"])
    row("ch01-002-0/s00", p0, "s00", 3, file="wav/howard/ch01/002-0-s00.wav")
    row("ch01-002-0/s01", p1, "s01", 3, file="", blocked=True, flag="blocked", body="guardrail")
    row("ch01-002-0/s02", p2, "s02", 3, file="wav/howard/ch01/002-0-s02.wav")
    row("ch01-003-0", s[3]["text"], file="wav/howard/ch01/003-0.wav")
    # the fill replaces the blocked row; the retake replaces the first take of the short one
    fill = dict(rows[3], blocked=False, flag="gemini-fill", file="wav/howard/ch01/002-0-s01.rami.wav",
                fill_engine="gemini-3.8-flash-tts", fill_voice="Rami",
                key16=segment_key("gemini-3.8-flash-tts", "Rami", p1))
    (data / fill["file"]).write_bytes(tone_wav(1.0))
    rows.append(fill)
    retake = dict(rows[5], flag="retake", file="wav/howard/ch01/003-0-r.wav", retake_of=rows[5]["file"])
    (data / retake["file"]).write_bytes(tone_wav(0.8))
    rows.append(retake)
    (data / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return data, segs


def _args(work, **kw):
    a = dict(work=str(work), model=MODEL, voice="howard", engine="mistral", fallback="gemini",
             fallback_model="gemini-3.8-flash-tts", fallback_voice="Rami", phoneme_hints=None,
             quota_ledger=str(work / "ledger.json"), prep_llm="claude-sonnet-5-5", bitrate="48k",
             chapter=None, max_billed_chars=0, cache_only=False, offline=False, monthly_chars=0)
    a.update(kw)
    return SimpleNamespace(**a)


def test_import_then_offline_read_makes_no_request(tmp_path, capsys):
    data, segs = make_reading(tmp_path)
    work = tmp_path / "work"
    assert BR.cmd_import_reading(SimpleNamespace(data=str(data), work=str(work), epub=None)) == 0
    out = capsys.readouterr().out
    stats = json.loads(out.split("import: ", 1)[1])
    assert stats["takes"] == 6 and stats["copied"] == 6   # 5 Mistral takes (the retake wins) + 1 fill
    assert stats["blocked_texts"] == 2                    # the paragraph and its middle sentence
    # every segment resolves from the cache
    r = BR.make_reader(_args(work), cache_only=True)
    got = [r.resolve(s) for s in segs]
    assert all(g is not BR.Reader.MISSING for g in got)
    assert got[2][1].parent.name == "gemini-3_8-flash-tts"
    # the real reading path with clients that fail every call: zero requests
    assert BR.cmd_read(_args(work, offline=True)) == 0
    out = capsys.readouterr().out
    assert "0 network requests attempted" in out
    assert BR.cmd_read(_args(work, cache_only=True)) == 0
    assert "4 of 4 segments cached, 0 missing" in capsys.readouterr().out
    # a second import changes nothing
    BR.cmd_import_reading(SimpleNamespace(data=str(data), work=str(work), epub=None))
    assert json.loads(capsys.readouterr().out.split("import: ", 1)[1])["copied"] == 0


def test_offline_read_reports_a_missing_take(tmp_path, capsys):
    data, segs = make_reading(tmp_path)
    work = tmp_path / "work"
    BR.cmd_import_reading(SimpleNamespace(data=str(data), work=str(work), epub=None))
    capsys.readouterr()
    victim = next((work / "cache" / "voxtral-mini-tts-3-1").glob("howard-*.wav"))
    victim.unlink()
    assert BR.cmd_read(_args(work, offline=True)) == 75
    assert "1 network requests attempted" in capsys.readouterr().out


def test_import_refuses_a_changed_text(tmp_path):
    data, _segs = make_reading(tmp_path)
    led = (data / "ledger.jsonl").read_text().replace('"sha256": "', '"sha256": "0', 1)
    (data / "ledger.jsonl").write_text(led)
    with pytest.raises(SystemExit, match="sha256"):
        BR.cmd_import_reading(SimpleNamespace(data=str(data), work=str(tmp_path / "w"), epub=None))


# ── a whole night on a synthetic EPUB ───────────────────────────────────────

def make_epub(path, chapters):
    """A tiny EPUB 3: chapters = [(file stem, heading, [paragraphs])]."""
    items = "".join(f'<item id="{s}" href="{s}.xhtml" media-type="application/xhtml+xml"/>' for s, _h, _p in chapters)
    spine = "".join(f'<itemref idref="{s}"/>' for s, _h, _p in chapters)
    opf = ('<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
           'unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
           '<dc:identifier id="id">x</dc:identifier><dc:title>Made Up</dc:title><dc:creator>Nobody</dc:creator>'
           '<dc:language>en</dc:language><meta property="dcterms:modified">2026-01-01T00:00:00Z</meta></metadata>'
           f'<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>{items}'
           f'</manifest><spine>{spine}</spine></package>')
    nav = ('<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml" '
           'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>t</title></head><body>'
           '<nav epub:type="toc"><ol><li><a href="c1.xhtml">1</a></li></ol></nav></body></html>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                   'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
                   'full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        for stem, head, paras in chapters:
            body = f"<h1>{head}</h1>" + "".join(f"<p>{p}</p>" for p in paras)
            z.writestr(f"OEBPS/{stem}.xhtml", '<?xml version="1.0" encoding="utf-8"?><html '
                       f'xmlns="http://www.w3.org/1999/xhtml"><head><title>{head}</title></head><body>{body}'
                       '</body></html>')


class NoEdits:
    """A preparation LLM that finds nothing to write out."""

    def __init__(self):
        self.calls = 0
        self.chat = self

    def complete(self, model, messages):
        self.calls += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"edits": []}'))])


def _night_args(tmp_path, cap):
    epub = tmp_path / "book.epub"
    make_epub(epub, [
        ("c1", "ONE", ["The rain fell on the town all night long.", "Nobody went out. The dogs slept."]),
        ("c2", "TWO", ["Morning came at last over the hills.", "The SECOND voice reads this one. Then it ends."]),
    ])
    return _args(tmp_path / "work", epub=str(epub), first_ch=0, last_ch=1, max_billed_chars=cap,
                 output=str(tmp_path / "out" / "book-readalong.epub"))


def _fake_engines(monkeypatch, client):
    def make(args, offline=False):
        eng = MistralTTSEngine(api_key="k", client=client, char_budget=args.max_billed_chars or None,
                               short_check=False, model=args.model)
        return eng, FakeGemini(), None
    monkeypatch.setattr(BR, "make_engines", make)
    monkeypatch.setattr(BR, "prep_client", lambda _m: NoEdits())


def _copy_encoder(monkeypatch):
    import shared.readalong_build as RB

    def fake_mp3(wav, mp3, bitrate="48k"):
        Path(mp3).write_bytes(Path(wav).read_bytes())
    monkeypatch.setattr(RB, "ffmpeg_mp3", fake_mp3)


def test_night_reads_all_then_status_says_complete(tmp_path, monkeypatch, capsys):
    client = _Client()
    _fake_engines(monkeypatch, client)
    _copy_encoder(monkeypatch)
    args = _night_args(tmp_path, cap=100000)
    assert BR.cmd_night(args) == 0
    out = capsys.readouterr().out
    assert "chapters complete: 2 of 2" in out
    assert Path(args.output).is_file()
    with zipfile.ZipFile(args.output) as z:
        names = z.namelist()
        assert any(n.endswith(".smil") for n in names) and any(n.endswith(".mp3") for n in names)
    ledger = json.loads(Path(args.quota_ledger).read_text())["runs"]
    assert ledger[-1]["model"] == MODEL and ledger[-1]["chars"] == sum(len(b["input"]) for b in client.bodies)
    BR.cmd_status(args)
    assert "BOOK COMPLETE" in capsys.readouterr().out
    # a second night buys nothing and keeps the build
    n = len(client.bodies)
    assert BR.cmd_night(args) == 0
    assert len(client.bodies) == n


def test_night_cap_stops_and_builds_the_complete_chapters(tmp_path, monkeypatch, capsys):
    client = _Client()
    _fake_engines(monkeypatch, client)
    _copy_encoder(monkeypatch)
    args = _night_args(tmp_path, cap=120)   # chapter one (about 100 characters) and no more
    assert BR.cmd_night(args) == 75
    out = capsys.readouterr().out
    assert "STOPPED (resumable, exit 75)" in out
    assert "chapters complete: 1 of 2" in out
    with zipfile.ZipFile(args.output) as z:
        smils = [n for n in z.namelist() if n.endswith(".smil")]
    assert len(smils) == 1
    # the next night goes on where it stopped, without buying chapter one again
    first = {b["input"] for b in client.bodies}
    args.max_billed_chars = 100000
    assert BR.cmd_night(args) == 0
    assert not first & {b["input"] for b in client.bodies[len(first):]}


def test_night_month_cap_from_the_ledger(tmp_path, monkeypatch, capsys):
    """The month's cap holds even when the night's cap is
    larger: the night gets what is left of the month, and the engine stops
    before a request would cross it."""
    import time as _t

    from shared.quota_ledger import add_entry
    client = _Client()
    _fake_engines(monkeypatch, client)
    _copy_encoder(monkeypatch)
    args = _night_args(tmp_path, cap=100000)
    args.monthly_chars = 2058000
    Path(args.quota_ledger).parent.mkdir(parents=True, exist_ok=True)
    add_entry(args.quota_ledger, model=MODEL, run_id="earlier", requests=900, tokens=0,
              chars=2058000 - 120, date=_t.strftime("%Y-%m-01"))
    assert BR.cmd_night(args) == 75
    out = capsys.readouterr().out
    assert "month cap: 120 characters left of 2058000" in out
    billed = sum(len(b["input"]) for b in client.bodies)
    assert 0 < billed <= 120
    # what is left is smaller than any request: the next night sends none
    n = len(client.bodies)
    args.max_billed_chars = 100000
    assert BR.cmd_night(args) == 75
    assert len(client.bodies) == n
    assert "STOPPED (resumable, exit 75)" in capsys.readouterr().out
    # the month is spent to the last character: stopped before an engine is made
    left = 2058000 - BR.char_totals(args.quota_ledger, model=MODEL, month=_t.strftime("%Y-%m"))["chars"]
    add_entry(args.quota_ledger, model=MODEL, run_id="rest", requests=1, tokens=0, chars=left,
              date=_t.strftime("%Y-%m-%d"))
    monkeypatch.setattr(BR, "make_engines", lambda *_a, **_k: pytest.fail("no engine when the month is spent"))
    assert BR.cmd_night(args) == 75
    assert "month's character cap is spent" in capsys.readouterr().out
    assert len(client.bodies) == n


# ── review fixes ────────────────────────────────────────────────────────────

class _LedgerWatch(_Client):
    """Records, before each request, what the ledger already holds."""

    def __init__(self, ledger):
        super().__init__()
        self.ledger = Path(ledger)
        self.seen = []

    async def post(self, url, json=None, headers=None, **kw):
        from shared.quota_ledger import char_totals
        self.seen.append(char_totals(self.ledger, model_prefix="voxtral", month=__import__("time").strftime("%Y-%m"))
                         ["chars"] if self.ledger.exists() else 0)
        return await super().post(url, json=json, headers=headers, **kw)


def test_ledger_holds_every_bought_take_before_the_next_request(tmp_path, monkeypatch, capsys):
    """A run that is killed still has what it bought in the ledger."""
    args = _night_args(tmp_path, cap=100000)
    client = _LedgerWatch(args.quota_ledger)
    _fake_engines(monkeypatch, client)
    _copy_encoder(monkeypatch)
    assert BR.cmd_night(args) == 0
    billed = [len(b["input"]) for b in client.bodies]
    assert client.seen == [sum(billed[:i]) for i in range(len(billed))]
    runs = json.loads(Path(args.quota_ledger).read_text())["runs"]
    assert len(runs) == 1 and runs[0]["chars"] == sum(billed)


def test_read_keeps_the_month_cap(tmp_path, monkeypatch, capsys):
    import time as _t

    from shared.quota_ledger import add_entry
    data, segs = make_reading(tmp_path)
    work = tmp_path / "work"
    BR.cmd_import_reading(SimpleNamespace(data=str(data), work=str(work), epub=None))
    for f in (work / "cache").rglob("*.wav"):
        f.unlink()
    ledger = work / "ledger.json"
    add_entry(ledger, model="voxtral-mini-tts-4", run_id="other model, same account", requests=1, tokens=0,
              chars=2058000 - 30, date=_t.strftime("%Y-%m-01"))
    client = _Client()
    _fake_engines(monkeypatch, client)
    capsys.readouterr()
    args = _args(work, monthly_chars=2058000)
    assert BR.cmd_read(args) == 75
    out = capsys.readouterr().out
    assert "month cap: 30 characters left" in out
    assert sum(len(b["input"]) for b in client.bodies) <= 30
    # spent to the last character: nothing is sent at all
    add_entry(ledger, model=MODEL, run_id="rest", requests=1, tokens=0,
              chars=30 - sum(len(b["input"]) for b in client.bodies))
    n = len(client.bodies)
    assert BR.cmd_read(_args(work, monthly_chars=2058000)) == 75
    assert len(client.bodies) == n and "month's character cap is spent" in capsys.readouterr().out


def test_left_out_single_sentence_does_not_stop_the_build(tmp_path, monkeypatch, capsys):
    epub = tmp_path / "book.epub"
    make_epub(epub, [("c1", "ONE", ["The rain fell on the town all night long.", "A SECOND single sentence."])])
    args = _args(tmp_path / "work", epub=str(epub), first_ch=0, last_ch=0, max_billed_chars=100000,
                 fallback="none", output=str(tmp_path / "out" / "b.epub"))

    def make(a, offline=False):
        return FakeMistral(blocked=("SECOND",)), None, None
    monkeypatch.setattr(BR, "make_engines", make)
    monkeypatch.setattr(BR, "prep_client", lambda _m: NoEdits())
    monkeypatch.setattr(BR, "record_usage", lambda *a, **k: None)
    _copy_encoder(monkeypatch)
    assert BR.cmd_night(args) == 0
    out = capsys.readouterr().out
    assert "chapters complete: 1 of 1" in out and Path(args.output).is_file()
    assert json.loads((tmp_path / "work" / "left-out.jsonl").read_text())["why"] == "blocked, no fallback voice"


def test_plain_parts_follow_the_prepared_pieces():
    plain = "It cost 5 dollars. Then 12 more. And it ended."
    pieces = ["It cost five dollars. Then twelve more.", "And it ended."]
    assert BR.plain_parts(plain, pieces) == ["It cost 5 dollars. Then 12 more.", "And it ended."]
    assert BR.plain_parts(plain, [plain]) == [plain]
    # counts that do not match fall back to lengths, every part gets at least one sentence
    odd = BR.plain_parts("A one. B two. C three. D four.", ["A one B two C three", "D four."])
    assert len(odd) == 2 and all(odd) and " ".join(odd) == "A one. B two. C three. D four."


def test_long_paragraph_segments_get_their_own_plain_text(tmp_path):
    sents = [f"Sentence number {i} says something long enough to count here." for i in range(80)]
    para = " ".join(sents)
    assert len(para) > 3000
    tdir = tmp_path / "text" / "prepared"
    tdir.mkdir(parents=True)
    BT.write_jsonl(tdir / "c1.jsonl", [{"ch": "c1", "n": 1, "kind": "para", "text": para, "plain": para}])
    segs = BR.chapter_segments(tmp_path, {"id": "c1"})
    assert len(segs) == 2
    assert [s["plain"] for s in segs] == [s["text"] for s in segs]


def test_gemini_safety_refusal_counts_as_a_block():
    from app.engines.base import EngineError
    safety = EngineError('unexpected Gemini response shape after 3 attempts: \'content\' [response: '
                         '{"keys": ["candidates"], "candidate_count": 1, "finish_reasons": ["SAFETY"]}]')
    prompt = EngineError('unexpected Gemini response shape after 3 attempts: [response: {"keys": '
                         '["promptFeedback"], "finish_reasons": [], "prompt_feedback": {"blockReason": "OTHER"}}]')
    outage = EngineError('unexpected Gemini response shape after 3 attempts: [response: {"finish_reasons": [null]}]')
    assert BR.gemini_refused(safety) and BR.gemini_refused(prompt)
    assert not BR.gemini_refused(outage)


def test_exit_messages_name_the_provider():
    from app.engines.base import EngineCreditsError

    import gemini_readaloud as GR
    assert BR._exit_for(EngineCreditsError("402"))[1].startswith("CREDITS DEPLETED: Mistral")
    assert BR._exit_for(GR.CreditsDepleted("402"))[1].startswith("CREDITS DEPLETED: Gemini")
    code, msg = BR._exit_for(GR.QuotaExhausted("daily"))
    assert code == 75 and "Gemini quota of the fallback voice" in msg
