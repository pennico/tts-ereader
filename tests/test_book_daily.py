"""book-daily.sh configuration tests.

The scheduled job calls `bash book-daily.sh` with no arguments, so the
defaults must stay exactly what the running book uses (its work dir is
the segment cache of every chapter read so far). Other books come in
through a positional EPUB argument or environment variables. DRY_RUN=1
prints the resolved configuration and exits before any synthesis.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "book-daily.sh"

KNOBS = (
    "EPUB", "BOOK", "APPROACH", "FIRST_CH", "LAST_CH", "TTS_MODEL",
    "TTS_VOICE", "DAILY_BUDGET", "MIN_USEFUL", "BATCH_CHARS", "WORK_DIR",
    "OUT_EPUB", "LEDGER", "BOOK_DAILY_LOG", "ENGINE", "DAILY_CHARS",
    "MONTHLY_CHARS", "MIN_USEFUL_CHARS", "FALLBACK_VOICE", "PREP_LLM",
    # generic names the script must ignore
    "MODEL", "VOICE", "WORK", "OUT", "LOG",
)

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(*args: str, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if k not in KNOBS}
    base.update(env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=base, capture_output=True,
        text=True, timeout=20, check=False,
    )


def _config(*args: str, **env: str) -> dict:
    r = _run(*args, DRY_RUN="1", **env)
    assert r.returncode == 0, r.stderr
    return dict(line.split("=", 1) for line in r.stdout.splitlines())


def test_defaults_are_the_running_book():
    cfg = _config()
    assert cfg["EPUB"] == "out/archive/saramago.epub"
    assert cfg["APPROACH"] == "prepared"
    assert cfg["FIRST_CH"] == "3"
    assert cfg["LAST_CH"] == "21"
    assert cfg["MODEL"] == "gemini-3.8-flash-lite-tts"
    assert cfg["VOICE"] == "Rami"
    assert cfg["DAILY_BUDGET"] == "90"
    assert cfg["WORK"] == "out/readings/prepared-gemini38/work"
    assert cfg["OUT"] == "out/readings/prepared-gemini38/readalong-saramago-full.epub"
    assert cfg["LOG"] == "out/book-daily.log"


def test_scheduled_command_keeps_legacy_paths():
    # The exact shape the daily cron line runs: APPROACH=prepared, no args.
    cfg = _config(APPROACH="prepared")
    assert cfg["WORK"] == "out/readings/prepared-gemini38/work"


def test_positional_epub_gets_its_own_dirs():
    cfg = _config("books/other.epub", LAST_CH="9")
    assert cfg["EPUB"] == "books/other.epub"
    assert cfg["BOOK"] == "other"
    assert cfg["FIRST_CH"] == "0"
    assert cfg["LAST_CH"] == "9"
    assert cfg["WORK"] == "out/readings/other/prepared-gemini38/work"
    assert cfg["OUT"] == "out/readings/other/prepared-gemini38/readalong-other-full.epub"


def test_env_epub_and_overrides():
    cfg = _config(
        EPUB="books/x.epub", BOOK="mybook", FIRST_CH="2", LAST_CH="5",
        TTS_MODEL="gemini-3.8-flash-tts", TTS_VOICE="Kore", APPROACH="loyal",
    )
    assert cfg["EPUB"] == "books/x.epub"
    assert cfg["WORK"] == "out/readings/mybook/loyal-gemini38/work"
    assert cfg["MODEL"] == "gemini-3.8-flash-tts"
    assert cfg["VOICE"] == "Kore"
    assert (cfg["FIRST_CH"], cfg["LAST_CH"]) == ("2", "5")


def test_positional_argument_wins_over_env():
    cfg = _config("books/arg.epub", EPUB="books/env.epub", LAST_CH="1")
    assert cfg["EPUB"] == "books/arg.epub"


def test_generic_env_names_are_ignored():
    cfg = _config(MODEL="evil", OUT="/tmp/evil.epub", LOG="/tmp/evil.log", WORK="/tmp/w")
    assert cfg["MODEL"] == "gemini-3.8-flash-lite-tts"
    assert cfg["OUT"].startswith("out/readings/")
    assert cfg["LOG"] == "out/book-daily.log"
    assert cfg["WORK"] == "out/readings/prepared-gemini38/work"


def test_other_book_requires_last_chapter():
    r = _run("books/other.epub", DRY_RUN="1")
    assert r.returncode == 2
    assert "LAST_CH is required" in r.stderr


def test_prep_llm_defaults_to_claude_and_is_overridable():
    assert _config()["PREP_LLM"] == "claude-sonnet-5-5"
    assert _config(PREP_LLM="mistral-large-latest")["PREP_LLM"] == \
        "mistral-large-latest"


def _fake_repo(tmp_path, engine_rc):
    """A copy of book-daily.sh next to a stub engine that exits rc."""
    shutil.copy(SCRIPT, tmp_path / "book-daily.sh")
    (tmp_path / "gemini_readaloud.py").write_text(
        "# --batch-chars --prepare-mode\n"
        "import sys\n"
        f"sys.exit({engine_rc})\n")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "__init__.py").write_text("")
    (tmp_path / "shared" / "quota_ledger.py").write_text(
        "def day_totals(ledger, model=None):\n    return {'requests': 0}\n")
    (tmp_path / "book.epub").write_bytes(b"")
    return tmp_path / "book-daily.sh"


@pytest.mark.parametrize("rc,want", [(75, 0), (76, 76), (1, 1)])
def test_engine_exit_codes(tmp_path, rc, want):
    # 75 = budget stop, a good day; 76 = credits used up: the day's
    # reading is packaged, then exit 76 so the runner shares the build
    # and tells the owner to top up; anything else fails.
    script = _fake_repo(tmp_path, rc)
    base = {k: v for k, v in os.environ.items() if k not in KNOBS}
    base.update(EPUB="book.epub", LAST_CH="2", BOOK_DAILY_LOG="daily.log")
    r = subprocess.run(["bash", str(script)], env=base, capture_output=True,
                       text=True, timeout=20, check=False)
    assert r.returncode == want, r.stdout + r.stderr
    if rc == 76:
        assert "growing EPUB" in r.stdout
        assert r.stdout.strip().splitlines()[-1].startswith("CREDITS DEPLETED")


# ── ENGINE=mistral: an English book read by Mistral ────────────────────────


def test_default_engine_is_gemini():
    assert _config()["ENGINE"] == "gemini"
    assert "DAILY_CHARS" not in _config()


def test_mistral_config():
    cfg = _config(ENGINE="mistral", EPUB="books/mao.epub", FIRST_CH="5", LAST_CH="42")
    assert cfg["MODEL"] == "voxtral-mini-tts-3-1"
    assert cfg["VOICE"] == "howard"
    assert cfg["FALLBACK_VOICE"] == "Rami"
    assert cfg["WORK"] == "out/readings/mao/mistral-howard/work"
    assert cfg["OUT"] == "out/readings/mao/mistral-howard/readalong-mao-full.epub"
    assert (cfg["DAILY_CHARS"], cfg["MONTHLY_CHARS"]) == ("100000", "2058000")
    assert (cfg["FIRST_CH"], cfg["LAST_CH"]) == ("5", "42")


def test_mistral_voice_and_caps_are_options():
    cfg = _config(ENGINE="mistral", EPUB="b.epub", LAST_CH="3", TTS_VOICE="david",
                  DAILY_CHARS="50000", MONTHLY_CHARS="900000")
    assert cfg["VOICE"] == "david"
    assert cfg["WORK"] == "out/readings/b/mistral-david/work"
    assert (cfg["DAILY_CHARS"], cfg["MONTHLY_CHARS"]) == ("50000", "900000")


def test_mistral_needs_a_book_and_last_chapter():
    r = _run(ENGINE="mistral", DRY_RUN="1")
    assert r.returncode == 2 and "needs the book" in r.stderr
    r = _run("b.epub", ENGINE="mistral", DRY_RUN="1")
    assert r.returncode == 2 and "LAST_CH is required" in r.stderr


def test_unknown_engine_refused():
    r = _run(ENGINE="edge", DRY_RUN="1")
    assert r.returncode == 2 and "ENGINE must be" in r.stderr


def _fake_mistral_repo(tmp_path, night_rc=0, complete=False, day=0, month=0, why="", corrupt=False):
    """book-daily.sh next to a stub book_readalong.py (records its argv;
    the night prints `why` to the log) and a stub quota ledger with the
    given billed characters (corrupt: it raises, like an unreadable
    ledger)."""
    shutil.copy(SCRIPT, tmp_path / "book-daily.sh")
    (tmp_path / "book_readalong.py").write_text(
        "import sys\n"
        "open('calls.txt', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1] == 'status':\n"
        f"    print('BOOK COMPLETE: all' if {complete!r} else 'chapters complete: 1 of 3')\n"
        "    sys.exit(0)\n"
        f"print({why!r})\n"
        "print('chapters complete: 2 of 3')\n"
        f"sys.exit({night_rc})\n")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "__init__.py").write_text("")
    (tmp_path / "shared" / "quota_ledger.py").write_text(
        "def char_totals(ledger, model=None, date=None, month=None, model_prefix=None):\n"
        f"    if {corrupt!r}: raise ValueError('not a readable quota ledger')\n"
        "    assert model is None and model_prefix == 'voxtral', 'caps count every Voxtral model'\n"
        f"    return {{'requests': 0, 'chars': {month} if month else {day}}}\n")
    (tmp_path / "book.epub").write_bytes(b"")
    return tmp_path / "book-daily.sh"


def _run_mistral(script, **env):
    base = {k: v for k, v in os.environ.items() if k not in KNOBS}
    base.update(ENGINE="mistral", EPUB="book.epub", LAST_CH="2", BOOK_DAILY_LOG="daily.log", **env)
    return subprocess.run(["bash", str(script)], env=base, capture_output=True, text=True,
                          timeout=20, check=False, cwd=script.parent)


def test_mistral_night_gets_what_is_left_of_both_caps(tmp_path):
    script = _fake_mistral_repo(tmp_path, day=30000, month=2008000)
    r = _run_mistral(script)
    assert r.returncode == 0, r.stdout + r.stderr
    night = (tmp_path / "calls.txt").read_text().splitlines()[-1]
    assert night.startswith("night ")
    # the month has 50,000 left of 2,058,000, the night 70,000: the smaller wins
    assert "--max-billed-chars 50000" in night
    assert "--monthly-chars 2058000" in night
    assert "--voice howard" in night and "--model voxtral-mini-tts-3-1" in night
    assert "--fallback-voice Rami" in night
    assert "read-along EPUB" in r.stdout


def test_mistral_nightly_cap_below_the_month(tmp_path):
    script = _fake_mistral_repo(tmp_path, day=40000, month=500000)
    r = _run_mistral(script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--max-billed-chars 60000" in (tmp_path / "calls.txt").read_text()


def test_mistral_month_spent_reads_nothing(tmp_path):
    script = _fake_mistral_repo(tmp_path, day=0, month=2056000)
    r = _run_mistral(script)
    assert r.returncode == 0
    assert "character cap already spent" in r.stdout
    assert "night" not in (tmp_path / "calls.txt").read_text()


def test_mistral_cap_spent_reads_nothing(tmp_path):
    script = _fake_mistral_repo(tmp_path, day=99000)
    r = _run_mistral(script)
    assert r.returncode == 0
    assert "character cap already spent" in r.stdout
    assert "night" not in (tmp_path / "calls.txt").read_text()


def test_mistral_book_complete(tmp_path):
    script = _fake_mistral_repo(tmp_path, complete=True)
    r = _run_mistral(script)
    assert r.returncode == 0
    assert r.stdout.startswith("BOOK COMPLETE")
    assert "night" not in (tmp_path / "calls.txt").read_text()


@pytest.mark.parametrize("rc,want", [(75, 0), (76, 76), (1, 1)])
def test_mistral_exit_codes(tmp_path, rc, want):
    script = _fake_mistral_repo(tmp_path, night_rc=rc)
    r = _run_mistral(script)
    assert r.returncode == want, r.stdout + r.stderr
    if rc == 76:
        assert "read-along EPUB" in r.stdout
        assert r.stdout.strip().splitlines()[-1].startswith("CREDITS DEPLETED")


def test_mistral_credits_message_names_the_provider(tmp_path):
    script = _fake_mistral_repo(tmp_path, night_rc=76,
                                why="CREDITS DEPLETED: Gemini, the fallback voice (resumable after a top-up, exit 76)")
    r = _run_mistral(script)
    assert r.returncode == 76
    assert "top up the Gemini credits" in r.stdout.strip().splitlines()[-1]
    (tmp_path / "m").mkdir()
    script = _fake_mistral_repo(tmp_path / "m", night_rc=76, why="CREDITS DEPLETED: Mistral (exit 76)")
    r = _run_mistral(script)
    assert "top up the Mistral credits" in r.stdout.strip().splitlines()[-1]


def test_mistral_unreadable_ledger_stops_the_night(tmp_path):
    script = _fake_mistral_repo(tmp_path, corrupt=True)
    r = _run_mistral(script)
    assert r.returncode == 1
    assert "cannot be read" in r.stderr
    assert "night" not in (tmp_path / "calls.txt").read_text()


def test_mistral_one_night_at_a_time(tmp_path):
    script = _fake_mistral_repo(tmp_path)
    (tmp_path / "out").mkdir()
    lock = tmp_path / "out" / "quota_ledger.json.mistral-night.lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "5"])
    try:
        import time
        for _ in range(50):
            if lock.exists():
                break
            time.sleep(0.05)
        time.sleep(0.2)
        r = _run_mistral(script)
    finally:
        holder.kill()
        holder.wait()
    assert r.returncode == 1 and "still running" in r.stderr
    assert not (tmp_path / "calls.txt").exists()   # nothing ran, not even status


def test_mistral_caps_must_be_numbers(tmp_path):
    script = _fake_mistral_repo(tmp_path)
    r = _run_mistral(script, DAILY_CHARS="lots")
    assert r.returncode == 2 and "DAILY_CHARS must be a whole number" in r.stderr
