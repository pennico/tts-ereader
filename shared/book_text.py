"""Book text for a Mistral reading: extract, edit-based preparation, segments.

The Mao reading (the first English book read by Mistral, one voice, no phoneme hints, with one-off scripts: the
kit) worked from three text layers under one ``text_dir``, and this module keeps that layout so a reading started
by the kit and one started here meet the same segment cache:

- ``plain/<ch>.jsonl``: the book's own text, one record per paragraph
  ``{"ch", "n", "kind": "head"|"para"|"block"|"break", "text"}`` (``n`` = index in the file; the heading is n 0);
- ``edits/<ch>.json``: one LLM pass per chapter, only on the sentences that need it, as edits
  ``{"id": "<n>.<s>", "find", "say"}`` (``{"chapter", "model", "items", "edits"}``);
- ``prepared/<ch>.jsonl``: the plain record with ``text`` = what the voice gets and ``plain`` = the book's text, which
  the read-along shows.

Why edits and not a rewritten text: the voice reads exactly what it gets, so numbers, dates, Roman numerals and
abbreviations must be written out, but nothing else may change. Asking for ``find -> say`` pairs lets the script
apply them and prove that only the named spans changed (the rebuild check), and a sentence still holding a digit
is reported instead of read as a guess. A segment is one prepared paragraph (``chapter_segments``): the rule the
Mao reading's audio was bought with, so its takes are cache hits.
"""
from __future__ import annotations

import html.parser
import json
import os
import posixpath
import re
import zipfile
from pathlib import Path
from urllib.parse import unquote

SEGMENT_MAX_CHARS = 3000

# The sentence splitter of the kit's preparation and segmenting (prep_book.py / build_job.py): the edit ids
# "<n>.<s>" count sentences with it, so it must not change while edits files made with it are reused.
SENT = re.compile(r"(?<=[.!?…”])\s+(?=[“A-Z(\[])")
# What a sentence must contain to go to the LLM at all: digits, Roman numerals, abbreviations with periods, symbols.
NEEDS = re.compile(r"\d|\b[IVXLC]{2,}\b|\b(?:Mr|Mrs|Dr|St|Gen|Lt|Col|No|Nos|Vol|vol|Jr|Sr|Prof|Capt|vs|etc|approx|ca|pp|p)\."
                   r"|\bi\.e\.|\be\.g\.|[$%£¥&§]|\b[A-Z]\.[A-Z]\.|\b[AP]\.M\b")
# A "say" may hold words only: an edit that sneaks digits or other signs back in is refused.
SAY_OK = re.compile(r"[A-Za-z' ,\-]+\.?")
# Titles before a name: their period never ends a sentence, so writing them out must not add one.
TITLES = {"Mr", "Mrs", "Dr", "Comr", "St", "Gen", "Lt", "Col", "Capt", "Prof"}

PROMPT = """You prepare the text of {book} for a text-to-speech voice. The voice reads
exactly what it gets, so anything a speech engine may read wrongly must be written out. Do NOT rewrite, paraphrase,
translate or correct the text, and do not touch names, ordinary words or punctuation.

Return only JSON: {{"edits": [ ... ]}}. Each edit names an exact substring of one item and the words to say instead:
  {{"id": "<item id>", "find": "<exact substring of that item>", "say": "<words only: letters, spaces, hyphens, apostrophes, commas>"}}

Write out, as a careful audiobook narrator would say them in that sentence (US English):
- numbers and years ("1936" -> "nineteen thirty-six", "1,249" -> "one thousand two hundred forty-nine",
  "7.8" -> "seven point eight", "1920s" -> "nineteen-twenties", "1958–61" -> "nineteen fifty-eight to sixty-one");
- dates ("July 13, 1936" -> "July thirteenth, nineteen thirty-six"), ordinals ("21st" -> "twenty-first"),
  money ("$4.99"), percentages, times ("10:30 A.M." -> "ten thirty A M"), measures;
- Roman numerals ("Henry VIII" -> "Henry the Eighth", "Chapter IV" -> "Chapter Four", "the VII Congress"
  -> "the Seventh Congress");
- abbreviations with periods ("Mr." -> "Mister", "Dr." -> "Doctor", "No. 1" -> "Number One", "i.e." -> "that is",
  "e.g." -> "for example", "etc." -> "et cetera", "U.S." -> "U S", "A.M." -> "A M").
Make "find" as short as possible but long enough to be unique in the item and to carry the context the reading needs
(a whole date, a whole range). Leave acronyms without periods (NATO, BBC, USSR, FBI) and the pronoun "I" alone.
If nothing in an item needs a change, give no edit for it.

Items (id <TAB> text):
{items}
"""

