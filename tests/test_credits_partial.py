"""Prepaid credits and half-read chapters (2026-12-03).

A night stopped at "402 prepayment credits are depleted" with a
traceback (exit 1): nothing was packaged, so the chapter it had just
finished and the 73 batches it read of the next one never reached the
library. Now:

- a 402 is not retried and ends the run resumably with exit 76
  (EXIT_CREDITS), packaging like the budget stop (exit 75);
- any such stop mid-chapter keeps the lines read so far as a partial
  chapter (chNNN/partial/), which --growing packages after the
  completed chapters until the chapter completes.

Mocked engines and synthetic artifacts only: no network, no spend.
"""
from __future__ import annotations

import json
import sys
import zipfile

import pytest
from test_growing_book import _fixture_epub, _run_cli, _seed_chapter
from test_request_efficiency import (
    _batch_pcm,
    _chapter_args,
    _FakeEngine,
    _speech_pcm,
    _wav,
)
from test_request_efficiency import _fixture_epub as _fixture_epub_eff

import gemini_readaloud as gr


def _credits_error():
    from app.engines.base import EngineError
    return EngineError(
        'Gemini API error 402: {\n  "error": {\n    "code": 402,\n'
        '    "message": "Your prepayment credits are depleted. Please go to '
        'AI Studio at https://ai.studio/projects to manage your project and '
        'billing.",\n    "status": "RESOURCE_EXHAUSTED"\n  }\n}')


# ── 402: not retried, its own resumable exit code ─────────────────────────


@pytest.mark.asyncio
async def test_credits_error_is_not_retried(monkeypatch):
    waits = []

    async def _sleep(s):
        waits.append(s)

    monkeypatch.setattr(gr.asyncio, "sleep", _sleep)
    calls = {"n": 0}

    async def _request():
        calls["n"] += 1
        raise _credits_error()

    with pytest.raises(gr.CreditsDepleted, match="top up"):
        await gr._request_with_quota_retries(_request)
    assert calls["n"] == 1 and waits == []


def test_credits_depleted_is_a_quota_abort_with_exit_76():
    calls = []

    async def run():
        raise gr.CreditsDepleted(gr.CREDITS_MESSAGE)

    with pytest.raises(SystemExit) as ei:
        gr.run_generation(run, on_quota=lambda: calls.append("quota"))
    assert ei.value.code == gr.EXIT_CREDITS == 76
    assert calls == ["quota"]


def test_daily_quota_still_exits_75():
    async def run():
        raise gr.QuotaExhausted("daily quota exhausted")

    with pytest.raises(SystemExit) as ei:
        gr.run_generation(run)
    assert ei.value.code == 75


# ── process_chapter keeps a partial on the abort ──────────────────────────


def _cached_prep(tmp_path, args, n):
    """Seed the prepared-text cache so process_chapter needs no LLM."""
    import hashlib
    from pathlib import Path

    from epub_readaloud import slice_text, source_metadata, strip_title_leak
    from poc_reader import extract_epub_chapter

    prepared = "\n\n".join(f"Riga numero {i} del capitolo di prova."
                           for i in range(n))
    book_title, _ = source_metadata(args.epub)
    text = strip_title_leak(
        slice_text(extract_epub_chapter(args.epub, 0), args.slice), book_title)
    fingerprint = "|".join(str(x) for x in
                          (Path(args.epub).resolve(), 0, args.slice,
                           args.max_chars, args.model_llm,
                           getattr(args, "prepare_mode", "prepared"),
                           hashlib.sha1(text.encode()).hexdigest()))
    ch_dir = tmp_path / "work" / "ch000"
    ch_dir.mkdir(parents=True)
    (ch_dir / "prepared_text.txt").write_text(prepared)
    (ch_dir / "prepared_meta.txt").write_text(fingerprint)
    return tmp_path / "work"


class _NoLLM:
    def chat(self):  # pragma: no cover - prepared text is cached
        raise AssertionError("llm_prepare must not be called")


