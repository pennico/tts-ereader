#!/usr/bin/env python3
"""Nightly polish of a read-along that grows night by night (C406, owner
2026-12-08/09). Runs in the server container around book-daily.sh:

    nightly.py reread   before the night's reading (needs the Gemini key):
                        re-read the lines the last check queued, at most
                        --per-chapter per chapter and --per-night in all;
                        the requests go into the quota ledger, so they
                        come out of the night's budget.
    nightly.py check    after the night's build is published (no key):
                        measure chapters whose audio changed (check.py,
                        at most --measure-per-night), keep the better take
                        of last night's re-reads, add pronunciation hints
                        for words read wrong in most of their readings
                        that still come in unread chapters, drop auto
                        hints that did not help, queue the next re-reads.
                        Last line: "SUMMARY: ..." for the owner's alert.
    nightly.py status   exit 0 when the polish is finished (nothing queued,
                        nothing to judge, every chapter checked), 3 while
                        not: the job stays on after the book is read.

State in --state (JSON). Moved-aside takes in <work>/replaced-takes/.
Runs with the tts-ereader venv; check.py/report.py run with --prosody-py.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(1, str(HERE))

ACCENT = {"a": "à", "e": "è", "i": "ì", "o": "ò", "u": "ù"}
VOWELS = "aeiou"
SYSTEMATIC_MEAN = -1.0      # same rule as report.SYSTEMATIC
MIN_READINGS_AFTER = 2      # readings of a hinted word before it is judged
AUTO_TAG = "# auto C406"


# ------------------------------------------------------------------ helpers

def log(msg):
    print(msg, flush=True)


def today():
    return dt.date.today().isoformat()


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"queue": [], "queued_chapters": [], "compare": {}, "hints": {}}


def save_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def completed(work: Path) -> list[int]:
    out = []
    for d in sorted(work.glob("ch[0-9][0-9][0-9]")):
        f = d / "chapter.json"
        if f.is_file():
            out.append(int(json.loads(f.read_text())["idx"]))
    return out


def model_for(a, idx: int) -> str:
    """The TTS model a chapter was read with (--model-from: 'N:model,...')."""
    m = a.model
    for part in (a.model_before or "").split(","):
        if ":" in part:
            n, name = part.split(":", 1)
            if idx < int(n):
                return name
    return m


class _NoRequests:
    def __init__(self, model):
        self.model = model
        self.request_count = 0

    async def synthesize(self, *_a, **_k):
        raise RuntimeError("not cached")

    async def synthesize_multi(self, *_a, **_k):
        raise RuntimeError("not cached")


def seg_files(a, idx: int):
    """(segments, cached WAV per line) of a finished chapter, no requests."""
    import gemini_readaloud as g
    args = argparse.Namespace(
        epub=a.epub, slice=None, slice_offset=0, max_chars=4000, model_llm=a.model_llm,
        prepare_mode="prepared", reprepare=False, single=a.voice, cast=False,
        narrator="Kore", voice_m="Rami", voice_f="Leda", pace=0, model=model_for(a, idx))
    work = Path(a.work_dir)
    with contextlib.redirect_stdout(io.StringIO()):
        segs = g.prepare_chapter(None, args, idx, work)
        eng = _NoRequests(args.model)
        cache = work / "gemini_segments" / args.model.replace(".", "_")
        batches = g.chapter_batches(eng, segs, 1, 2000, work / f"ch{idx:03d}", cache,
                                    segs.para_ends)
        files = []
        asyncio.run(g._synth_chapter_lines(eng, args, segs, batches, "x", segs.para_ends,
                                           cache, files))
    return segs, files


def take_of(files, line: int) -> list[Path]:
    """Every cache file of the take that holds `line`."""
    from shared.take_polish import group_takes
    for idx in group_takes(files):
        if line in idx:
            return [Path(files[i]) for i in idx]
    return []


def run_tts(a, idx: int, extra: list[str]) -> int:
    cmd = [sys.executable, str(REPO / "gemini_readaloud.py"), "--epub", a.epub,
           "--chapter", str(idx), "--single", a.voice, "--model", model_for(a, idx),
           "--prepare-mode", "prepared", "--model-llm", a.model_llm,
           "--batch-chars", "400", "--growing", "--work-dir", a.work_dir,
           "--output", a.output, "--quota-ledger", a.ledger] + extra
    with open(a.log, "a") as fh:
        return subprocess.run(cmd, cwd=REPO, stdout=fh, stderr=subprocess.STDOUT).returncode


def requests_left(a) -> int:
    from shared.quota_ledger import day_totals
    try:
        spent = day_totals(a.ledger, model=a.model)["requests"]
    except Exception:
        spent = 0
    return max(0, a.budget - spent)


def restore(moved: list[dict]):
    """Put moved-aside takes back (the re-bought ones go aside instead)."""
    for m in moved:
        src, dst = Path(m["from"]), Path(m["to"])
        if dst.exists():
            if src.exists():
                src.replace(dst.with_name(dst.name + ".rejected"))
            dst.replace(src)


# ------------------------------------------------------------------ reread

def cmd_reread(a) -> int:
    state = load_state(Path(a.state))
    queue = state.get("queue", [])
    if not queue:
        log("reread: queue empty")
        return 0
    left = requests_left(a)
    by_ch: dict[int, list] = {}
    for item in queue:
        by_ch.setdefault(item["ch"], []).append(item)
    done_items, spent = [], 0
    for idx in sorted(by_ch, reverse=True):          # newest chapter first
        if str(idx) in state["compare"]:
            continue                                  # last re-read not judged yet
        items = by_ch[idx][:a.per_chapter]
        segs, files = seg_files(a, idx)
        takes, picked = [], []
        for it in items:
            t = take_of(files, it["line"])
            if t and t not in takes:
                if spent + len(takes) + 1 > min(a.per_night, left):
                    break
                takes.append(t)
            picked.append(it)
        if not takes:
            break
        dest = Path(a.work_dir) / "replaced-takes" / today() / f"ch{idx:03d}"
        dest.mkdir(parents=True, exist_ok=True)
        moved = []
        for t in takes:
            for f in t:
                to = dest / f.name
                f.replace(to)
                moved.append({"from": str(f), "to": str(to)})
        log(f"reread ch{idx:03d}: {len(picked)} line(s), {len(takes)} take(s)")
        rc = run_tts(a, idx, ["--max-requests", str(len(takes))])
        ch_dir = Path(a.work_dir) / f"ch{idx:03d}"
        if rc != 0 or any(not Path(m["from"]).exists() for m in moved):
            log(f"reread ch{idx:03d}: failed (rc {rc}); old takes restored")
            restore(moved)
            shutil.rmtree(ch_dir / "partial", ignore_errors=True)
            run_tts(a, idx, ["--cache-only"])
            for it in picked:                 # a line that fails twice leaves the queue
                it["tries"] = it.get("tries", 0) + 1
                if it["tries"] >= 2:
                    done_items.append(it)
            break
        spent += len(takes)
        state["compare"][str(idx)] = {"date": today(), "moved": moved,
                                      "lines": [{"line": it["line"], "kind": it["kind"],
                                                 "score": it["score"], "w": it.get("w")}
                                                for it in picked]}
        done_items += picked
        if spent >= min(a.per_night, left):
            break
    state["queue"] = [q for q in queue if q not in done_items]
    save_state(Path(a.state), state)
    log(f"reread: {spent} request(s), {len(done_items)} line(s)")
    return 0


# ------------------------------------------------------------------ check

def measure_json(a, idx: int) -> Path:
    return Path(a.measure_dir) / f"ch{idx:03d}.json"


def needs_measure(a, idx: int) -> bool:
    mj = measure_json(a, idx)
    mp3 = Path(a.work_dir) / f"ch{idx:03d}" / "audio.mp3"
    return not mj.exists() or mj.stat().st_mtime < mp3.stat().st_mtime


def run_measure(a, idx: int) -> bool:
    ch = Path(a.work_dir) / f"ch{idx:03d}"
    with open(a.log, "a") as fh:
        rc = subprocess.run([a.prosody_py, str(HERE / "check.py"), "measure", str(ch),
                             "--lexicon", a.lexicon, "--out", str(measure_json(a, idx)),
                             "--whisper"], cwd=HERE, stdout=fh, stderr=subprocess.STDOUT).returncode
    return rc == 0


def run_report(a, chapters: list[int]) -> dict:
    out = Path(a.report_dir)
    js = out / "suspects.json"
    paths = [str(measure_json(a, i)) for i in chapters if measure_json(a, i).exists()]
    if not paths:
        return {"chapters": {}, "systematic": [], "per_word": {}}
    with open(a.log, "a") as fh:
        subprocess.run([a.prosody_py, str(HERE / "report.py"), *paths, "--audio-root", a.work_dir,
                        "--out", str(out), "--json", str(js), "--max-per-chapter", "10",
                        "--title", "Nightly check", "--no-media", "--no-lines"], cwd=HERE, stdout=fh,
                       stderr=subprocess.STDOUT, check=True)
    return json.loads(js.read_text(encoding="utf-8"))


def spoken_form(word: str, lex: dict) -> str | None:
    """Stress-marked spelling from the lexicon (procedere -> procèdere), or
    None when the word has two stresses, is unknown or is stressed last."""
    pats = lex.get(word)
    if not pats or len({p[1] for p in pats}) != 1:
        return None
    sylls, k = pats[0]
    if len(sylls) < 2 or k == len(sylls) - 1:
        return None
    syl = sylls[k]
    pos = [i for i, c in enumerate(syl) if c in VOWELS]
    if not pos:
        return None
    v = pos[0]
    # a glide i/u before another vowel (chie, gua, cuo) does not carry the stress
    if len(pos) > 1 and syl[v] in "iu" and pos[1] == v + 1:
        v = pos[1]
    syl = syl[:v] + ACCENT[syl[v]] + syl[v + 1:]
    out = "".join(sylls[:k]) + syl + "".join(sylls[k + 1:])
    return out if re.sub("[àèìòù]", lambda m: "aeiou"["àèìòù".index(m.group(0))], out) == word else None


def unread_words(a, last_done: int) -> set[str]:
    from poc_reader import extract_epub_chapter
    words = set()
    for idx in range(last_done + 1, a.last_ch + 1):
        text = extract_epub_chapter(a.epub, idx)
        words |= {w.lower() for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", text)}
    return words


def hint_file(a) -> Path:
    return Path(a.work_dir) / "pronunciation.tsv"


def read_hints(a) -> list[str]:
    p = hint_file(a)
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def hinted_words(lines) -> set[str]:
    return {ln.split("\t", 1)[0].strip().lower() for ln in lines
            if "\t" in ln.split("#", 1)[0]}


def update_hints(a, state, rep, last_done, lex) -> tuple[list, list]:
    """Add hints for systematic words still to come; drop auto hints that
    did not help. Returns (added, dropped)."""
    lines = read_hints(a)
    have = hinted_words(lines)
    added, dropped = [], []
    # judge auto hints on the readings made after they went in
    per_ch_word = {}
    for ch, sus in rep.get("chapters", {}).items():
        for s in sus:
            if s.get("kind") == "S":
                per_ch_word.setdefault(s["w"].lower(), []).append((int(ch[2:]), s["score"]))
    for w, info in list(state["hints"].items()):
        if info.get("status") != "active" or not info.get("auto"):
            continue
        later = [sc for c, sc in per_ch_word.get(w, []) if c >= info["from_ch"]]
        if len(later) >= MIN_READINGS_AFTER:   # still a suspect in 2+ later readings
            lines = [ln for ln in lines if ln.split("\t", 1)[0].strip().lower() != w]
            info["status"] = "dropped"
            info["dropped"] = today()
            dropped.append(w)
    todo = unread_words(a, last_done)
    for w in rep.get("systematic", []):
        w = w.lower()
        if w in have or w in state["hints"] or w not in todo:
            continue
        form = spoken_form(w, lex)
        if not form:
            continue
        mean = sum(rep["per_word"].get(w, [0])) / max(1, len(rep["per_word"].get(w, [])))
        lines.append(f"{w}\t{form}\t{AUTO_TAG} {today()}: mean {mean:.1f} over "
                     f"{len(rep['per_word'].get(w, []))} readings")
        # a half-read next chapter was partly read without the hint: judge from the one after
        half = (Path(a.work_dir) / f"ch{last_done + 1:03d}" / "partial").is_dir()
        state["hints"][w] = {"auto": True, "status": "active", "added": today(),
                             "from_ch": last_done + 1 + int(half), "form": form}
        added.append(form)
    if added or dropped:
        tmp = hint_file(a).with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        from shared.pronunciation import load_hints
        load_hints(tmp)                                # never leave a broken file
        tmp.replace(hint_file(a))
    return added, dropped


def judge_rereads(a, state, rep) -> tuple[int, int]:
    """Keep the re-read take unless the line now checks worse; returns
    (kept, restored)."""
    kept = restored = 0
    for ch_s, info in list(state["compare"].items()):
        idx = int(ch_s)
        if needs_measure(a, idx):
            continue                                   # not measured since the re-read
        now = {(s["line"], s["kind"]): s["score"]
               for s in rep.get("chapters", {}).get(f"ch{idx:03d}", [])}
        worse = [x for x in info["lines"] if now.get((x["line"], x["kind"]), -99) > x["score"]]
        if worse:
            restore(info["moved"])
            run_tts(a, idx, ["--cache-only"])
            restored += 1
        else:
            kept += 1
        info["judged"] = today()
        info["result"] = "restored" if worse else "kept"
        state.setdefault("history", []).append({"ch": idx, **info})
        del state["compare"][ch_s]
    return kept, restored


MIN_WORD_SCORE = 5.0    # word differences below this are mostly Whisper's slips


def strong(s: dict) -> bool:
    """A suspect worth a request: a stress error the dictionary backs (not
    espeak's guess) or a word sounding off in most readings, or a clear
    text/audio difference."""
    if s.get("kind") == "S":
        return bool(s.get("systematic")) or s.get("src") in ("wiktionary", "accent")
    return s.get("kind") == "W" and s.get("score", 0) >= MIN_WORD_SCORE


def queue_rereads(a, state, rep, fresh: list[int]) -> int:
    n = 0
    for idx in fresh:
        if idx in state["queued_chapters"] or model_for(a, idx) != a.model:
            continue                     # older model: its own quota, not the 90
        sus = [s for s in rep.get("chapters", {}).get(f"ch{idx:03d}", []) if strong(s)]
        sus.sort(key=lambda s: (not s.get("systematic"), -s.get("score", 0)))
        for s in sus[:a.per_chapter]:
            state["queue"].append({"ch": idx, "line": s["line"], "kind": s["kind"],
                                   "score": s.get("score", 0), "w": s.get("w") or s.get("text")})
            n += 1
        state["queued_chapters"].append(idx)
    return n


def cmd_check(a) -> int:
    state = load_state(Path(a.state))
    done = completed(Path(a.work_dir))
    if not done:
        log("SUMMARY: nothing read yet")
        return 0
    Path(a.measure_dir).mkdir(parents=True, exist_ok=True)
    # re-read chapters first, then the newest
    order = sorted(done, key=lambda i: (str(i) not in state["compare"], -i))
    fresh = []
    for idx in order:
        if len(fresh) >= a.measure_per_night:
            break
        if needs_measure(a, idx):
            log(f"check: measuring ch{idx:03d}")
            if run_measure(a, idx):
                fresh.append(idx)
    rep = run_report(a, done)
    kept, restored = judge_rereads(a, state, rep)
    lex = json.loads(Path(a.lexicon).read_text(encoding="utf-8"))
    added, dropped = update_hints(a, state, rep, max(done), lex)
    queued = queue_rereads(a, state, rep, [i for i in fresh if str(i) not in state["compare"]])
    save_state(Path(a.state), state)
    unmeasured = sum(1 for i in done if needs_measure(a, i))
    parts = [f"checked {len(fresh)} chapter(s)" + (f", {unmeasured} to go" if unmeasured else "")]
    if kept or restored:
        parts.append(f"re-reads kept {kept}, undone {restored}")
    if queued:
        parts.append(f"{queued} line(s) queued for re-reading")
    if added:
        parts.append("new hints " + ", ".join(added))
    if dropped:
        parts.append("hints dropped " + ", ".join(dropped))
    log("SUMMARY: " + "; ".join(parts))
    return 0


def cmd_status(a) -> int:
    """Is the polish finished? Exit 0 = done, 3 = pending (run.sh keeps the
    job after the book is read until this says done)."""
    state = load_state(Path(a.state))
    done = completed(Path(a.work_dir))
    queued = len(state.get("queue", []))
    judge = len(state.get("compare", {}))
    stale = sum(1 for i in done if needs_measure(a, i))
    if queued or judge or stale:
        log(f"POLISH PENDING: {queued} line(s) to re-read, {judge} chapter(s) to judge, "
            f"{stale} chapter(s) to check")
        return 3
    log("POLISH DONE")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=["reread", "check", "status"])
    ap.add_argument("--epub", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--output", required=True, help="the growing EPUB")
    ap.add_argument("--model", default="gemini-3.8-flash-tts")
    ap.add_argument("--model-before", default="",
                    help="older chapters on another model: 'N:model' = chapters below N")
    ap.add_argument("--model-llm", default="claude-sonnet-5-5")
    ap.add_argument("--voice", default="Rami")
    ap.add_argument("--last-ch", type=int, required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--measure-dir", required=True)
    ap.add_argument("--report-dir", required=True)
    ap.add_argument("--lexicon", required=True)
    ap.add_argument("--prosody-py", default=os.environ.get("PROSODY_PY", "python3"))
    ap.add_argument("--ledger", default=str(REPO / "out" / "quota_ledger.json"))
    ap.add_argument("--budget", type=int, default=90)
    ap.add_argument("--per-chapter", type=int, default=5)
    ap.add_argument("--per-night", type=int, default=15)
    ap.add_argument("--measure-per-night", type=int, default=3)
    ap.add_argument("--log", default="/dev/null")
    a = ap.parse_args(argv)
    # check.py/report.py run in this folder: hand them absolute paths
    for k in ("epub", "work_dir", "output", "state", "measure_dir", "report_dir", "lexicon",
              "ledger", "log"):
        if getattr(a, k) != "/dev/null":
            setattr(a, k, str(Path(getattr(a, k)).resolve()))
    return {"reread": cmd_reread, "check": cmd_check, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