# ---------------------------------------------------------------------------------------------------------------
# Numbers and headings

_ONES = ("Zero One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen "
         "Seventeen Eighteen Nineteen").split()
_TENS = {2: "Twenty", 3: "Thirty", 4: "Forty", 5: "Fifty", 6: "Sixty", 7: "Seventy", 8: "Eighty", 9: "Ninety"}
_ROMAN = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})")
_ROMAN_VAL = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
SMALL = {"a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into", "nor", "of", "on", "or", "over",
         "the", "to", "with"}


def number_words(n: int) -> str:
    """0-199 as a heading says it: 1 -> "One", 21 -> "Twenty-one", 117 -> "One Hundred Seventeen".

    The kit's headings wrote "Chapter Twenty-one" (only the first part capitalised); kept so the heading lines of a
    re-extracted book match the takes already bought.
    """
    if not 0 <= n <= 199:
        raise ValueError(f"number_words covers 0-199, not {n}")
    if n >= 100:
        rest = n - 100
        return "One Hundred" + (" " + number_words(rest) if rest else "")
    if n < 20:
        return _ONES[n]
    t, u = divmod(n, 10)
    return _TENS[t] + ("-" + _ONES[u].lower() if u else "")


def roman_value(s: str) -> int | None:
    """The value of an upper-case Roman numeral ("XIV" -> 14), None when s is not one."""
    if not s or not _ROMAN.fullmatch(s):
        return None
    total = 0
    for i, c in enumerate(s):
        v = _ROMAN_VAL[c]
        total += -v if i + 1 < len(s) and _ROMAN_VAL[s[i + 1]] > v else v
    return total


def title_case(s: str, keep_upper=()) -> str:
    """'THE XI’AN INCIDENT' -> 'The Xi’an Incident': for headings set in capitals.

    Small words stay lower case unless first; a word after an opening quote or bracket gets its capital; each
    hyphen part is capitalised ("COMMUNIST-STYLE" -> "Communist-Style"). Words that cannot be read as words keep
    their capitals: Roman numerals of two letters or more ("WORLD WAR II"), words without a vowel ("CCP", "BBC")
    and anything in keep_upper.
    """
    keep = {k.upper() for k in keep_upper}
    out = []
    for i, w in enumerate(s.split()):
        core = re.sub(r"^[“‘\"'(\[]+|[”’\"',.:;!?)\]]+$", "", w)
        if core and (core.upper() in keep or (len(core) > 1 and core.isupper() and (
                roman_value(core) is not None or not re.search(r"[AEIOUY]", core)))):
            out.append(w)
            continue
        low = w.lower()
        if i > 0 and core.lower() in SMALL:
            out.append(low)
            continue
        parts = low.split("-")
        w2 = "-".join(p[:1].upper() + p[1:] for p in parts)
        m = re.match(r"^([“‘\"'(\[]+)(.*)$", w2)  # capital after an opening quote
        if m:
            w2 = m.group(1) + m.group(2)[:1].upper() + m.group(2)[1:]
        out.append(w2)
    return " ".join(out)


_CHAPTER_WORD = re.compile(r"(chapter)\s+(\d+|[IVXLC]+)\.?", re.I)


