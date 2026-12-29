"""Tests for shared/book_text.py: extraction, edit-based preparation and segments, on synthetic EPUBs and
placeholder sentences only (no book text)."""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from shared import book_text as bt  # noqa: E402

CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""

PAGE = """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head><title>Placeholder Title</title></head>
<body>
{body}
</body>
</html>
"""


def _epub(path: Path, pages, extra_manifest=""):
    """pages = [(href under OPS/, body html)], in spine order. Item ids are deliberately not the file stems."""
    manifest, spine_refs = [], []
    for i, (href, _body) in enumerate(pages):
        manifest.append(f'<item id="item{i}" href="{href}" media-type="application/xhtml+xml"/>')
        spine_refs.append(f'<itemref idref="item{i}"/>')
    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title></metadata>
  <manifest>
    <item id="css" href="style.css" media-type="text/css"/>
    {extra_manifest}
    {chr(10).join(manifest)}
  </manifest>
  <spine><itemref idref="css"/>{''.join(spine_refs)}</spine>
</package>
"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OPS/book.opf", opf)
        z.writestr("OPS/style.css", "p {}")
        for href, body in pages:
            z.writestr("OPS/" + href, PAGE.format(body=body))
    return path


CHAPTER_BODY = """
<h2 class="num"><a id="page_7"/>7</h2>
<h2 class="title">THE HOUSE BY THE RIVER</h2>
<p class="first">The first paragraph of the chapter.<sup class="sup"><a href="notes.html#n1">1</a></sup> It goes on.</p>
<p class="indent">A second one with a noteref<a epub:type="noteref" href="notes.html#n2">2</a> and an
   entity &amp; a dash&#8212;here.</p>
<blockquote><p class="q">A quoted line,<br/>broken in two.</p></blockquote>
<p class="center">* * *</p>
<p class="indent">After the break &#8220;quoted&#8221; text.</p>
<p class="poem1">A verse set as a block.</p>
<p class="center">* * *</p>
"""


@pytest.fixture
def book(tmp_path):
    return _epub(tmp_path / "book.epub", [
        ("text/Cover Page.xhtml", "<div><img src='../images/cover.jpg' alt='cover'/></div>"),
        ("text/ch01.xhtml", CHAPTER_BODY),
        ("text/sub/ch01.xhtml", "<p>Another file with the same stem.</p>"),
        ("text/ch01 copy.xhtml", "<h1>II</h1><p>Short.</p>"),
    ])


# ---------------------------------------------------------------------------------------------------------------
# spine and extraction


def test_spine_order_ids_and_collisions(book):
    sp = bt.spine(book)
    assert [s["index"] for s in sp] == [0, 1, 2, 3]
    assert [s["id"] for s in sp] == ["cover-page", "ch01", "ch01-2", "ch01-copy"]
    assert [s["href"] for s in sp] == ["OPS/text/Cover Page.xhtml", "OPS/text/ch01.xhtml",
                                       "OPS/text/sub/ch01.xhtml", "OPS/text/ch01 copy.xhtml"]
    assert sp[0]["chars"] == 0 and sp[0]["first"] == ""          # the css item is not XHTML and is left out
    assert sp[1]["first"] == "Chapter Seven. The House by the River. The first paragraph o"
    assert sp[1]["chars"] > 60 and len(sp[1]["first"]) == 60


def test_spine_reads_the_opf_named_by_the_container(tmp_path):
    p = tmp_path / "b.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("META-INF/container.xml", CONTAINER.replace("OPS/book.opf", "deep/x/pkg.opf"))
        z.writestr("deep/x/pkg.opf", '<package><manifest><item href="../p%201.html" id="a" '
                                     'media-type="application/xhtml+xml"/></manifest>'
                                     '<spine><itemref idref="a"/></spine></package>')
        z.writestr("deep/p 1.html", PAGE.format(body="<p>Text.</p>"))
    assert [(s["id"], s["href"]) for s in bt.spine(p)] == [("p-1", "deep/p 1.html")]


def test_extract_chapter(book):
    recs = bt.extract_chapter(book, "OPS/text/ch01.xhtml", "ch01")
    assert [r["n"] for r in recs] == list(range(len(recs)))
    assert all(r["ch"] == "ch01" for r in recs)
    assert [(r["kind"], r["text"]) for r in recs] == [
        ("head", "Chapter Seven. The House by the River."),
        ("para", "The first paragraph of the chapter. It goes on."),
        ("para", "A second one with a noteref and an entity & a dash—here."),
        ("block", "A quoted line, broken in two."),
        ("break", ""),
        ("para", "After the break “quoted” text."),
        ("block", "A verse set as a block."),
    ]                                                   # the trailing break is dropped


