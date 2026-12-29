#!/bin/bash
# Daily growing-book reading (owner decision, 2026-10-09): one Gemini
# quota window per day, the next unread chapter with the 400-char
# method, appended to the single growing EPUB — old reads are never
# re-synthesized (segment cache), one output file for the whole book.
#
# Trigger: run it by hand or from cron, once a day just after the Gemini
# quota reset (README, "Scheduling"); the scheduler is yours (e.g. a
# cron line that also publishes the new build).
#
# Usage:
#   bash book-daily.sh                      # the configured default book
#   bash book-daily.sh path/to/book.epub    # another book (or EPUB=...)
#   DRY_RUN=1 bash book-daily.sh            # print the resolved config, exit
#   ENGINE=mistral EPUB=book.epub FIRST_CH=5 LAST_CH=40 bash book-daily.sh
#                                           # an English book read by Mistral
# Every knob is an environment variable with the current default:
#   ENGINE, EPUB, BOOK, APPROACH, FIRST_CH, LAST_CH, TTS_MODEL, TTS_VOICE,
#   DAILY_BUDGET, MIN_USEFUL, BATCH_CHARS, WORK_DIR, OUT_EPUB, LEDGER,
#   DAILY_CHARS, MONTHLY_CHARS, MIN_USEFUL_CHARS, FALLBACK_VOICE,
#   BOOK_DAILY_LOG (generic names are prefixed so a stray MODEL/OUT/LOG
#   in the caller's environment cannot redirect the job). A positional EPUB
#   argument wins over $EPUB. BOOK (the output name) defaults to the EPUB's
#   file name without `.epub`. Each book gets its own work dir and output
#   file, so two books never share a segment cache. FIRST_CH/LAST_CH are
#   spine indices (`python3 gemini_readaloud.py --epub X --list-chapters`).
#
# Exit codes: 0 = a successful day (chapter(s) read, budget spent, or
# book complete); non-zero = a real failure (cron mails it /
# check the log). Gemini's resumable quota abort (exit 75 from the engine)
# is a SUCCESS here: the budget did its job for today.
# Exit 76 (2026-12-03): the Gemini prepaid credits are used up (HTTP
# 402). The day's reading is still packaged (with the half-read chapter,
# like a budget stop), then the script exits 76 so the caller can share
# the build AND tell the owner to top up; the next run resumes.
#
# ENGINE=mistral: book_readalong.py reads the next chapters of an
# English book with Mistral (voice Howard; a sentence the
# guardrail blocks is read by Gemini Rami) and builds the read-along
# inside the book's own EPUB. The cap is in billed CHARACTERS, not
# requests: DAILY_CHARS a night and MONTHLY_CHARS a calendar month, both
# counted in the quota ledger; the night gets whatever is left of both.
# Same exit codes: 75 = cap reached (a good night), 76 = Mistral credits
# used up (the night's chapters are built first), BOOK COMPLETE once
# every chapter is read. Only complete chapters are narrated in the build.
set -u
cd "$(dirname "$0")"

ENGINE=${ENGINE:-gemini}
case "$ENGINE" in
  gemini|mistral) ;;
  *) echo "ENGINE must be gemini or mistral (got $ENGINE)" >&2; exit 2 ;;
esac

# APPROACH (owner decision, 2026-10-09): prepared = LLM repunctuation
# (best for normal books); loyal = the author's text verbatim,
# footnotes out, one request per paragraph/segment (box method, best
# quality for authors whose rhythm IS the work, e.g. Saramago).
APPROACH=${APPROACH:-prepared}
if [ "$ENGINE" = mistral ]; then
  # book_readalong.py has one preparation: written-out numbers, dates and
  # abbreviations, no respellings (as in the Mao reading).
  APPROACH=prepared
fi
# The default book is an earlier daily read, kept for the record: a run
# with no arguments reads it. Its defaults below (chapters 3-21, legacy
# work dir) apply only to it; other books come with EPUB=... (or $1).
DEFAULT_EPUB=out/archive/saramago.epub
EPUB=${1:-${EPUB:-$DEFAULT_EPUB}}
BOOK=${BOOK:-$(basename "$EPUB" .epub)}
if [ "$ENGINE" = mistral ]; then
  if [ "$EPUB" = "$DEFAULT_EPUB" ]; then
    echo "ENGINE=mistral needs the book: EPUB=... (or a positional argument)" >&2
    exit 2
  fi
  VOICE=${TTS_VOICE:-howard}
  READ_DIR=out/readings/$BOOK/mistral-$VOICE
  FIRST_CH=${FIRST_CH:-0}
  if [ -z "${LAST_CH:-}" ]; then
    echo "LAST_CH is required for a non-default book (last spine index to read;" >&2
    echo "see: python3 book_readalong.py list-chapters --epub \"$EPUB\")" >&2
    exit 2
  fi