def _heading_part(part: str) -> str:
    """One heading text as said: "7" / "VII" -> "Chapter Seven", "CHAPTER 7" -> "Chapter Seven", capitals
    title-cased, anything else as printed."""
    bare = part.strip().rstrip(".")
    num = int(bare) if bare.isdigit() else roman_value(bare)
    if num is not None and 0 <= num <= 199:
        return "Chapter " + number_words(num)
    m = _CHAPTER_WORD.fullmatch(bare)
    if m:
        tok = m.group(2)
        num = int(tok) if tok.isdigit() else roman_value(tok.upper())
        if num is not None and 0 <= num <= 199:
            return "Chapter " + number_words(num)
    if re.search(r"[A-Z]", part) and not re.search(r"[a-z]", part):
        return title_case(part)
    return part


def heading_line(parts) -> str:
    """The chapter's heading texts as one line: ["1", "THE FOSTER CHILD"] -> "Chapter One. The Foster Child."

    A part that already ends a sentence (”, ., ?, !) gets no extra period, so "“I Think, Therefore, I Am”" stays
    as printed.
    """
    said = [_heading_part(p) for p in parts if p.strip()]
    out = []
    for p in said:
        out.append(p if p.endswith(("”", ".", "?", "!")) else p + ".")
    return " ".join(out)


# ---------------------------------------------------------------------------------------------------------------
# EPUB reading

_XHTML_TYPES = {"application/xhtml+xml", "text/html"}


