"""shared.readalong_build: Media Overlays inside the book's own EPUB.

Everything is synthetic and made at test time: a small EPUB 2 (and an EPUB 3) book, and 24 kHz takes where each
sentence is a tone burst of known length, so the true sentence starts in the stitched chapter are known exactly.
The MP3 encoder is a fake that copies the WAV bytes (one test runs the real ffmpeg when it is installed).
"""
from __future__ import annotations

import array
import math
import os
import posixpath
import re
import shutil
import sys
import wave
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from shared import readalong_build as RB  # noqa: E402

RATE = RB.RATE
OPF_NS = "{http://www.idpf.org/2007/opf}"
SMIL_NS = "{http://www.w3.org/ns/SMIL}"
LEAD, TAIL, PAD = 0.2, 0.3, 0.05      # silence around each take; load_pcm keeps 50 ms of it


# ------------------------------------------------------------------ synthetic audio


def tone(seconds, amp=8000, freq=220.0):
    n = int(round(seconds * RATE))
    return array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(n)))


def silence(seconds):
    return array.array("h", bytes(2 * int(round(seconds * RATE))))


def take(pieces):
    """pieces: ("t", s) tone / ("p", s) pause, wrapped in LEAD and TAIL silence."""
    a = silence(LEAD)
    for kind, sec in pieces:
        a.extend(tone(sec) if kind == "t" else silence(sec))
    a.extend(silence(TAIL))
    return a


def write_wav(path, samples, rate=RATE, channels=1):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return path


# ------------------------------------------------------------------ synthetic book

CHAPTER = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml">
<head><meta charset="utf-8"><title>One</title><link href="../Styles/book.css" rel="stylesheet" type="text/css"/></head>
<body>
<h1>Chapter One</h1>
<p>Alpha bravo charlie delta echo, foxtrot golf hotel. India juliet kilo lima.<sup>1</sup> Mike november oscar papa.</p>
<p>Quebec romeo sierra tango. Uniform victor whiskey xray yankee.</p>
<p class="break">* * *</p>
<p>Zulu&nbsp;alpha bravo in 1921 charlie. Delta echo foxtrot golf hotel india.</p>
</body>
</html>
"""

NOTES = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<head><meta charset="utf-8"><title>Notes</title></head>
<body><p>1. A note&mdash;with a break<br>here.</p></body>
</html>
"""

NCX = """<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head/><docTitle><text>Test Book</text></docTitle>
<navMap>
<navPoint id="np1" playOrder="1"><navLabel><text>Chapter One</text></navLabel><content src="Text/ch1.xhtml"/></navPoint>
<navPoint id="np2" playOrder="2"><content src="Text/notes.xhtml#n1"/></navPoint>
</navMap>
</ncx>
"""

OPF2 = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid" version="2.0">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
<dc:title>Test Book</dc:title><dc:language>en</dc:language><dc:identifier id="uid">urn:uuid:test-book</dc:identifier>
<dc:creator opf:role="aut" opf:file-as="Writer, Some">Some Writer</dc:creator>
<dc:date opf:event="publication">2001</dc:date><dc:identifier opf:scheme="ISBN">9780000000000</dc:identifier>
<meta content="cover-img" name="cover"/>
</metadata>
<manifest>
<item media-type="application/x-dtbncx+xml" href="toc.ncx" id="ncx"/>
<item media-type="application/xhtml+xml" href="Text/ch1.xhtml" id="c1"/>
<item id="notes" media-type="application/xhtml+xml" href="Text/notes.xhtml"/>
<item href="Styles/book.css" media-type="text/css" id="css"/>
<item media-type="image/jpeg" id="cover-img" href="Images/cover.jpg"/>
</manifest>
<spine toc="ncx"><itemref idref="c1"/><itemref idref="notes"/></spine>
</package>
"""

OPF3 = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid" version="3.0">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Test Book</dc:title><dc:language>en</dc:language><dc:identifier id="uid">urn:uuid:test-book</dc:identifier>
<meta property="dcterms:modified">2020-01-01T00:00:00Z</meta>
</metadata>
<manifest>
<item id="toc" href="Text/toc.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item media-type="application/xhtml+xml" href="Text/ch1.xhtml" id="c1"/>
<item id="notes" media-type="application/xhtml+xml" href="Text/notes.xhtml"/>
<item href="Styles/book.css" media-type="text/css" id="css"/>
</manifest>
<spine><itemref idref="c1"/><itemref idref="notes"/></spine>
</package>
"""