elif [ "$EPUB" = "$DEFAULT_EPUB" ] && [ "$BOOK" = saramago ]; then
  # Legacy layout of the running book: keep it, its work dir is the
  # segment cache of every chapter read so far.
  READ_DIR=out/readings/$APPROACH-gemini38
  FIRST_CH=${FIRST_CH:-3}    # spine: 0-2 front matter, 3 = book chapter 1
  LAST_CH=${LAST_CH:-21}     # ch6 split 2026-10-14 (virtual ch6 + ch6-2) shifted the rest +1
else
  READ_DIR=out/readings/$BOOK/$APPROACH-gemini38
  FIRST_CH=${FIRST_CH:-0}
  if [ -z "${LAST_CH:-}" ]; then
    echo "LAST_CH is required for a non-default book (last spine index to read;" >&2
    echo "see: python3 gemini_readaloud.py --epub \"$EPUB\" --list-chapters)" >&2
    exit 2
  fi
fi
WORK=${WORK_DIR:-$READ_DIR/work}
OUT=${OUT_EPUB:-$READ_DIR/readalong-$BOOK-full.epub}
if [ "$ENGINE" = mistral ]; then
  MODEL=${TTS_MODEL:-voxtral-mini-tts-3-1}   # never -2603 / -latest (deprecated 2027-02-28)
else
  MODEL=${TTS_MODEL:-gemini-3.8-flash-lite-tts}
  VOICE=${TTS_VOICE:-Rami}
fi
# Text-preparation LLM for APPROACH=prepared (2026-10-17: Claude via the
# Claude Code CLI on the subscription; Mistral's monthly limit was hit).
# A Mistral model name (e.g. mistral-large-latest) switches back.
PREP_LLM=${PREP_LLM:-claude-sonnet-5-5}
BATCH_CHARS=${BATCH_CHARS:-400}     # the 400-char method: near-zero recitation blocks
DAILY_BUDGET=${DAILY_BUDGET:-90}    # of the observed 100/day; margin kept for ad-hoc tests
MIN_USEFUL=${MIN_USEFUL:-5}         # below this, not worth starting a chapter today
LEDGER=${LEDGER:-out/quota_ledger.json}
LOG=${BOOK_DAILY_LOG:-out/book-daily.log}
# Mistral caps: MONTHLY_CHARS = 95 % of Mistral's estimated monthly limit
# (Mao: The Real Story billed 1,625,034 characters, about 75 % of it).
# DAILY_CHARS stays below it: about 1.3 USD a night at the list price
# (13 USD per million characters).
DAILY_CHARS=${DAILY_CHARS:-100000}
MONTHLY_CHARS=${MONTHLY_CHARS:-2058000}
MIN_USEFUL_CHARS=${MIN_USEFUL_CHARS:-5000}   # below this, not worth starting tonight
FALLBACK_VOICE=${FALLBACK_VOICE:-Rami}       # Gemini voice for guardrail-blocked sentences

if [ -n "${DRY_RUN:-}" ]; then
  vars="ENGINE EPUB BOOK APPROACH MODEL VOICE PREP_LLM FIRST_CH LAST_CH DAILY_BUDGET MIN_USEFUL BATCH_CHARS WORK OUT LEDGER LOG"
  [ "$ENGINE" = mistral ] && vars="$vars DAILY_CHARS MONTHLY_CHARS MIN_USEFUL_CHARS FALLBACK_VOICE"
  for v in $vars; do
    printf '%s=%s\n' "$v" "${!v}"
  done
  exit 0
fi

share_build() {
  # Share the updated EPUB: drops a flag only where a publish watcher's
  # flag folder exists next to the repo (none since 2026-11-22).
  FLAGS=../.publish-flags/tts-ereader
  if [ -d "$(dirname "$FLAGS")" ] && [ -f "$OUT" ]; then
    echo "book-daily" > "$FLAGS"
    echo "publish flag dropped: $FLAGS"
  fi
}