def _attr_map(tag: str) -> dict:
    out = {}
    for m in re.finditer(r'([\w:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', tag):
        out[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
    return out


def _opf_path(z: zipfile.ZipFile) -> str:
    try:
        container = z.read("META-INF/container.xml").decode("utf-8", "replace")
        m = re.search(r'full-path\s*=\s*["\']([^"\']+)["\']', container)
        if m:
            return m.group(1)
    except KeyError:
        pass
    return "content.opf"


def spine(epub_path) -> list:
    """The book's XHTML documents in reading order, for picking the chapters to read.

    Each entry: {"index", "id", "href" (path inside the zip), "chars", "first" (first 60 characters)}. The id is
    the file stem, lower case, with characters other than [a-z0-9_-] as "-" and "-2", "-3" on a clash: the kit's
    chapter names ("intro", "ch01") come out of the Mao book unchanged. The OPF is parsed with regular expressions
    (like epub_readaloud._source_opf), not an XML parser, so a hostile OPF cannot expand entities.
    """
    out, seen = [], set()
    with zipfile.ZipFile(epub_path) as z:
        opf_path = _opf_path(z)
        opf = z.read(opf_path).decode("utf-8", "replace")
        base = posixpath.dirname(opf_path)
        manifest = {}
        for tag in re.findall(r"<(?:\w+:)?item\b[^>]*>", opf):
            a = _attr_map(tag)
            if "id" in a and "href" in a:
                manifest[a["id"]] = (a["href"], a.get("media-type", ""))
        spine_m = re.search(r"<(?:\w+:)?spine\b.*?</(?:\w+:)?spine>", opf, re.S)
        refs = re.findall(r"<(?:\w+:)?itemref\b[^>]*>", spine_m.group(0) if spine_m else "")
        names = set(z.namelist())
        for tag in refs:
            idref = _attr_map(tag).get("idref")
            if idref not in manifest:
                continue
            href, mtype = manifest[idref]
            href = href.split("#", 1)[0]
            if mtype not in _XHTML_TYPES and not (not mtype and re.search(r"\.x?html?$", href, re.I)):
                continue
            path = posixpath.normpath(posixpath.join(base, unquote(href)))
            if path not in names:
                continue
            stem = posixpath.splitext(posixpath.basename(path))[0]
            ch = re.sub(r"[^a-z0-9_-]", "-", stem.lower()) or "part"
            cid, k = ch, 2
            while cid in seen:
                cid, k = f"{ch}-{k}", k + 1
            seen.add(cid)
            recs = _extract(z.read(path).decode("utf-8", "replace"), cid)
            text = " ".join(r["text"] for r in recs if r["text"])
            out.append({"index": len(out), "id": cid, "href": path, "chars": len(text), "first": text[:60]})
    return out


# Elements whose text is never read: note markers and page numbers (EPUB 3 epub:type and ARIA roles).
_SKIP_TYPES = re.compile(r"noteref|footnote|endnote|rearnote|pagebreak", re.I)
_ORNAMENT = re.compile(r"star|orna|dingbat|fleur|asterism|separator|divider|scene-?break|section-?break", re.I)
_BREAK_TEXT = re.compile(r"[\s*⁂•◆◇❖✦✧★☆∗⋆·~#]+")
_BLOCK_CLASS = ("block", "extract", "quote", "poem", "verse", "number")
_HEADS = {"h1", "h2", "h3", "h4", "h5", "h6"}


class _Para(html.parser.HTMLParser):
    """Paragraph texts of one XHTML page, in order, with the heading texts beside them.

    Generalised from the kit's extract.py: <sup> and noteref elements are dropped (note markers), <br> is a space,
    a <p> in a blockquote or list item (or with a block-like class) is a "block", an <hr>, an ornament image or a
    paragraph of stars is a "break". Heading texts (h1-h6) before the first paragraph make the heading record;
    a heading after body text is a sub-heading and stays in place as a paragraph of its own.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.recs, self.heads = [], []
        self.cur = None          # text parts of the element being collected
        self.cur_tag = None      # "p", "h2", ... or "li"/"blockquote" collecting text outside any <p>
        self.cur_cls = ""
        self.skip_tag, self.skip_depth = None, 0
        self.quote, self.li = 0, 0
        self.body_seen = False

    def handle_starttag(self, tag, attrs, selfclose=False):
        a = {k.lower(): (v or "") for k, v in attrs}
        if self.skip_tag:
            if tag == self.skip_tag and not selfclose:
                self.skip_depth += 1
            return
        etype = a.get("epub:type", "") + " " + a.get("role", "")
        if tag == "sup" or _SKIP_TYPES.search(etype):
            if not selfclose:
                self.skip_tag, self.skip_depth = tag, 1
            return
        if tag in ("blockquote", "li"):
            if tag == "blockquote":
                self.quote += 1
            else:
                self.li += 1
            if self.cur is None and not selfclose:
                self.cur, self.cur_tag, self.cur_cls = [], tag, ""
        elif tag == "p" or tag in _HEADS:
            if self.cur is not None:
                self._flush()          # text of a container (or an unclosed <p>) before this one
            self.cur, self.cur_tag, self.cur_cls = [], tag, a.get("class", "")
            if selfclose:
                self._flush()
        elif tag == "hr":
            self._flush_container()
            self.recs.append({"kind": "break", "text": ""})
        elif tag == "img":
            if _ORNAMENT.search(posixpath.basename(a.get("src", "")) + " " + a.get("alt", "") + " "
                                + a.get("class", "")):
                self._flush_container()
                self.recs.append({"kind": "break", "text": ""})
        elif tag == "br" and self.cur is not None:
            self.cur.append(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs, selfclose=True)

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if not self.skip_depth:
                    self.skip_tag = None
            return
        if tag in ("blockquote", "li"):
            if self.cur is not None and self.cur_tag == tag:
                self._flush()
            if tag == "blockquote":
                self.quote = max(0, self.quote - 1)
            else:
                self.li = max(0, self.li - 1)
        elif (tag == "p" or tag in _HEADS) and self.cur is not None and self.cur_tag == tag:
            self._flush()

    def handle_data(self, data):
        if self.cur is not None and not self.skip_tag:
            self.cur.append(data)

    def _flush_container(self):
        if self.cur is not None and self.cur_tag in ("blockquote", "li"):
            self._flush()

    def _flush(self):
        tag, cls, parts = self.cur_tag, self.cur_cls, self.cur
        self.cur, self.cur_tag, self.cur_cls = None, None, ""
        text = re.sub(r"[\u00ad\u200b\ufeff]", "", "".join(parts or ()))
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return
        if tag in _HEADS and not self.body_seen:
            self.heads.append(text)
            return
        self.body_seen = True
        if _BREAK_TEXT.fullmatch(text) and not re.search(r"\w", text):
            self.recs.append({"kind": "break", "text": ""})
            return
        classes = cls.lower().split()
        block = (tag in ("blockquote", "li") or self.quote > 0 or self.li > 0
                 or any(c.startswith(_BLOCK_CLASS) for c in classes))
        self.recs.append({"kind": "block" if block and tag not in _HEADS else "para", "text": text})


def _extract(page: str, ch_id: str) -> list:
    p = _Para()
    p.feed(page)
    p.close()
    if p.cur is not None:      # an unclosed element at the end of the page
        p._flush()
    if not any(r["text"] for r in p.recs):
        return []
    recs = ([{"kind": "head", "text": heading_line(p.heads)}] if p.heads else []) + p.recs
    # a break before any text, after the heading or right after another says nothing
    clean = []
    for r in recs:
        if r["kind"] == "break" and (not clean or clean[-1]["kind"] in ("break", "head")):
            continue
        clean.append(r)
    while clean and clean[-1]["kind"] == "break":
        clean.pop()
    return [{"ch": ch_id, "n": n, "kind": r["kind"], "text": r["text"]} for n, r in enumerate(clean)]


def extract_chapter(epub_path, href, ch_id) -> list:
    """Plain records of one spine document (href = its zip path from spine()); [] for a page with no text."""
    with zipfile.ZipFile(epub_path) as z:
        page = z.read(href).decode("utf-8", "replace")
    return _extract(page, ch_id)


# ---------------------------------------------------------------------------------------------------------------
# JSONL files


def read_jsonl(path) -> list:
    """One JSON object per non-empty line."""
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_atomic(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_jsonl(path, records) -> None:
    """Records as UTF-8 JSONL, through a .tmp file so a stopped run never leaves half a chapter."""
    _write_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))


# ---------------------------------------------------------------------------------------------------------------
# Preparation


def fixed_rules(t: str) -> str:
    """The changes made without the LLM (as in the kit): editorial brackets inside a word, spaced ellipses, an
    interrupted quote."""
    # editorial brackets inside a word: "[a]t", "[P]urpose", "Com[rade]", "St[alin]’s" -> the whole word
    t = re.sub(r"(?<=[A-Za-z])\[([A-Za-z]+)\]|\[([A-Za-z]+)\](?=[a-z])", lambda m: m.group(1) or m.group(2), t)
    # "man. . . . He" / "account . . . [the" / ". . . and" -> "man… He" / "account… [the" / "… and"
    t = re.sub(r"\s?\.(?: \.){2,3}", "…", t)
    return t.replace("—”", "…”")


def prep_items(paras) -> dict:
    """Sentences that need the LLM: id "<n>.<s>" -> text (after the fixed rules)."""
    out = {}
    for p in paras:
        if not p["text"]:
            continue
        for s, sent in enumerate(SENT.split(fixed_rules(p["text"]))):
            if NEEDS.search(sent):
                out[f"{p['n']}.{s}"] = sent
    return out


def prep_prompt(items: dict, book=None) -> str:
    """The preparation prompt for some items; book = (title, author) names the book to the LLM."""
    if book:
        title, author = book
        what = f'the book "{title}"' + (f" by {author}" if author else "")
    else:
        what = "a book"
    return PROMPT.format(book=what, items="\n".join(f"{k}\t{v}" for k, v in items.items()))


def _answer_text(resp) -> str:
    return resp.choices[0].message.content


def request_edits(client, model: str, items: dict, book=None, batch: int = 45, retries: int = 3) -> list:
    """The LLM's edits for items, in batches of `batch` ids (kit: 45 sentences keep an answer well under any
    output limit). An answer without a parseable {"edits": [...]} object is asked again; after `retries` tries
    RuntimeError names the batch. client is anything with chat.complete(model=..., messages=[...]) (Mistral SDK,
    ClaudeCLIClient)."""
    ids = list(items)
    edits = []
    for i in range(0, len(ids), batch):
        part = ids[i:i + batch]
        prompt = prep_prompt({k: items[k] for k in part}, book)
        for attempt in range(retries):
            try:
                answer = _answer_text(client.chat.complete(model=model,
                                                           messages=[{"role": "user", "content": prompt}]))
                found = json.loads(re.search(r"\{.*\}", answer or "", re.S).group(0))["edits"]
                if not isinstance(found, list):
                    raise ValueError("edits is not a list")
                edits += found
                break
            except Exception as e:
                if attempt == retries - 1:
                    raise RuntimeError(f"edits batch {i // batch} (items {part[0]}..{part[-1]}): "
                                       f"{type(e).__name__}: {str(e)[:300]}") from e
    return edits


def apply_edits(paras, edits, manual=()):
    """Apply the edits to the chapter's plain records: (prepared records, check). The kit's apply() rules.

    An edit is used only when its find is in its sentence (whole-token matches first, so "195" never hits inside
    "1950s"; every occurrence gets the reading), its say is words only, its find holds something to write out and
    it does not overlap an earlier edit. A sentence-final period in the find stays a full stop unless the find ends
    with a title ("Mr."). The check rebuilds each sentence from the spans and lists the sentences still holding a
    digit; check["ok"] is False when either fails. manual = extra edits (Claude's fixes after a check), marked.
    """
    its = prep_items(paras)
    by_id = {}
    for e in list(edits) + [dict(m, manual=True) for m in manual]:
        if isinstance(e, dict) and e.get("id") in its:
            by_id.setdefault(e["id"], []).append(e)
    lines, left, ok = [], [], True
    n_edits = n_used = 0
    out = []
    for p in paras:
        ch = p.get("ch", "")
        sents = SENT.split(fixed_rules(p["text"])) if p["text"] else []
        new_sents = []
        for s, sent in enumerate(sents):
            reps = []
            for e in by_id.get(f"{p['n']}.{s}", []):
                n_edits += 1
                find, say = str(e.get("find", "")), str(e.get("say", "")).strip()
                hits = ([m.span() for m in re.finditer(r"(?<!\w)" + re.escape(find) + r"(?!\w)", sent)] or
                        [m.span() for m in re.finditer(re.escape(find), sent)]) if find else []
                why = ("not found" if not hits else "" if SAY_OK.fullmatch(say) else "say has other characters")
                if not why and not NEEDS.search(find) and not re.search(r"\b[IVXLC]+\b|[A-Za-z]\.|[A-Za-z]–[A-Za-z]",
                                                                        find):
                    why = "find has nothing to write out"
                if why:
                    lines.append(f"skip {ch} {p['n']}.{s}: {find!r} -> {say!r} ({why})")
                    continue
                # a sentence-ending period inside the find ("the U.S.", "etc.", "10 A.M.", "1.", "No.") stays a
                # full stop; titles before a name ("Mr.", "Dr.") never end a sentence
                if (find.endswith(".") and not say.endswith(".") and hits[-1][1] == len(sent)
                        and find.rstrip(".").split()[-1] not in TITLES):
                    say += "."
                if find.startswith("[") and find.endswith("]"):
                    say = "[" + say.strip("[]") + "]"   # editor's aside
                free = [(a, b) for a, b in hits if all(b <= x or a >= y for x, y, _ in reps)]
                if not free:
                    lines.append(f"skip {ch} {p['n']}.{s}: {find!r} -> {say!r} (overlaps another edit)")
                    continue
                reps += [(a, b, say) for a, b in free]
                n_used += 1
                lines.append(f"{'man ' if e.get('manual') else 'ok  '} {ch} {p['n']}.{s}: {find!r} -> {say!r}")
            new = sent
            for a, b, r in sorted(reps, reverse=True):
                new = new[:a] + r + new[b:]
            # check: rebuilding from the spans gives the same text (only the replaced spans differ)
            pos, chk = 0, ""
            for a, b, r in sorted(reps):
                chk += sent[pos:a] + r
                pos = b
            if chk + sent[pos:] != new:
                ok = False
                lines.append(f"FAIL {ch} {p['n']}.{s}: rebuild differs")
            if re.search(r"\d", new):
                left.append(f"{ch} {p['n']}.{s}: {new}")
            new_sents.append(new)
        # sentences are re-joined with one space: the splitter only splits on whitespace runs
        out.append(dict(p, text=" ".join(new_sents), plain=p["text"]))
    check = {"ok": ok and not left, "used": n_used, "total": n_edits, "left": left, "lines": lines}
    return out, check


def check_head(check) -> str:
    """The first line of a prep-check file."""
    return (f"RESULT: {'OK' if check['ok'] else 'FAIL'}  edits used {check['used']} of {check['total']}; "
            f"sentences still with digits: {len(check['left'])}")


def prepare_chapter(client, model: str, text_dir, ch_id: str, book=None, manual=()):
    """plain/<ch>.jsonl -> edits/<ch>.json (LLM, once) -> prepared/<ch>.jsonl + prep-check/<ch>.txt; returns check.

    The edits file is reused when its items are the chapter's current items: a re-run (or a reading resumed after
    a stop) never pays for the LLM pass again, and an extraction that changed a sentence asks again. A chapter
    with no sentence to prepare gets an edits file with no edits and no call.
    """
    text_dir = Path(text_dir)
    paras = read_jsonl(text_dir / "plain" / f"{ch_id}.jsonl")
    its = prep_items(paras)
    ef = text_dir / "edits" / f"{ch_id}.json"
    edits = None
    if ef.exists():
        try:
            d = json.loads(ef.read_text(encoding="utf-8"))
            if d.get("items") == its:
                edits = d.get("edits", [])
        except ValueError:
            edits = None
    if edits is None:
        edits = request_edits(client, model, its, book=book) if its else []
        _write_atomic(ef, json.dumps({"chapter": ch_id, "model": model, "items": its, "edits": edits},
                                     ensure_ascii=False, indent=1))
    prepared, check = apply_edits(paras, edits, manual=manual)
    write_jsonl(text_dir / "prepared" / f"{ch_id}.jsonl", prepared)
    _write_atomic(text_dir / "prep-check" / f"{ch_id}.txt",
                  "\n".join([check_head(check)] + ["LEFT " + x for x in check["left"]] + check["lines"]) + "\n")
    return check


# ---------------------------------------------------------------------------------------------------------------
# Segments


def pieces(text: str, max_chars: int = SEGMENT_MAX_CHARS) -> list:
    """A paragraph as segments: whole when it fits, else cut at sentence ends into pieces of at most max_chars
    (a single sentence longer than that stays one piece)."""
    if len(text) <= max_chars:
        return [text]
    out, cur = [], ""
    for s in SENT.split(text):
        if cur and len(cur) + 1 + len(s) > max_chars:
            out.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    return out + [cur]


def chapter_segments(prepared_records) -> list:
    """The segments of one prepared chapter (the kit's build_job.py): one per paragraph in book order, breaks and
    empty texts not read; id "<ch>-<n:03d>-<seg>"."""
    out = []
    for p in prepared_records:
        if p["kind"] == "break" or not p["text"].strip():
            continue
        for i, t in enumerate(pieces(p["text"])):
            out.append({"id": f"{p['ch']}-{p['n']:03d}-{i}", "ch": p["ch"], "n": p["n"], "seg": i,
                        "kind": p["kind"], "text": t})
    return out