def test_extract_breaks_and_headings(tmp_path):
    body = """<hr/><p>One.</p><p><img src="../img/orn.png" alt=""/></p><hr/><p>⁂</p><p>Two.</p>
    <h3>A Sub Heading</h3><ul><li>An item.</li><li><p class="x">A para item.</p></li></ul>
    <p>Three<span epub:type="pagebreak" title="9">9</span>.</p>"""
    p = _epub(tmp_path / "b.epub", [("c.xhtml", body), ("h.xhtml", "<h1>Only a Title</h1>"),
                                    ("r.xhtml", "<h1>XIV</h1><h2>“WHO IS HE?”</h2><p>Text.</p>")])
    recs = bt.extract_chapter(p, "OPS/c.xhtml", "c")
    assert [(r["kind"], r["text"]) for r in recs] == [
        ("para", "One."), ("break", ""), ("para", "Two."), ("para", "A Sub Heading"),
        ("block", "An item."), ("block", "A para item."), ("para", "Three."),
    ]                                       # no heading record: no heading text before the first paragraph
    assert bt.extract_chapter(p, "OPS/h.xhtml", "h") == []
    assert bt.extract_chapter(p, "OPS/r.xhtml", "r")[0]["text"] == "Chapter Fourteen. “Who Is He?”"


def test_number_words():
    assert [bt.number_words(n) for n in (0, 1, 13, 20, 21, 36, 40, 99, 100, 117, 199)] == [
        "Zero", "One", "Thirteen", "Twenty", "Twenty-one", "Thirty-six", "Forty", "Ninety-nine", "One Hundred",
        "One Hundred Seventeen", "One Hundred Ninety-nine"]
    with pytest.raises(ValueError):
        bt.number_words(200)


def test_title_case():
    assert bt.title_case("THE XI’AN INCIDENT") == "The Xi’an Incident"
    assert bt.title_case("A HOUSE OF THE PEOPLE AND THE STATE") == "A House of the People and the State"
    assert bt.title_case("“I THINK, THEREFORE, I AM”") == "“I Think, Therefore, I Am”"
    assert bt.title_case("CONTROL OVER THE BBC") == "Control over the BBC"
    assert bt.title_case("WORLD WAR II") == "World War II"
    assert bt.title_case("DOG EAT DOG, COMMUNIST-STYLE") == "Dog Eat Dog, Communist-Style"
    assert bt.title_case("THE NASA YEARS", keep_upper=["nasa"]) == "The NASA Years"
    assert bt.heading_line(["CHAPTER 3", "THE END"]) == "Chapter Three. The End."
    assert bt.heading_line(["Prologue", "Already Mixed Case"]) == "Prologue. Already Mixed Case."


# ---------------------------------------------------------------------------------------------------------------
# preparation


def _paras(*texts, ch="c1"):
    recs = [{"ch": ch, "n": 0, "kind": "head", "text": "Chapter One. The Start."}]
    for t in texts:
        recs.append({"ch": ch, "n": len(recs), "kind": "break" if t == "" else "para", "text": t})
    return recs


def test_fixed_rules():
    assert bt.fixed_rules("Com[rade] Lee [a]t home") == "Comrade Lee at home"
    assert bt.fixed_rules("[P]urpose and St[ephen]’s hat") == "Purpose and Stephen’s hat"
    assert bt.fixed_rules("the man. . . . He left") == "the man… He left"
    assert bt.fixed_rules("an account . . . [the rest]") == "an account… [the rest]"
    assert bt.fixed_rules(". . . and so") == "… and so"
    assert bt.fixed_rules("“Wait—” she said") == "“Wait…” she said"
    assert bt.fixed_rules("[sic] stays") == "[sic] stays"


def test_prep_items_picks_only_sentences_that_need_it():
    recs = _paras("No digits here. In 1936 it rained. Mr. Lee came.", "",
                  "Plain words only. Nothing else.", "See e.g. this one. And the VIII rule.")
    # SENT splits after "Mr." (the Mao reading's rule): the title is a sentence of its own, which is why apply_edits
    # never adds a period after a written-out title
    assert bt.prep_items(recs) == {"1.1": "In 1936 it rained.", "1.2": "Mr.",
                                   "4.0": "See e.g. this one.", "4.1": "And the VIII rule."}