@pytest.mark.asyncio
async def test_abort_mid_chapter_keeps_a_partial_then_completes(tmp_path):
    # 11 lines in batches of 5+5+1: the first batch is read, the second
    # hits the 402. The 5 read lines are kept as a partial chapter; the
    # chapter itself stays unfinished (the next run resumes it).
    epub = _fixture_epub_eff(tmp_path)
    args = _chapter_args(tmp_path, epub, lines_per_request=5)
    work = _cached_prep(tmp_path, args, 11)

    first = _wav(_batch_pcm([1.0] * 5))
    eng = _FakeEngine([first, _credits_error()])
    with pytest.raises(gr.CreditsDepleted):
        await gr.process_chapter(_NoLLM(), args, 0, work, eng)

    assert gr.completed_chapters(work) == []
    part = gr.partial_chapter(work, [])
    assert part is not None
    assert (part["idx"], part["lines"], part["of"]) == (0, 5, 11)
    assert part["smil"].count("<par") == 5
    assert part["xhtml"].count("<p") == 5
    assert part["duration"] > 0

    # After the top-up: the read batch comes from the cache, the rest is
    # bought, the chapter completes and its partial is gone.
    eng2 = _FakeEngine([_wav(_batch_pcm([1.0] * 5)), _wav(_speech_pcm(1.0))])
    result = await gr.process_chapter(_NoLLM(), args, 0, work, eng2)
    assert eng2.request_count == 2
    assert result["smil"].count("<par") == 11
    assert not (work / "ch000" / gr.PARTIAL_DIR).exists()
    assert [c["idx"] for c in gr.completed_chapters(work)] == [0]


@pytest.mark.asyncio
async def test_abort_before_any_line_keeps_no_partial(tmp_path):
    epub = _fixture_epub_eff(tmp_path)
    args = _chapter_args(tmp_path, epub, lines_per_request=5)
    work = _cached_prep(tmp_path, args, 11)
    eng = _FakeEngine([_credits_error()])
    with pytest.raises(gr.CreditsDepleted):
        await gr.process_chapter(_NoLLM(), args, 0, work, eng)
    assert gr.partial_chapter(work, []) is None


# ── --growing packages the partial after the completed chapters ───────────


def _seed_partial(work, ch_id, idx, lines=5, of=11):
    _seed_chapter(work, f"{ch_id}-tmp", idx)
    src = work / f"{ch_id}-tmp"
    dest = work / ch_id / gr.PARTIAL_DIR
    dest.mkdir(parents=True)
    for name in (f"{ch_id}-tmp.xhtml", f"{ch_id}-tmp.smil"):
        (dest / name.replace("-tmp", "")).write_text(
            (src / name).read_text().replace(f"{ch_id}-tmp", ch_id))
    (dest / "audio.mp3").write_bytes((src / "audio.mp3").read_bytes())
    (dest / "chapter.json").write_text(json.dumps(
        {"idx": idx, "duration": 30.0, "lines": lines, "of": of}))
    for p in src.iterdir():
        p.unlink()
    src.rmdir()


def test_partial_is_packaged_after_the_completed_chapters(tmp_path):
    epub = _fixture_epub(tmp_path)
    work = tmp_path / "work"
    _seed_chapter(work, "ch003", 3)
    _seed_chapter(work, "ch004", 4)
    _seed_partial(work, "ch005", 5)
    out = tmp_path / "book.epub"
    r = _run_cli(epub, "--package-only", "--growing",
                 "--work-dir", str(work), "--output", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "half-read" in r.stdout
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert "ch005.xhtml" in names and "audio/ch005.mp3" in names
        nav = z.read("nav.xhtml").decode()
        assert nav.count("<li>") == 3 and "Capitolo 3" in nav
    # The partial does not count as read: book-daily resumes chapter 5.
    assert [c["idx"] for c in gr.completed_chapters(work)] == [3, 4]


def test_stale_partial_is_ignored(tmp_path):
    work = tmp_path / "work"
    _seed_chapter(work, "ch003", 3)
    _seed_partial(work, "ch007", 7)  # not the chapter after ch003
    assert gr.partial_chapter(work, gr.completed_chapters(work)) is None


def test_package_only_with_just_a_partial(tmp_path):
    epub = _fixture_epub(tmp_path)
    work = tmp_path / "work"
    _seed_partial(work, "ch003", 3)
    out = tmp_path / "book.epub"
    r = _run_cli(epub, "--package-only", "--growing",
                 "--work-dir", str(work), "--output", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    with zipfile.ZipFile(out) as z:
        assert "ch003.xhtml" in z.namelist()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))
