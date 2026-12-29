"""Read-along inside the book's own EPUB: EPUB 3 Media Overlays from finished takes.

The Mao read-along (the first English book read by Mistral, December 2026) was wrapped into the book's original EPUB
with a one-off script. This module is that script made generic: any EPUB 2 or 3 source, any chapter list, no fixed
paths. The book stays as it is (every spine file, note, index entry and style); only these change:

- every XHTML file that is not well-formed XML (an unclosed ``<meta charset="utf-8">``, an ``&nbsp;``) is fixed by
  ``make_xml`` when the fix is enough, because reading systems parse XHTML as XML and the spans need a parser;
- the narrated chapters get one ``<span id="mo-N">`` per sentence piece inside one text node (``epub_mo``'s fragments,
  so markup stays valid; note-reference numbers in ``<sup>`` get no span) and a link to ``readalong.css``;
- the OPF becomes 3.0 with the Media Overlays metadata, one SMIL + one MP3 per narrated chapter and, when the book
  has none, an EPUB 3 nav document made from its NCX. Spine order is unchanged, so reading positions keep their
  DocFragment numbers.

Timing is the one approved for the Mao read-along, unchanged on purpose: each chapter's takes are trimmed (first/last
10 ms block over -40 dBFS, 50 ms pad) and stitched with 1.0 s after a heading, 1.6 s at a section break, 0.7 s
between paragraphs and 0.25 s between the sentence parts of a paragraph read sentence by sentence (a guardrail
split: exact sentence times). Inside a paragraph read whole, sentence starts are the pauses chosen by
``split_sentences`` (distance to the text-proportional position AND pause length, beta 32: Whisper on Mao's ch03
gave a median error of 0.12-0.15 s). Words of the book's text get times by character position inside their
sentence; ``epub_mo.align_fragments`` matches the XHTML's words to them and ``build_clips`` tiles the chapter, the
first clip starting at 0 so the spoken heading is covered.
"""
from __future__ import annotations

import array
import audioop
import hashlib
import html
import html.entities
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import wave
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import epub_mo as MO
from shared.audio_clean import THRESH_QUIET

RATE = 24000
GAP_AFTER_HEAD = 1.0   # after a chapter heading
GAP_BREAK = 1.6        # at a section break (a jump in the paragraph numbers)
GAP_PARA = 0.7         # between paragraphs
GAP_PART = 0.25        # between the sentence parts of one paragraph
BETA = 32.0            # weight of pause length vs distance in split_sentences (best on Mao's ch03 vs Whisper)
# The sentence split the audio was read with (read_book.py's, the Mao reading): a guardrail-split paragraph has one
# part per match, and split_sentences places one boundary per match.
SPEECH_SENT = re.compile(r"(?<=[.!?…”’])\s+(?=[“‘A-Z(\[])")
ACTIVE_CLASS = "mo-active"
CSS_TEXT = "/* read-along highlight (tts-ereader Media Overlays) */\n.mo-active { background-color: #ffe89a; }\n"

_LOUD_PEAK = 330       # a 10 ms block over -40 dBFS is speech (the Mao reading's chapters.py)
_BLOCK = RATE // 100
_MIN_PAUSE_WINS = 12   # split_sentences: pauses of 120 ms and more are candidates
_PAUSE_CAP_S = 0.8     # longer pauses score like 0.8 s ones
_VOID = ("meta", "link", "br", "hr", "img", "input", "col", "area", "base", "source", "wbr", "param", "embed",
         "track")
_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_CH_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*\Z")
_OPF_NS = "{http://www.idpf.org/2007/opf}"
_SMIL_NS = "{http://www.w3.org/ns/SMIL}"


class BuildError(RuntimeError):
    """The read-along cannot be built as asked; the message names the chapter, file or check."""


# ------------------------------------------------------------------ audio