def test_apply_edits_rules():
    recs = _paras("On July 13, 1936 we left. We had 12 bags and 12 boxes.",
                  "They saw Mr. Lee. They bought pens, ink, etc.",
                  "It was 1950s music. Room 7 was cold.",
                  "", "Back in 1999 again.")
    edits = [
        {"id": "1.0", "find": "July 13, 1936", "say": "July thirteenth, nineteen thirty-six"},
        {"id": "1.1", "find": "12", "say": "twelve"},                       # every occurrence
        {"id": "1.1", "find": "12 bags", "say": "twelve bags"},             # overlaps the edit before
        {"id": "2.0", "find": "Mr.", "say": "Mister"},     # "They saw Mr." (SENT splits there): no period added
        {"id": "2.2", "find": "etc.", "say": "et cetera"},                  # sentence end: period kept
        {"id": "3.0", "find": "195", "say": "one ninety-five"},             # not a whole token: inside 1950s
        {"id": "3.0", "find": "1960s", "say": "nineteen-sixties"},          # not found
        {"id": "3.1", "find": "7", "say": "7 seven"},                       # say has digits
        {"id": "3.1", "find": "cold", "say": "chilly"},                     # nothing to write out
        {"id": "9.9", "find": "x", "say": "y"},                             # unknown id: ignored
        "not a dict",
    ]
    manual = [{"id": "5.0", "find": "1999", "say": "nineteen ninety-nine"}]
    out, check = bt.apply_edits(recs, edits, manual=manual)
    texts = [r["text"] for r in out]
    assert texts[1] == "On July thirteenth, nineteen thirty-six we left. We had twelve bags and twelve boxes."
    assert texts[2] == "They saw Mister Lee. They bought pens, ink, et cetera."
    assert texts[3] == "It was one ninety-five0s music. Room 7 was cold."   # the fallback substring match
    assert texts[4] == "" and out[4]["kind"] == "break"
    assert texts[5] == "Back in nineteen ninety-nine again."
    assert [r["plain"] for r in out] == [r["text"] for r in recs]
    assert out[0] == dict(recs[0], plain=recs[0]["text"])
    assert check["used"] == 6 and check["total"] == 10
    assert check["ok"] is False and check["left"] == ["c1 3.0: It was one ninety-five0s music.",
                                                     "c1 3.1: Room 7 was cold."]
    lines = "\n".join(check["lines"])
    assert "(overlaps another edit)" in lines and "(not found)" in lines
    assert "(say has other characters)" in lines and "(find has nothing to write out)" in lines
    assert "man  c1 5.0: '1999' -> 'nineteen ninety-nine'" in check["lines"]


def test_apply_edits_ok_and_brackets():
    recs = _paras("He wrote [1923] and left. The U.S.")
    edits = [{"id": "1.0", "find": "[1923]", "say": "nineteen twenty-three"},
             {"id": "1.1", "find": "U.S.", "say": "U S"}]
    out, check = bt.apply_edits(recs, edits)
    assert out[1]["text"] == "He wrote [nineteen twenty-three] and left. The U S."
    assert check["ok"] is True and check["left"] == [] and check["used"] == 2