NAV3 = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Toc</title></head>
<body><nav epub:type="toc"><ol><li><a href="ch1.xhtml">Chapter One</a></li></ol></nav></body></html>
"""

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""


def make_epub(path, version=2, chapter=CHAPTER):
    files = {"META-INF/container.xml": CONTAINER, "OEBPS/Text/ch1.xhtml": chapter, "OEBPS/Text/notes.xhtml": NOTES,
             "OEBPS/Styles/book.css": "p { margin: 0; }\n"}
    if version == 2:
        files.update({"OEBPS/content.opf": OPF2, "OEBPS/toc.ncx": NCX})
    else:
        files.update({"OEBPS/content.opf": OPF3, "OEBPS/Text/toc.xhtml": NAV3})
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        for name, text in files.items():
            z.writestr(name, text, zipfile.ZIP_DEFLATED)
        if version == 2:
            z.writestr("OEBPS/Images/cover.jpg", b"\xff\xd8\xff\xe0not-a-real-jpeg", zipfile.ZIP_DEFLATED)
    return path


# The reading: (segment, takes); a take is a list of pieces. n jumps 2 -> 4 at the section break.
SEGMENTS = [
    ({"id": "c1-000-0", "n": 0, "seg": 0, "kind": "head", "text": "Chapter One.", "plain": "Chapter One"},
     [[("t", 0.8)]]),
    ({"id": "c1-001-0", "n": 1, "seg": 0, "kind": "para",
      "text": "Alpha bravo charlie delta echo, foxtrot golf hotel. India juliet kilo lima. Mike november oscar papa.",
      "plain": "Alpha bravo charlie delta echo, foxtrot golf hotel. India juliet kilo lima. Mike november oscar papa."},
     [[("t", 1.0), ("p", 0.3), ("t", 0.9), ("p", 0.5), ("t", 1.1), ("p", 0.45), ("t", 1.2)]]),
    ({"id": "c1-002-0", "n": 2, "seg": 0, "kind": "para",
      "text": "Quebec romeo sierra tango. Uniform victor whiskey xray yankee.",
      "plain": "Quebec romeo sierra tango. Uniform victor whiskey xray yankee."},
     [[("t", 1.2)], [("t", 1.5)]]),                     # read sentence by sentence (two parts)
    ({"id": "c1-004-0", "n": 4, "seg": 0, "kind": "para",
      "text": "Zulu alpha bravo in nineteen twenty-one charlie. Delta echo foxtrot golf hotel india.",
      "plain": "Zulu alpha bravo in 1921 charlie. Delta echo foxtrot golf hotel india."},
     [[("t", 2.0), ("p", 0.6), ("t", 1.8)]]),
]


def expected_starts():
    """True sentence starts in the stitched chapter: a part's start, or the middle of the pause before a sentence
    inside a take (where the boundary belongs), plus the total duration."""
    t, prev, starts = 0.0, None, []
    for seg, takes in SEGMENTS:
        if prev is not None:
            t += 1.0 if prev["kind"] == "head" else 1.6 if seg["n"] - prev["n"] > 1 else 0.7
        for k, pieces in enumerate(takes):
            if k:
                t += 0.25
            starts.append(t)
            x = t + PAD
            tones = [i for i, p in enumerate(pieces) if p[0] == "t"]
            for i, (kind, sec) in enumerate(pieces):
                is_sentence_pause = kind == "p" and sec >= 0.4
                if is_sentence_pause:
                    starts.append(x + sec / 2)
                x += sec
            assert tones
            t = x + PAD
        prev = seg
    return starts, t


@pytest.fixture
def book(tmp_path):
    epub = make_epub(tmp_path / "book.epub")
    paths = {}
    for seg, takes in SEGMENTS:
        if len(takes) == 1:
            paths[seg["id"]] = [write_wav(tmp_path / "wav" / f"{seg['id']}.wav", take(takes[0]))]
        else:
            paths[seg["id"]] = [write_wav(tmp_path / "wav" / f"{seg['id']}-s{k:02d}.wav", take(p))
                                for k, p in enumerate(takes)]
    return {"epub": epub, "paths": paths, "segments": [s for s, _ in SEGMENTS], "tmp": tmp_path}


class FakeEncoder:
    def __init__(self):
        self.calls = 0

    def __call__(self, wav_path, mp3_path, bitrate="48k"):
        self.calls += 1
        shutil.copyfile(wav_path, mp3_path)


def build(book, encoder, href="OEBPS/Text/ch1.xhtml", epub=None, ch_id="ch1"):
    return RB.build_chapter(epub or book["epub"], ch_id, href, book["segments"],
                            lambda s: book["paths"][s["id"]], book["tmp"] / "work", encode=encoder)


def smil_pars(smil_text):
    root = ET.fromstring(smil_text.encode("utf-8"))
    out = []
    for par in root.iter(f"{SMIL_NS}par"):
        a = par.find(f"{SMIL_NS}audio")
        out.append((par.find(f"{SMIL_NS}text").get("src"), a.get("src"),
                    float(a.get("clipBegin")[:-1]), float(a.get("clipEnd")[:-1])))
    return out


def opf_items(z):
    root = ET.fromstring(z.read("OEBPS/content.opf"))
    return root, {i.get("id"): i for i in root.find(f"{OPF_NS}manifest").findall(f"{OPF_NS}item")}


# ------------------------------------------------------------------ the whole build


def test_build_and_package_epub2(book):
    enc = FakeEncoder()
    b = build(book, enc)
    assert enc.calls == 1 and b.mp3.is_file()
    starts, total = expected_starts()
    assert b.duration == pytest.approx(total, abs=0.02)

    pars = smil_pars(b.smil)
    assert pars[0][2] == 0.0                                       # the spoken heading is covered from 0
    assert pars[0][0].startswith("../Text/ch1.xhtml#mo-")          # relative to OEBPS/smil/
    assert all(p[1] == "../audio/ch1.mp3" for p in pars)
    begins = [p[2] for p in pars]
    assert begins == sorted(begins) and all(e > s for _, _, s, e in pars) and pars[-1][3] <= b.duration + 0.01
    # one clip per sentence, each within 0.1 s of where that sentence starts in the stitched audio
    assert len(pars) == len(starts)
    for got, want in zip(begins[1:], starts[1:]):
        assert got == pytest.approx(want, abs=0.1)
    assert b.report["paragraphs_split_by_pauses"] == 2 and b.report["paragraphs_in_parts"] == 1

    dst = book["tmp"] / "out" / "book (read-along).epub"
    summary = RB.package(book["epub"], dst, [b], "Test Narrator")
    assert summary["chapters"] == 1 and summary["pars"] == len(pars)
    assert (dst.parent / "book (read-along).report.json").is_file()
    assert not Path(str(dst) + ".tmp").exists()

    with zipfile.ZipFile(dst) as z:
        info = z.infolist()
        assert info[0].filename == "mimetype" and info[0].compress_type == zipfile.ZIP_STORED
        assert z.getinfo("OEBPS/audio/ch1.mp3").compress_type == zipfile.ZIP_STORED
        root, items = opf_items(z)
        assert root.get("version") == "3.0"
        assert items["c1"].get("media-overlay") == "mo-ch1"
        assert items["notes"].get("media-overlay") is None
        assert items["mo-ch1"].get("media-type") == "application/smil+xml"
        assert items["cover-img"].get("properties") == "cover-image"
        navs = [i for i in items.values() if "nav" in (i.get("properties") or "").split()]
        assert len(navs) == 1 and navs[0].get("href") == "nav.xhtml"
        nav = z.read("OEBPS/nav.xhtml").decode("utf-8")
        ET.fromstring(nav.encode("utf-8"))
        assert 'href="Text/ch1.xhtml"' in nav and ">Chapter One<" in nav
        assert 'href="Text/notes.xhtml#n1"' in nav                  # a point without a label keeps its link
        md = root.find(f"{OPF_NS}metadata")
        props = {m.get("property"): m.text for m in md.findall(f"{OPF_NS}meta") if m.get("property")}
        assert props["media:active-class"] == "mo-active" and props["media:narrator"] == "Test Narrator"
        assert "dcterms:modified" in props
        refined = [m for m in md.findall(f"{OPF_NS}meta") if m.get("refines") == "#mo-ch1"]
        assert len(refined) == 1 and refined[0].get("property") == "media:duration"
        # EPUB 2 opf:* attributes on dc:* are gone (epubcheck errors in a 3.0 package); role + file-as refine
        raw = z.read("OEBPS/content.opf").decode("utf-8")
        assert not re.search(r"<dc:[^>]*\bopf:", raw)
        creator = md.find("{http://purl.org/dc/elements/1.1/}creator")
        cid = creator.get("id")
        assert cid and creator.text == "Some Writer"
        about = {(m.get("property"), m.get("scheme")): m.text for m in md.findall(f"{OPF_NS}meta")
                 if m.get("refines") == f"#{cid}"}
        assert about == {("role", "marc:relators"): "aut", ("file-as", None): "Writer, Some"}

        ch = z.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
        ET.fromstring(ch.encode("utf-8"))
        assert 'href="../readalong.css"' in ch
        assert ".mo-active" in z.read("OEBPS/readalong.css").decode("utf-8")
        notes = z.read("OEBPS/Text/notes.xhtml").decode("utf-8")
        ET.fromstring(notes.encode("utf-8"))                       # not narrated, but made well-formed
        assert "readalong.css" not in notes
        assert "<sup>1</sup>" in ch                                 # note markers get no span
        for text_src, _, _, _ in pars:
            assert f'id="{text_src.split("#")[1]}"' in ch


def test_cache_skips_encoding_and_a_changed_take_rebuilds(book):
    enc = FakeEncoder()
    first = build(book, enc)
    again = build(book, enc)
    assert enc.calls == 1
    assert again.smil == first.smil and again.xhtml == first.xhtml and again.duration == first.duration
    seg_id = book["segments"][3]["id"]
    write_wav(book["paths"][seg_id][0], take([("t", 2.2), ("p", 0.6), ("t", 1.8)]))
    third = build(book, enc)
    assert enc.calls == 2 and third.duration > first.duration


def test_page_with_mo_ids_is_refused(book):
    page = CHAPTER.replace("<h1>Chapter One</h1>", '<h1><span id="mo-1">Chapter One</span></h1>')
    epub = make_epub(book["tmp"] / "mo.epub", chapter=page)
    with pytest.raises(RB.BuildError, match="mo- ids"):
        build(book, FakeEncoder(), epub=epub)


def test_missing_audio_is_an_error(book):
    enc = FakeEncoder()
    with pytest.raises(RB.BuildError, match="c1-002-0"):
        RB.build_chapter(book["epub"], "ch1", "OEBPS/Text/ch1.xhtml", book["segments"],
                         lambda s: None if s["id"] == "c1-002-0" else book["paths"][s["id"]],
                         book["tmp"] / "work", encode=enc)
    gone = book["paths"]["c1-004-0"][0]
    gone.unlink()
    with pytest.raises(RB.BuildError, match="missing"):
        build(book, enc)
    assert enc.calls == 0


def test_epub3_source_keeps_its_nav(book):
    epub = make_epub(book["tmp"] / "book3.epub", version=3)
    b = build(book, FakeEncoder(), epub=epub)
    dst = book["tmp"] / "out3.epub"
    RB.package(epub, dst, [b], "N")
    with zipfile.ZipFile(dst) as z:
        assert "OEBPS/nav.xhtml" not in z.namelist()
        root, items = opf_items(z)
        assert root.get("version") == "3.0"
        navs = [i for i in items.values() if "nav" in (i.get("properties") or "").split()]
        assert [n.get("id") for n in navs] == ["toc"]
        mods = [m for m in root.find(f"{OPF_NS}metadata").findall(f"{OPF_NS}meta")
                if m.get("property") == "dcterms:modified"]
        assert len(mods) == 1 and mods[0].text != "2020-01-01T00:00:00Z"   # replaced, not doubled


def test_package_refuses_a_chapter_not_in_the_manifest(book):
    b = build(book, FakeEncoder())
    b.href = "OEBPS/Text/elsewhere.xhtml"
    dst = book["tmp"] / "bad.epub"
    with pytest.raises(RB.BuildError, match="no manifest item"):
        RB.package(book["epub"], dst, [b], "N")
    assert not dst.exists()


# ------------------------------------------------------------------ pieces


def test_split_sentences_prefers_the_longer_pause():
    # sentence 1 = 1.0 s + comma pause 0.3 s + 1.7 s; sentence pause 0.5 s; sentence 2 = 1.0 s. With weights 40:60 the
    # text-proportional boundary (1.8 s) is nearer the comma pause (mid 1.15 s) than the sentence pause (mid 3.25 s).
    a = tone(1.0)
    a.extend(silence(0.3))
    a.extend(tone(1.7))
    a.extend(silence(0.5))
    a.extend(tone(1.0))
    pcm = a.tobytes()
    frames = RB.split_sentences(pcm, [40, 60])
    assert sum(frames) == len(a)
    assert frames[0] / RATE == pytest.approx(3.25, abs=0.02)
    no_beta = RB.split_sentences(pcm, [40, 60], beta=0.0)
    assert no_beta[0] / RATE == pytest.approx(1.15, abs=0.02)
    assert RB.split_sentences(pcm, [10]) == [len(a)]


def test_split_sentences_falls_back_with_too_few_pauses(monkeypatch):
    import gemini_readaloud

    a = tone(1.0)
    a.extend(silence(0.5))
    a.extend(tone(2.0))
    pcm = a.tobytes()
    want = [len(c) // 2 for c in gemini_readaloud.split_batch_best_effort(pcm, 2, RATE, [10, 10, 10])]
    calls = []
    real = gemini_readaloud.split_batch_best_effort

    def spy(*args):
        calls.append(args[3])
        return real(*args)

    monkeypatch.setattr(gemini_readaloud, "split_batch_best_effort", spy)
    got = RB.split_sentences(pcm, [10, 10, 10])
    assert calls == [[10, 10, 10]] and got == want and sum(got) == len(a)


def test_load_pcm_trims_and_checks_the_format(tmp_path):
    p = write_wav(tmp_path / "a.wav", take([("t", 0.5)]))
    a = RB.load_pcm(p)
    assert len(a) == int(round((0.5 + 2 * PAD) * RATE))
    assert len(RB.load_pcm(write_wav(tmp_path / "q.wav", silence(0.4)))) == 0
    with pytest.raises(ValueError, match="b.wav"):
        RB.load_pcm(write_wav(tmp_path / "b.wav", tone(0.2), rate=22050))
    with pytest.raises(ValueError, match="c.wav"):
        RB.load_pcm(write_wav(tmp_path / "c.wav", tone(0.2), channels=2))


def test_timeline_part_without_audio_is_left_out(tmp_path):
    seg = {"id": "x-001-0", "n": 1, "seg": 0, "kind": "para", "text": "One two. Three four.", "plain": "One two. Three four."}
    p = write_wav(tmp_path / "s00.wav", take([("t", 0.6)]))
    joined, timeline, stats = RB.chapter_timeline([seg], lambda s: [p, None])
    assert stats["parts"] == 1
    assert len(timeline[0][3]) == 1                              # one part for two sentences: one span
    assert len(joined) / RATE == pytest.approx(0.7, abs=0.01)
    with pytest.raises(RB.BuildError):
        RB.chapter_timeline([seg], lambda s: [None])


def test_make_xml():
    good = '<html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8"/></head><body/></html>'
    assert RB.make_xml(good) is good
    raw = ('<html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8"><link rel="x" href="a>b.css">'
           '</head><body><p>a&nbsp;b&amp;c&mdash;d<br>e<br/>f<br></br><img src="i.jpg" alt=\'x\'></p></body></html>')
    fixed = RB.make_xml(raw)
    root = ET.fromstring(fixed.encode("utf-8"))
    assert '<meta charset="utf-8"/>' in fixed and '<link rel="x" href="a>b.css"/>' in fixed
    assert "&#160;" in fixed and "&amp;" in fixed and "&#8212;" in fixed and "<br></br>" in fixed
    text = "".join(root.itertext())
    assert "a\xa0b&c\u2014d" in text
    with pytest.raises(RB.BuildError, match="well-formed"):
        RB.make_xml("<html><body><p>never closed</body></html>")


def test_nav_from_ncx_relative_links():
    nav = RB.nav_from_ncx(NCX, "OEBPS/toc.ncx", "OEBPS/Text/nav.xhtml", "en")
    ET.fromstring(nav.encode("utf-8"))
    assert 'href="ch1.xhtml"' in nav and 'href="notes.xhtml#n1"' in nav and 'xml:lang="en"' in nav


@pytest.mark.skipif(not (os.environ.get("FFMPEG") or shutil.which("ffmpeg")), reason="no ffmpeg installed")
def test_real_ffmpeg_mp3(tmp_path):
    wav = write_wav(tmp_path / "c.wav", take([("t", 0.5)]))
    mp3 = tmp_path / "c.mp3"
    RB.ffmpeg_mp3(wav, mp3, "48k")
    data = mp3.read_bytes()
    assert not posixpath.exists(str(mp3) + ".part")
    assert data[0] == 0xFF and data[1] & 0xE0 == 0xE0              # an MP3 frame, no ID3 tag in front