def load_pcm(path) -> array.array:
    """A take's samples, trimmed to its speech plus 50 ms at each end (as the Mao reading's chapters.py stitched them).

    Speech = a 10 ms block whose peak is over 330 (-40 dBFS); only the ends are scanned. All quiet -> empty array.
    Only 24 kHz 16-bit mono: the stitching and the SMIL times assume one rate.
    """
    try:
        with wave.open(str(path)) as w:
            fmt = (w.getframerate(), w.getsampwidth(), w.getnchannels())
            data = w.readframes(w.getnframes())
    except (wave.Error, EOFError) as e:
        raise ValueError(f"{path}: not a WAV file ({e})") from e
    if fmt != (RATE, 2, 1):
        raise ValueError(f"{path}: {fmt[0]} Hz, {8 * fmt[1]}-bit, {fmt[2]} channel(s); need {RATE} Hz 16-bit mono")
    a = array.array("h", data[:len(data) // 2 * 2])

    def loud(i):
        return audioop.max(data[2 * i:2 * (i + _BLOCK)], 2) > _LOUD_PEAK

    first = next((i for i in range(0, len(a), _BLOCK) if loud(i)), None)
    if first is None:
        return array.array("h")
    last = next(i for i in range((len(a) - 1) // _BLOCK * _BLOCK, first - 1, -_BLOCK) if loud(i))
    pad = int(0.05 * RATE)
    return a[max(0, first - pad):min(len(a), last + _BLOCK + pad)]


def speech_sentences(text: str) -> list:
    """The sentences of a paragraph as the audio was read (SPEECH_SENT), empty pieces dropped."""
    return [x for x in SPEECH_SENT.split(text) if x.strip()]


def _best_effort(pcm_bytes, weights):
    from gemini_readaloud import split_batch_best_effort  # lazy: it pulls in the Gemini engine

    return [len(c) // 2 for c in split_batch_best_effort(pcm_bytes, 2, RATE, weights)]


def split_sentences(pcm_bytes: bytes, weights, beta: float = BETA) -> list:
    """Frame counts of the sentences inside one take (the Mao read-along's split "v2").

    Like gemini_readaloud.split_batch_best_effort, but a sentence pause is usually longer than a comma pause, so the
    candidates are pauses of 120 ms or more (not at the very start or end), each scored by its distance to the
    text-proportional position MINUS beta times its length (capped at 0.8 s), both over max(average sentence seconds,
    1), and chosen jointly (monotone DP). With fewer pauses than boundaries, or bounds that do not increase, it falls
    back to split_batch_best_effort.
    """
    win = _BLOCK
    n = len(pcm_bytes) // 2 // win
    total = n * win
    weights = list(weights)
    if len(weights) <= 1:
        return [len(pcm_bytes) // 2]
    quiet = [audioop.rms(pcm_bytes[i * win * 2:(i + 1) * win * 2], 2) <= THRESH_QUIET for i in range(n)]
    gaps, st = [], None
    for i, q in enumerate([*quiet, False]):
        if q and st is None:
            st = i
        elif not q and st is not None:
            if i - st >= _MIN_PAUSE_WINS and st > 0 and i < n:
                gaps.append(((st + i) * win // 2, (i - st) * win / RATE))
            st = None
    k = len(weights) - 1
    if len(gaps) < k:
        return _best_effort(pcm_bytes, weights)
    tw = sum(weights) or 1
    exp = [total * sum(weights[:j + 1]) / tw for j in range(k)]
    scale = max(total / RATE / len(weights), 1.0)

    def cost(gi, j):
        return abs(gaps[gi][0] - exp[j]) / RATE / scale - beta * min(gaps[gi][1], _PAUSE_CAP_S) / scale

    inf = float("inf")
    m = len(gaps)
    dp = [[inf] * k for _ in range(m)]
    par = [[-1] * k for _ in range(m)]
    for i in range(m):
        dp[i][0] = cost(i, 0)
    for j in range(1, k):
        best, bi = inf, -1
        for i in range(m):
            if i > 0 and dp[i - 1][j - 1] < best:
                best, bi = dp[i - 1][j - 1], i - 1
            if best < inf:
                dp[i][j] = best + cost(i, j)
                par[i][j] = bi
    last = min(range(m), key=lambda i: dp[i][k - 1])
    chosen = [0] * k
    i = last
    for j in range(k - 1, -1, -1):
        chosen[j] = i
        i = par[i][j]
    bounds = [gaps[g][0] for g in chosen]
    if not all(b > a for a, b in zip([0, *bounds], bounds)):
        return _best_effort(pcm_bytes, weights)
    return [b - a for a, b in zip([0, *bounds], [*bounds, total])]


def _silence(seconds):
    return array.array("h", bytes(2 * int(seconds * RATE)))


def chapter_timeline(segments, audio_for):
    """Stitch one chapter's takes and record where every sentence lands.

    segments: the chapter's segment dicts in order ({"id", "n", "seg", "kind", "text" = prepared, as read,
    "plain" = the book's text}); audio_for(seg) -> the take paths: one = the paragraph read whole, several = its
    sentence parts in order, a None entry = a part with no audio (left out). Returns (joined samples, timeline,
    stats); timeline entries are (seg, plain_text, prep_sentences, spans) with spans = [(t0, t1)] in seconds.
    """
    joined, prev, timeline = array.array("h"), None, []
    stats = {"split": 0, "parts": 0, "single": 0}
    for s in segments:
        paths = audio_for(s)
        present = [p for p in (paths or []) if p is not None]
        if not present:
            raise BuildError(f"{s.get('id')}: no audio")
        if prev is not None:
            if prev.get("kind") == "head":
                gap = GAP_AFTER_HEAD
            elif s["n"] - prev["n"] > 1 and s.get("seg", 0) == 0:
                gap = GAP_BREAK
            else:
                gap = GAP_PARA
            joined.extend(_silence(gap))
        prep_sents = speech_sentences(s["text"]) or [s["text"]]
        spans = []
        if len(paths) > 1:                        # read sentence by sentence (guardrail): exact times
            for i, p in enumerate(present):
                if i:
                    joined.extend(_silence(GAP_PART))
                a = load_pcm(p)
                t0 = len(joined) / RATE
                joined.extend(a)
                spans.append((t0, len(joined) / RATE))
            stats["parts"] += 1
            if len(spans) != len(prep_sents):
                spans = [(spans[0][0], spans[-1][1])]
                prep_sents = [s["text"]]
        else:
            a = load_pcm(present[0])
            t0 = len(joined) / RATE
            joined.extend(a)
            if len(prep_sents) > 1:
                t = t0
                for f in split_sentences(a.tobytes(), [len(x) for x in prep_sents]):
                    spans.append((t, t + f / RATE))
                    t += f / RATE
                stats["split"] += 1
            else:
                spans = [(t0, len(joined) / RATE)]
                stats["single"] += 1
        timeline.append((s, s.get("plain", s["text"]), prep_sents, spans))
        prev = s
    return joined, timeline, stats


def word_events(timeline):
    """epub_mo.align_fragments inputs: one 'segment' per paragraph (its book text) with per-token times.

    When the book's text has as many sentences as the spans, each word gets a time by its character position inside
    its own sentence; else by its position in the paragraph, mapped onto the prepared sentences' spans.
    Returns (segments, offsets, events, paired) with paired = paragraphs timed sentence by sentence.
    """
    segments, offsets, events, paired = [], [], [], 0
    for _s, text, prep_sents, spans in timeline:
        ps = speech_sentences(text)
        ev = []
        if len(ps) == len(spans):
            paired += 1
            for sent, (t0, t1) in zip(ps, spans):
                for m in MO.TOKEN.finditer(sent):
                    ev.append((t0 + (t1 - t0) * m.start() / max(1, len(sent)), 0.0, m.group(0)))
        else:
            plen = sum(len(x) for x in prep_sents) or 1
            edges, c = [], 0
            for x, sp in zip(prep_sents, spans):
                edges.append((c, c + len(x), sp))
                c += len(x)
            for m in MO.TOKEN.finditer(text):
                pos = m.start() / max(1, len(text)) * plen
                lo, hi, (t0, t1) = next((e for e in edges if e[0] <= pos < e[1]), edges[-1])
                ev.append((t0 + (t1 - t0) * (pos - lo) / max(1, hi - lo), 0.0, m.group(0)))
        segments.append((None, None, text))
        offsets.append((0.0, 0.0))
        events.append(ev)
    return segments, offsets, events, paired


# ------------------------------------------------------------------ XHTML


def _parse_error(text):
    try:
        ET.fromstring(text.encode("utf-8"))
        return None
    except ET.ParseError as e:
        return str(e)


def _close_void(m):
    name, attrs = m.group(1), m.group(2)
    if attrs.rstrip().endswith("/"):
        return m.group(0)
    if re.match(r"\s*</" + re.escape(name) + r"\s*>", m.string[m.end():], re.I):
        return m.group(0)                          # <br></br> is already well-formed
    return f"<{name}{attrs.rstrip()}/>"


def _numeric_entity(m):
    name = m.group(1)
    if name in _XML_ENTITIES:
        return m.group(0)
    chars = html.entities.html5.get(name + ";")
    if chars is None:
        return m.group(0)
    return "".join(f"&#{ord(c)};" for c in chars)


def make_xml(raw: str) -> str:
    """Well-formed XHTML for ElementTree, or BuildError.

    Returns raw unchanged when it parses. Else closes unclosed void elements (meta, link, br, ...) and turns HTML
    named entities XML lacks (&nbsp;, &mdash;) into numeric references, then parses again.
    """
    if _parse_error(raw) is None:
        return raw
    void = "|".join(_VOID)
    fixed = re.sub(r"<(" + void + r")\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>", _close_void, raw, flags=re.I)
    fixed = re.sub(r"&([A-Za-z][A-Za-z0-9]*);", _numeric_entity, fixed)
    err = _parse_error(fixed)
    if err is not None:
        raise BuildError(f"not well-formed XML even after closing void tags and fixing entities: {err}")
    return fixed


def _sup_ranges(raw):
    return [(m.start(), m.end()) for m in re.finditer(r"<sup\b.*?</sup>", raw, re.S)]


def _href(path):
    return quote(path, safe="/!$&'()*+,;=:@")


def _attr(value):
    return escape(value, {'"': "&quot;"})


def _smil(clips, text_rel, audio_rel):
    pars = "\n".join(f'  <par id="par-{fi}"><text src="{_attr(text_rel)}#mo-{fi}"/>'
                     f'<audio src="{_attr(audio_rel)}" clipBegin="{b:.3f}s" clipEnd="{e:.3f}s"/></par>'
                     for fi, b, e in clips)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<smil xmlns="http://www.w3.org/ns/SMIL" '
            'xmlns:epub="http://www.idpf.org/2007/ops" version="3.0">\n'
            f'<body epub:textref="{_attr(text_rel)}">\n{pars}\n</body>\n</smil>\n')


def _opf_path(z):
    try:
        root = ET.fromstring(z.read("META-INF/container.xml"))
    except KeyError as e:
        raise BuildError("no META-INF/container.xml") from e
    except ET.ParseError as e:
        raise BuildError(f"META-INF/container.xml: {e}") from e
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "rootfile" and el.get("full-path"):
            return el.get("full-path")
    raise BuildError("META-INF/container.xml names no rootfile")


# ------------------------------------------------------------------ one chapter


@dataclass
class ChapterBuild:
    """One narrated chapter, ready for package(): the new XHTML, its SMIL, its MP3 and numbers."""

    ch_id: str
    href: str                  # zip path of the chapter XHTML
    xhtml: str
    smil: str
    mp3: Path
    duration: float
    report: dict = field(default_factory=dict)


def _signature(src_bytes, opf, ch_id, href, segments, paths, bitrate):
    h = hashlib.sha1()
    h.update(src_bytes)
    h.update(json.dumps([opf, ch_id, href, GAP_AFTER_HEAD, GAP_BREAK, GAP_PARA, GAP_PART, BETA, bitrate]).encode())
    for s, ps in zip(segments, paths):
        h.update(json.dumps([s.get("id"), s.get("n"), s.get("seg"), s.get("kind"), s.get("text"),
                             s.get("plain")], ensure_ascii=False).encode("utf-8"))
        for p in ps or []:
            if p is None:
                h.update(b"<none>")
                continue
            try:
                st = os.stat(p)
            except OSError as e:
                raise BuildError(f"{s.get('id')}: audio file missing: {p}") from e
            h.update(json.dumps([os.path.basename(str(p)), st.st_size, st.st_mtime_ns]).encode("utf-8"))
    return h.hexdigest()


def build_chapter(epub_path, ch_id, href, segments, audio_for, out_dir, encode=None, bitrate="48k") -> ChapterBuild:
    """Build one chapter's spans, SMIL and MP3 (out_dir/<ch_id>.mp3), cached in out_dir/<ch_id>.json.

    The cache holds the result for a signature over the XHTML source, every segment, every take file (name, size,
    mtime) and the timing constants: a matching signature with the MP3 present returns the cached build without
    encoding again (a long book is built chapter by chapter, and a rebuild after one Gemini fill redoes one chapter).
    """
    if not _CH_ID.match(ch_id):
        raise BuildError(f"chapter id {ch_id!r}: use letters, digits, '_', '.', '-' (it becomes an XML id)")
    encode = encode or ffmpeg_mp3
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(epub_path) as z:
        opf = _opf_path(z)
        try:
            src_bytes = z.read(href)
        except KeyError as e:
            raise BuildError(f"{ch_id}: {href} is not in the EPUB") from e
    paths = [audio_for(s) for s in segments]
    sig = _signature(src_bytes, opf, ch_id, href, segments, paths, bitrate)
    mp3 = out_dir / f"{ch_id}.mp3"
    cache = out_dir / f"{ch_id}.json"
    if cache.is_file() and mp3.is_file():
        try:
            c = json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            c = {}
        if c.get("signature") == sig:
            return ChapterBuild(ch_id, href, c["xhtml"], c["smil"], mp3, c["duration"], c.get("report") or {})

    t_start = time.time()
    raw = make_xml(src_bytes.decode("utf-8"))
    if re.search(r"\bid\s*=\s*[\"']mo-", raw):
        raise BuildError(f"{ch_id}: {href} already uses mo- ids")
    resolved = dict(zip(map(id, segments), paths))
    joined, timeline, st = chapter_timeline(segments, lambda s: resolved[id(s)])
    dur = len(joined) / RATE
    segs, offsets, events, paired = word_events(timeline)
    runs = MO.text_runs(raw)
    sups = _sup_ranges(raw)
    frags = [f for f in MO.extract_fragments(raw, runs) if not any(a <= f["inj_start"] < b for a, b in sups)]
    frag_begin, n_orig, matched, n_prep = MO.align_fragments(frags, segs, offsets, events)
    if not frag_begin:
        raise BuildError(f"{ch_id}: no word of {href} matched the reading")
    frag_begin[min(frag_begin)] = 0.0
    clips = MO.build_clips(frags, frag_begin, dur)
    new = MO.inject_spans(raw, frags, clips)
    err = _parse_error(new)
    if err:
        raise BuildError(f"{ch_id}: {href} is not well-formed after the spans: {err}")
    opf_dir = posixpath.dirname(opf)
    smil_path = posixpath.join(opf_dir, "smil", f"{ch_id}.smil")
    audio_path = posixpath.join(opf_dir, "audio", f"{ch_id}.mp3")
    smil_dir = posixpath.dirname(smil_path)
    sm = _smil(clips, _href(posixpath.relpath(href, smil_dir)), _href(posixpath.relpath(audio_path, smil_dir)))

    fd, wav_tmp = tempfile.mkstemp(prefix=f".{ch_id}-", suffix=".wav", dir=str(out_dir))
    os.close(fd)
    try:
        with wave.open(wav_tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(joined.tobytes())
        encode(Path(wav_tmp), mp3, bitrate)
    finally:
        if os.path.exists(wav_tmp):
            os.unlink(wav_tmp)
    covered = len(clips)
    report = {"minutes": round(dur / 60, 1), "paragraphs": len(timeline), "paragraphs_split_by_pauses": st["split"],
              "paragraphs_in_parts": st["parts"], "sentence_counts_paired": paired, "fragments": len(frags),
              "fragments_with_audio": covered, "words_book": n_orig, "words_matched": matched,
              "words_timed": n_prep, "mp3_mb": round(mp3.stat().st_size / 1e6, 1),
              "secs": round(time.time() - t_start)}
    tmp = cache.with_name(cache.name + ".tmp")
    tmp.write_text(json.dumps({"signature": sig, "xhtml": new, "smil": sm, "duration": dur, "report": report},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cache)
    return ChapterBuild(ch_id, href, new, sm, mp3, dur, report)


def ffmpeg_mp3(wav_path, mp3_path, bitrate="48k"):
    """Encode the stitched chapter (LAME, mono 24 kHz, no ID3 tag, Xing header for exact seeking), as the Mao
    read-along did."""
    ff = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if not ff:
        raise BuildError("no ffmpeg: put it on PATH or set FFMPEG")
    mp3_path = Path(mp3_path)
    part = mp3_path.with_name(mp3_path.name + ".part")
    cmd = [ff, "-v", "error", "-y", "-i", str(wav_path), "-c:a", "libmp3lame", "-b:a", bitrate, "-ac", "1",
           "-ar", str(RATE), "-id3v2_version", "0", "-write_xing", "1", "-f", "mp3", str(part)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        if part.exists():
            part.unlink()
        raise BuildError(f"ffmpeg failed on {wav_path}: {r.stderr.strip()[-500:]}")
    os.replace(part, mp3_path)


# ------------------------------------------------------------------ the EPUB

_ATTR = re.compile(r"([A-Za-z_][\w:.-]*)\s*=\s*(\"([^\"]*)\"|'([^']*)')")


def _attrs(tag_text):
    return {m.group(1): html.unescape(m.group(3) if m.group(3) is not None else m.group(4))
            for m in _ATTR.finditer(tag_text)}


def _resolve(base_dir, href):
    return posixpath.normpath(posixpath.join(base_dir, unquote(href.split("#", 1)[0])))


def _add_attr(tag, name, value):
    """The tag text with one more attribute, before its '/>' or '>'."""
    m = re.search(r"\s*/?>\Z", tag)
    return f'{tag[:m.start()]} {name}="{_attr(value)}"{tag[m.start():]}'


def _free(name, taken):
    stem, ext = posixpath.splitext(name)
    k, cand = 1, name
    while cand in taken:
        cand = f"{stem}-{k}{ext}"
        k += 1
    return cand


def _local(el):
    return el.tag.rsplit("}", 1)[-1]


def _kids(el, name):
    return [c for c in el if _local(c) == name]


def nav_from_ncx(ncx: str, ncx_path: str, nav_path: str, lang=None) -> str:
    """An EPUB 3 nav document from an NCX (labels and nesting kept; links made relative to the nav's folder).

    A point without a label shows its link target; one without a target becomes a <span>.
    """
    root = ET.fromstring(make_xml(ncx).encode("utf-8"))
    nav_map = next((el for el in root.iter() if _local(el) == "navMap"), None)
    ncx_dir, nav_dir = posixpath.dirname(ncx_path), posixpath.dirname(nav_path)

    def label_of(p):
        for lab in _kids(p, "navLabel"):
            for t in _kids(lab, "text"):
                if (t.text or "").strip():
                    return " ".join(t.text.split())
        return ""

    def ol(points, depth):
        lis = []
        for p in points:
            content = next(iter(_kids(p, "content")), None)
            src = content.get("src") if content is not None else None
            label = label_of(p)
            if src:
                path, _, frag = src.partition("#")
                rel = _href(posixpath.relpath(_resolve(ncx_dir, path), nav_dir or ".")) + (f"#{frag}" if frag else "")
                item = f'<a href="{_attr(rel)}">{escape(label or posixpath.basename(path))}</a>'
            else:
                item = f"<span>{escape(label or '-')}</span>"
            kids = _kids(p, "navPoint")
            sub = f"\n{ol(kids, depth + 1)}\n{'  ' * depth}" if kids else ""
            lis.append(f"{'  ' * depth}<li>{item}{sub}</li>")
        return f"{'  ' * depth}<ol>\n" + "\n".join(lis) + f"\n{'  ' * depth}</ol>"

    points = _kids(nav_map, "navPoint") if nav_map is not None else []
    body = ol(points, 2) if points else "    <ol>\n      <li><span>-</span></li>\n    </ol>"
    lang_attr = f' xml:lang="{_attr(lang)}" lang="{_attr(lang)}"' if lang else ""
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" '
            f'xmlns:epub="http://www.idpf.org/2007/ops"{lang_attr}>\n<head><meta charset="utf-8"/>'
            '<title>Contents</title></head>\n<body>\n  <nav epub:type="toc" id="toc">\n    <h1>Contents</h1>\n'
            f'{body}\n  </nav>\n</body>\n</html>\n')


def _link_css(xhtml, href_css, chapter_path):
    rel = _href(posixpath.relpath(href_css, posixpath.dirname(chapter_path) or "."))
    link = f'<link rel="stylesheet" type="text/css" href="{_attr(rel)}"/>'
    m = re.search(r"</head\s*>", xhtml, re.I)
    if not m:
        raise BuildError(f"{chapter_path}: no </head> for the highlight stylesheet")
    return xhtml[:m.start()] + link + xhtml[m.start():]


def _upgrade_opf(opf, opf_dir, names, builds, narrator):
    """The OPF upgraded to 3.0 with the overlay items and metadata.

    Returns (new OPF text, additions {zip path: text | Path | ("ncx", ncx path, language)}, the manifest's XHTML zip
    paths, the highlight stylesheet's zip path, the new nav document's zip path or None).
    """
    m = re.search(r"(<(?:[\w.-]+:)?package\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?\bversion\s*=\s*[\"'])([^\"']*)([\"'])",
                  opf)
    if not m:
        raise BuildError("OPF: no package version")
    ver = m.group(2).strip()
    from_epub2 = ver.startswith("2")
    if from_epub2:
        opf = opf[:m.start(2)] + "3.0" + opf[m.end(2):]
    elif not ver.startswith("3"):
        raise BuildError(f"OPF version {ver!r}: only EPUB 2 and 3 are handled")
    man = re.search(r"<((?:[\w.-]+:)?)manifest\b[^>]*>(.*?)</(?:[\w.-]+:)?manifest\s*>", opf, re.S)
    if not man:
        raise BuildError("OPF: no manifest")
    pfx = man.group(1)
    tags = list(re.finditer(r"<(?:[\w.-]+:)?item\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", man.group(2)))
    items = []
    for t in tags:
        a = _attrs(t.group(0))
        full = _resolve(opf_dir, a.get("href", "")) if "://" not in a.get("href", "") else None
        items.append({"tag": t.group(0), "start": man.start(2) + t.start(), "end": man.start(2) + t.end(),
                      "attrs": a, "full": full})
    ids = {i["attrs"].get("id") for i in items}
    new_tag = {}                                  # item index -> new tag text

    by_full = {}
    for k, i in enumerate(items):
        by_full.setdefault(i["full"], []).append(k)
    seen = set()
    for b in builds:
        if b.ch_id in seen:
            raise BuildError(f"{b.ch_id}: built twice")
        seen.add(b.ch_id)
        ks = by_full.get(posixpath.normpath(b.href))
        if not ks:
            raise BuildError(f"{b.ch_id}: no manifest item has href {b.href}")
        k = ks[0]
        if "media-overlay" in items[k]["attrs"]:
            raise BuildError(f"{b.ch_id}: {b.href} already has a media overlay")
        if f"mo-{b.ch_id}" in ids:
            raise BuildError(f"{b.ch_id}: the manifest already has an item with id mo-{b.ch_id}")
        new_tag[k] = _add_attr(items[k]["tag"], "media-overlay", f"mo-{b.ch_id}")

    cover = None
    for mt in re.finditer(r"<(?:[\w.-]+:)?meta\b[^>]*>", opf):
        a = _attrs(mt.group(0))
        if a.get("name") == "cover" and a.get("content"):
            cover = a["content"]
    if cover:
        for k, i in enumerate(items):
            if i["attrs"].get("id") == cover and "properties" not in i["attrs"]:
                new_tag[k] = _add_attr(new_tag.get(k, i["tag"]), "properties", "cover-image")

    taken = set(names)
    taken_ids = set(ids)
    adds, new_items = {}, []

    def new_id(base):
        cand = _free(base, taken_ids)
        taken_ids.add(cand)
        return cand

    def rel(full):
        return _href(posixpath.relpath(full, opf_dir or "."))

    nav_path = None
    if not any("nav" in (i["attrs"].get("properties") or "").split() for i in items):
        nav_path = _free(posixpath.join(opf_dir, "nav.xhtml"), taken)
        taken.add(nav_path)
        ncx = next((i for i in items if i["attrs"].get("media-type") == "application/x-dtbncx+xml"), None)
        lang = re.search(r"<dc:language\b[^>]*>\s*([^<\s]+)\s*</dc:language>", opf)
        if ncx is None or ncx["full"] not in names:
            raise BuildError("the book has neither an EPUB 3 nav document nor an NCX to make one from")
        adds[nav_path] = ("ncx", ncx["full"], lang.group(1) if lang else None)
        new_items.append(f'<{pfx}item href="{rel(nav_path)}" id="{new_id("nav")}" '
                         'media-type="application/xhtml+xml" properties="nav"/>')
    css_path = _free(posixpath.join(opf_dir, "readalong.css"), taken)
    taken.add(css_path)
    adds[css_path] = CSS_TEXT
    new_items.append(f'<{pfx}item href="{rel(css_path)}" id="{new_id("readalong-css")}" media-type="text/css"/>')
    for b in builds:
        smil_path = posixpath.join(opf_dir, "smil", f"{b.ch_id}.smil")
        audio_path = posixpath.join(opf_dir, "audio", f"{b.ch_id}.mp3")
        for p in (smil_path, audio_path):
            if p in taken:
                raise BuildError(f"{b.ch_id}: {p} is already in the EPUB")
            taken.add(p)
        taken_ids.add(f"mo-{b.ch_id}")
        adds[smil_path] = b.smil
        adds[audio_path] = Path(b.mp3)
        new_items.append(f'<{pfx}item href="{rel(smil_path)}" id="mo-{b.ch_id}" media-type="application/smil+xml"/>')
        new_items.append(f'<{pfx}item href="{rel(audio_path)}" id="{new_id("audio-" + b.ch_id)}" '
                         'media-type="audio/mpeg"/>')

    for k in sorted(new_tag, reverse=True):
        opf = opf[:items[k]["start"]] + new_tag[k] + opf[items[k]["end"]:]
    opf = re.sub(r"(</(?:[\w.-]+:)?manifest\s*>)", lambda mm: "\n".join(new_items) + "\n" + mm.group(1), opf, count=1)

    md = re.search(r"<((?:[\w.-]+:)?)metadata\b[^>]*>(.*?)</(?:[\w.-]+:)?metadata\s*>", opf, re.S)
    if not md:
        raise BuildError("OPF: no metadata")
    mp = md.group(1)
    inner = md.group(2)
    stale = r"(?:dcterms:modified|media:duration|media:active-class)"
    inner = re.sub(r"\s*<(?:[\w.-]+:)?meta\b[^>]*\bproperty\s*=\s*[\"']" + stale + r"[\"'][^>]*>.*?</(?:[\w.-]+:)?meta>",
                   "", inner, flags=re.S)
    refines = []
    if from_epub2:
        inner, refines = _epub2_dc_attributes(inner, mp, set(re.findall(r"\bid\s*=\s*[\"']([^\"']+)", opf)))
    total = sum(b.duration for b in builds)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    metas = [f'<{mp}meta property="dcterms:modified">{now}</{mp}meta>']
    for b in builds:
        metas.append(f'<{mp}meta property="media:duration" refines="#mo-{b.ch_id}">'
                     f"{MO.clock_value(b.duration)}</{mp}meta>")
    metas += refines
    metas += [f'<{mp}meta property="media:duration">{MO.clock_value(total)}</{mp}meta>',
              f'<{mp}meta property="media:narrator">{escape(narrator)}</{mp}meta>',
              f'<{mp}meta property="media:active-class">{ACTIVE_CLASS}</{mp}meta>']
    inner = inner.rstrip() + "\n" + "\n".join(metas) + "\n"
    opf = opf[:md.start(2)] + inner + opf[md.end(2):]
    xhtml_paths = [i["full"] for i in items if i["attrs"].get("media-type") == "application/xhtml+xml" and i["full"]]
    return opf, adds, xhtml_paths, css_path, nav_path


_DC_START = re.compile(r"<(dc:[\w-]+)\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*?)(/?)>")
_OPF_ATTR = re.compile(r"\s+opf:([\w-]+)\s*=\s*(\"[^\"]*\"|'[^']*')")


def _epub2_dc_attributes(inner, mp, taken):
    """EPUB 2 puts opf:role / opf:file-as / opf:scheme / opf:event on dc:*
    elements; an EPUB 3 package must not (epubcheck errors; Calibre writes
    them). They are removed; role and file-as move into refines metas
    (role with scheme marc:relators), scheme and event are dropped.
    Returns (metadata text, new meta elements)."""
    metas = []

    def fix(m):
        name, attrs, close = m.group(1), m.group(2), m.group(3)
        found = [(a, html.unescape(v[1:-1])) for a, v in _OPF_ATTR.findall(attrs)]
        if not found:
            return m.group(0)
        attrs = _OPF_ATTR.sub("", attrs)
        keep = [(a, v) for a, v in found if a in ("role", "file-as") and v.strip()]
        if keep:
            el_id = _attrs(attrs).get("id")
            if not el_id:
                el_id = _free(f"meta-{name[3:]}", taken)
                taken.add(el_id)
                attrs += f' id="{el_id}"'
            for a, v in keep:
                extra = ' scheme="marc:relators"' if a == "role" else ""
                metas.append(f'<{mp}meta refines="#{_attr(el_id)}" property="{a}"{extra}>{escape(v)}</{mp}meta>')
        return f"<{name}{attrs}{close}>"

    return _DC_START.sub(fix, inner), metas


def _check(path, opf_path, builds, ok_xhtml):
    """The Mao read-along's checks on the written file; returns the problems found."""
    errors = []
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        zn = {i.filename for i in infos}
        if not infos or infos[0].filename != "mimetype" or infos[0].compress_type != zipfile.ZIP_STORED:
            errors.append("mimetype is not the first, stored entry")
        o = ET.fromstring(z.read(opf_path))
        opf_dir = posixpath.dirname(opf_path)
        if not (o.get("version") or "").startswith("3"):
            errors.append(f"OPF version {o.get('version')}")
        manifest = next((el for el in o if _local(el) == "manifest"), None)
        items = {i.get("id"): i for i in (_kids(manifest, "item") if manifest is not None else [])}
        for i in items.values():
            href = i.get("href") or ""
            if "://" in href:
                continue
            full = _resolve(opf_dir, href)
            if full not in zn:
                errors.append(f"missing {href}")
                continue
            if i.get("media-type") == "application/xhtml+xml" and full in ok_xhtml:
                err = _parse_error(z.read(full).decode("utf-8", "replace"))
                if err:
                    errors.append(f"{href}: {err}")
            mo = i.get("media-overlay")
            if mo and (mo not in items or items[mo].get("media-type") != "application/smil+xml"):
                errors.append(f"{href}: overlay id {mo} is not a SMIL item")
        pars = 0
        for b in builds:
            smil_path = posixpath.join(opf_dir, "smil", f"{b.ch_id}.smil")
            smil_dir = posixpath.dirname(smil_path)
            root = ET.fromstring(z.read(smil_path))
            prev = 0.0
            texts = {}
            for par in root.iter(f"{_SMIL_NS}par"):
                pars += 1
                src = par.find(f"{_SMIL_NS}text").get("src")
                doc, _, frag = src.partition("#")
                doc = _resolve(smil_dir, doc)
                if doc not in texts:
                    texts[doc] = z.read(doc).decode("utf-8", "replace") if doc in zn else None
                if texts[doc] is None:
                    errors.append(f"{b.ch_id}: text {doc} missing")
                elif f'id="{frag}"' not in texts[doc]:
                    errors.append(f"{b.ch_id}: no #{frag} in {doc}")
                a = par.find(f"{_SMIL_NS}audio")
                if _resolve(smil_dir, a.get("src")) not in zn:
                    errors.append(f"{b.ch_id}: audio {a.get('src')} missing")
                cb, ce = float(a.get("clipBegin")[:-1]), float(a.get("clipEnd")[:-1])
                if ce <= cb or cb < prev - 0.001 or ce > b.duration + 0.01:
                    errors.append(f"{b.ch_id}: clip {frag} {cb}-{ce}")
                prev = ce
    return errors, pars


def package(src_epub, dst_epub, builds, narrator) -> dict:
    """Write the read-along EPUB: the source book + the builds' spans, SMILs and MP3s (EPUB 2 or 3 source).

    Written to dst + ".tmp" and renamed only after the checks pass; a report <dst stem>.report.json goes beside it.
    """
    src_epub, dst = Path(src_epub), Path(dst_epub)
    builds = list(builds)
    with zipfile.ZipFile(src_epub) as src:
        names = [n for n in src.namelist() if not n.endswith("/")]
        opf_path = _opf_path(src)
        opf_dir = posixpath.dirname(opf_path)
        opf, adds, xhtml_paths, css_path, nav_path = _upgrade_opf(src.read(opf_path).decode("utf-8"), opf_dir,
                                                                  set(names), builds, narrator)
        replacements = {opf_path: opf.encode("utf-8")}
        narrated = {posixpath.normpath(b.href) for b in builds}
        ok_xhtml, unfixed = set(narrated), []
        for b in builds:
            replacements[posixpath.normpath(b.href)] = _link_css(b.xhtml, css_path, b.href).encode("utf-8")
        for p in xhtml_paths:
            if p in narrated or p not in names:
                continue
            raw = src.read(p).decode("utf-8", "replace")
            if _parse_error(raw) is None:
                ok_xhtml.add(p)
                continue
            try:
                replacements[p] = make_xml(raw).encode("utf-8")
                ok_xhtml.add(p)
            except BuildError:
                unfixed.append(p)                 # broken in the source and not fixable: left as it was
        if nav_path:
            _, ncx_full, lang = adds[nav_path]
            adds[nav_path] = nav_from_ncx(src.read(ncx_full).decode("utf-8"), ncx_full, nav_path, lang)
            ok_xhtml.add(nav_path)

        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp")
        try:
            with zipfile.ZipFile(tmp, "w") as z:
                mt = src.read("mimetype") if "mimetype" in names else b"application/epub+zip"
                z.writestr("mimetype", mt, zipfile.ZIP_STORED)
                for name in names:
                    if name == "mimetype":
                        continue
                    data = replacements.get(name)
                    z.writestr(name, data if data is not None else src.read(name), zipfile.ZIP_DEFLATED)
                for name, data in adds.items():
                    if isinstance(data, Path):
                        z.write(data, name, zipfile.ZIP_STORED)
                    else:
                        z.writestr(name, data.encode("utf-8"), zipfile.ZIP_DEFLATED)
            errors, pars = _check(tmp, opf_path, builds, ok_xhtml)
        except BaseException:
            if tmp.exists():
                tmp.unlink()
            raise
    if errors:
        tmp.unlink()
        raise BuildError(f"{len(errors)} check(s) failed: " + "; ".join(errors[:20]))
    os.replace(tmp, dst)
    sha = hashlib.sha256()
    with open(dst, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
    total = sum(b.duration for b in builds)
    summary = {"file": str(dst), "bytes": dst.stat().st_size, "sha256": sha.hexdigest(), "chapters": len(builds),
               "hours": round(total / 3600, 2), "pars": pars,
               "chapters_report": {b.ch_id: b.report for b in builds}}
    if unfixed:
        summary["xhtml_left_unparsable"] = unfixed
    dst.with_name(dst.stem + ".report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                                        encoding="utf-8")
    return summary