class FakeClient:
    """chat.complete(model, messages) with scripted answers; records every prompt."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts = []
        self.chat = SimpleNamespace(complete=self._complete)

    def _complete(self, model, messages):
        self.prompts.append(messages[0]["content"])
        a = self.answers.pop(0) if self.answers else '{"edits": []}'
        if isinstance(a, Exception):
            raise a
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=a))])


def test_prep_prompt_names_the_book():
    p = bt.prep_prompt({"1.0": "In 1936 {braces} stay."}, book=("A Title", "An Author"))
    assert p.startswith('You prepare the text of the book "A Title" by An Author for a text-to-speech voice.')
    assert p.endswith("1.0\tIn 1936 {braces} stay.\n")
    assert '{"edits": [ ... ]}' in p
    assert bt.prep_prompt({}).startswith("You prepare the text of a book for")


def test_request_edits_batches_and_retries():
    items = {f"{n}.0": f"Line {n}." for n in range(46)}
    c = FakeClient(['Sure: {"edits": [{"id": "0.0", "find": "0", "say": "zero"}]} done', '{"edits": []}'])
    assert bt.request_edits(c, "m", items) == [{"id": "0.0", "find": "0", "say": "zero"}]
    assert len(c.prompts) == 2
    assert "44.0\tLine 44." in c.prompts[0] and "45.0" not in c.prompts[0] and "45.0\tLine 45." in c.prompts[1]

    c = FakeClient(["no json at all", RuntimeError("cli failed"), '{"edits": [{"id": "1.0"}]}'])
    assert bt.request_edits(c, "m", {"1.0": "In 1936."}) == [{"id": "1.0"}]
    assert len(c.prompts) == 3

    c = FakeClient(["garbled", '{"edits": "nope"}', "{broken"])
    with pytest.raises(RuntimeError, match="batch 0"):
        bt.request_edits(c, "m", {"1.0": "In 1936."})

    c = FakeClient([])
    assert bt.request_edits(c, "m", {}) == [] and c.prompts == []


def test_prepare_chapter_writes_and_reuses(tmp_path):
    bt.write_jsonl(tmp_path / "plain" / "c1.jsonl", _paras("In 1936 it rained.", "No numbers."))
    c = FakeClient(['{"edits": [{"id": "1.0", "find": "1936", "say": "nineteen thirty-six"}]}'])
    check = bt.prepare_chapter(c, "model-x", tmp_path, "c1", book=("T", "A"))
    assert check["ok"] and len(c.prompts) == 1
    d = json.loads((tmp_path / "edits" / "c1.json").read_text())
    assert d == {"chapter": "c1", "model": "model-x", "items": {"1.0": "In 1936 it rained."},
                 "edits": [{"id": "1.0", "find": "1936", "say": "nineteen thirty-six"}]}
    prepared = bt.read_jsonl(tmp_path / "prepared" / "c1.jsonl")
    assert prepared[1]["text"] == "In nineteen thirty-six it rained."
    assert prepared[1]["plain"] == "In 1936 it rained."
    report = (tmp_path / "prep-check" / "c1.txt").read_text().splitlines()
    assert report[0] == "RESULT: OK  edits used 1 of 1; sentences still with digits: 0"
    assert not list(tmp_path.rglob("*.tmp"))

    c2 = FakeClient([AssertionError("must not be called")])
    assert bt.prepare_chapter(c2, "model-x", tmp_path, "c1")["ok"] and c2.prompts == []

    # the text changed: the cached edits no longer fit and are asked again
    bt.write_jsonl(tmp_path / "plain" / "c1.jsonl", _paras("In 1937 it rained."))
    c3 = FakeClient(['{"edits": []}'])
    check = bt.prepare_chapter(c3, "model-x", tmp_path, "c1")
    assert len(c3.prompts) == 1 and check["ok"] is False
    assert (tmp_path / "prep-check" / "c1.txt").read_text().startswith("RESULT: FAIL")


def test_prepare_chapter_without_items_makes_no_call(tmp_path):
    bt.write_jsonl(tmp_path / "plain" / "c2.jsonl", _paras("Only words.", "", "More words."))
    c = FakeClient([AssertionError("must not be called")])
    check = bt.prepare_chapter(c, "m", tmp_path, "c2")
    assert check["ok"] and c.prompts == []
    assert json.loads((tmp_path / "edits" / "c2.json").read_text())["edits"] == []


def test_jsonl_roundtrip(tmp_path):
    recs = [{"ch": "c", "n": 0, "kind": "para", "text": "“Ünïcode” — ok"}]
    bt.write_jsonl(tmp_path / "x" / "a.jsonl", recs)
    assert "“Ünïcode”" in (tmp_path / "x" / "a.jsonl").read_text(encoding="utf-8")
    assert bt.read_jsonl(tmp_path / "x" / "a.jsonl") == recs


# ---------------------------------------------------------------------------------------------------------------
# segments


def test_pieces_and_chapter_segments():
    sent = "This is a placeholder sentence of some length for the test. "
    long = (sent * 120).strip()                                  # about 7,300 characters
    parts = bt.pieces(long)
    assert len(parts) == 3 and all(len(p) <= bt.SEGMENT_MAX_CHARS for p in parts)
    assert " ".join(parts) == long
    assert bt.pieces("Short.") == ["Short."]
    assert bt.pieces("x" * 3500) == ["x" * 3500]                 # one sentence over the limit stays whole

    recs = [{"ch": "c3", "n": 0, "kind": "head", "text": "Chapter Three.", "plain": "Chapter Three."},
            {"ch": "c3", "n": 1, "kind": "para", "text": long, "plain": long},
            {"ch": "c3", "n": 2, "kind": "break", "text": "", "plain": ""},
            {"ch": "c3", "n": 3, "kind": "block", "text": "  ", "plain": "  "},
            {"ch": "c3", "n": 4, "kind": "block", "text": "A block.", "plain": "A block."}]
    segs = bt.chapter_segments(recs)
    assert [s["id"] for s in segs] == ["c3-000-0", "c3-001-0", "c3-001-1", "c3-001-2", "c3-004-0"]
    assert segs[2] == {"id": "c3-001-1", "ch": "c3", "n": 1, "seg": 1, "kind": "para", "text": parts[1]}
    assert segs[-1]["kind"] == "block"