if [ "$ENGINE" = mistral ]; then
  for knob in DAILY_CHARS MONTHLY_CHARS MIN_USEFUL_CHARS FIRST_CH LAST_CH; do
    case "${!knob}" in
      ''|*[!0-9]*) echo "$knob must be a whole number (got '${!knob}')" >&2; exit 2 ;;
    esac
  done
  # One Mistral night at a time: a second run would get the same "left"
  # characters and spend them again.
  mkdir -p "$(dirname "$LEDGER")"
  exec 8>"$LEDGER.mistral-night.lock"
  if ! flock -n 8; then
    echo "another Mistral night is still running (lock $LEDGER.mistral-night.lock); not started" >&2
    exit 1
  fi
  status=$(python3 book_readalong.py status --work "$WORK" --model "$MODEL" --voice "$VOICE" \
             --fallback-voice "$FALLBACK_VOICE" 2>&1) || { echo "status failed: $status" >&2; exit 1; }
  if grep -q "^BOOK COMPLETE" <<<"$status"; then
    echo "BOOK COMPLETE: chapters ${FIRST_CH}-${LAST_CH} are all read."
    echo "Remove the cron line that runs this book."
    exit 0
  fi
  # Characters left tonight: the smaller of what is left of the night's
  # and of the month's cap (billed characters in the quota ledger, every
  # Voxtral model together: the caps are the account's). A ledger that
  # cannot be read stops the night (it must not count as nothing spent).
  if ! remaining=$(python3 - "$LEDGER" "$DAILY_CHARS" "$MONTHLY_CHARS" <<'PY'
import sys, time
sys.path.insert(0, ".")
from shared.quota_ledger import char_totals
ledger, daily, monthly = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
day = char_totals(ledger, model_prefix="voxtral")["chars"]
month = char_totals(ledger, model_prefix="voxtral", month=time.strftime("%Y-%m"))["chars"]
print(max(0, min(daily - day, monthly - month)))
PY
); then
    echo "quota ledger $LEDGER cannot be read: not reading tonight (fix or move it aside)" | tee -a "$LOG" >&2
    exit 1
  fi
  if [ "$remaining" -lt "$MIN_USEFUL_CHARS" ]; then
    echo "character cap already spent (${remaining} left tonight of ${DAILY_CHARS} a night, ${MONTHLY_CHARS} a month); nothing to do"
    exit 0
  fi
  echo "=== $(date -u '+%Y-%m-%d %H:%M UTC') $BOOK (Mistral $VOICE), $remaining characters left tonight ===" | tee -a "$LOG"
  python3 book_readalong.py night --epub "$EPUB" --work "$WORK" \
      --first-ch "$FIRST_CH" --last-ch "$LAST_CH" --model "$MODEL" --voice "$VOICE" \
      --fallback-voice "$FALLBACK_VOICE" --prep-llm "$PREP_LLM" \
      --max-billed-chars "$remaining" --monthly-chars "$MONTHLY_CHARS" \
      --quota-ledger "$LEDGER" --output "$OUT" >> "$LOG" 2>&1
  rc=$?
  # The night's own last word on why it stopped (names the provider).
  why=$(grep -E '^(STOPPED|CREDITS DEPLETED)' "$LOG" | tail -1)
  if [ "$rc" -eq 75 ]; then
    echo "cap reached (resumable); continuing tomorrow: ${why:-character cap}" | tee -a "$LOG"
  elif [ "$rc" -eq 76 ]; then
    echo "credits depleted (resumable after a top-up): ${why:-Mistral}" | tee -a "$LOG"
  elif [ "$rc" -ne 0 ]; then
    echo "night FAILED (exit $rc); see $LOG" | tee -a "$LOG"
    exit "$rc"
  fi
  grep '^chapters complete: ' "$LOG" | tail -1
  share_build
  echo "read-along EPUB: $OUT ($(date -u '+%H:%M UTC'))"
  if [ "$rc" -eq 76 ]; then
    case "$why" in
      *"CREDITS DEPLETED: Gemini"*)
        echo "CREDITS DEPLETED: top up the Gemini credits (the fallback voice); the next run resumes" ;;
      *)
        echo "CREDITS DEPLETED: top up the Mistral credits (console.mistral.ai); the next run resumes" ;;
    esac
    exit 76
  fi
  exit 0
fi

if ! grep -q -- "--batch-chars" gemini_readaloud.py 2>/dev/null; then
  echo "engine lacks the 400-char method: merge tts-ereader PR #41 first" >&2
  exit 1
fi
if ! grep -q -- "--prepare-mode" gemini_readaloud.py 2>/dev/null; then
  echo "engine lacks the loyal mode: merge the loyal-mode PR first" >&2
  exit 1
fi

# Next unread chapter: the highest completed chapter's spine index + 1
# (completed = persisted artifacts in the work dir, written only when a
# chapter's synthesis finished).
next=$(python3 - "$WORK" "$FIRST_CH" <<'PY'
import json, sys
from pathlib import Path
work, first = Path(sys.argv[1]), int(sys.argv[2])
done = sorted(int(json.loads((d / "chapter.json").read_text())["idx"])
              for d in work.glob("ch*") if (d / "chapter.json").is_file())
print(done[-1] + 1 if done else first)
PY
)
if [ "$next" -gt "$LAST_CH" ]; then
  echo "BOOK COMPLETE: chapters ${FIRST_CH}-${LAST_CH} are all read."
  echo "Remove the cron line that runs this book."
  exit 0
fi

# Requests left today from the quota ledger (0 requests are spent on
# fully cached re-runs, so the ledger tracks real spend only).
remaining=$(python3 - "$LEDGER" "$MODEL" "$DAILY_BUDGET" <<'PY'
import sys
sys.path.insert(0, ".")
from shared.quota_ledger import day_totals
ledger, model, budget = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    spent = day_totals(ledger, model=model)["requests"]
except Exception:
    spent = 0
print(max(0, budget - spent))
PY
)
if [ "$remaining" -lt "$MIN_USEFUL" ]; then
  echo "daily budget already spent (${remaining} left); nothing to do today"
  exit 0
fi

while [ "$next" -le "$LAST_CH" ] && [ "$remaining" -ge "$MIN_USEFUL" ]; do
  echo "=== $(date -u '+%Y-%m-%d %H:%M UTC') chapter $next, $remaining requests left today ===" | tee -a "$LOG"
  if [ "$APPROACH" = "loyal" ]; then
    # Loyal: one request per paragraph/segment (box method) — the
    # owner's per-paragraph quality choice; --batch-chars 0 disables
    # batching so each segment is its own request.
    BATCH_ARGS="--batch-chars 0 --daily-requests 0"
  else
    BATCH_ARGS="--batch-chars $BATCH_CHARS"
  fi
  python3 gemini_readaloud.py --epub "$EPUB" --chapter "$next" \
      --single "$VOICE" --model "$MODEL" --prepare-mode "$APPROACH" \
      --model-llm "$PREP_LLM" \
      $BATCH_ARGS --max-requests "$remaining" \
      --growing --work-dir "$WORK" --output "$OUT" >> "$LOG" 2>&1
  rc=$?
  if [ "$rc" -eq 75 ]; then
    # Budget reached mid-chapter: resumable, the growing EPUB already
    # carries everything read so far. A spent budget is a good day.
    echo "budget reached mid-chapter $next (resumable); continuing tomorrow" | tee -a "$LOG"
    break
  elif [ "$rc" -eq 76 ]; then
    # Prepaid credits used up: resumable like the budget stop (the
    # engine packaged what was read), but it needs the owner.
    echo "Gemini credits depleted mid-chapter $next (resumable after a top-up)" | tee -a "$LOG"
    credits_out=1
    break
  elif [ "$rc" -ne 0 ]; then
    echo "chapter $next FAILED (exit $rc); see $LOG" | tee -a "$LOG"
    exit "$rc"
  fi
  echo "chapter $next done" | tee -a "$LOG"
  next=$((next + 1))
  remaining=$(python3 - "$LEDGER" "$MODEL" "$DAILY_BUDGET" <<'PY'
import sys
sys.path.insert(0, ".")
from shared.quota_ledger import day_totals
ledger, model, budget = sys.argv[1], sys.argv[2], int(sys.argv[3])
try:
    spent = day_totals(ledger, model=model)["requests"]
except Exception:
    spent = 0
print(max(0, budget - spent))
PY
)
done

share_build
echo "growing EPUB: $OUT ($(date -u '+%H:%M UTC'))"
if [ -n "${credits_out:-}" ]; then
  echo "CREDITS DEPLETED: top up the Gemini prepaid credits in AI Studio (https://ai.studio/projects); the next run resumes"
  exit 76
fi
