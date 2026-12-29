# Prosody check for read-along chapters

Finds places where a finished read-along chapter probably sounds wrong, so a
person only has to listen to a short list instead of the whole book:

- **S, stress**: a word stressed on the wrong syllable (e.g. *sindàco* for *sìndaco*).
- **W, words**: text and audio disagree (a skipped, repeated or misread word).
- **J, joins**: where two TTS requests were joined, the voice jumps in pitch,
  loudness or speed more than at an ordinary line break.

It produces candidates, never verdicts: the owner listens to each clip and ticks
the real errors; only those are re-read.

## How it works

1. `lexicon.py` builds the stress lexicon from the Italian Wiktionary
   (kaikki.org extract, `raw-wiktextract-data.jsonl.gz`): its syllabification
   marks the stressed syllable (*sìn-da-co*). About 81,000 words; words with two
   readings (*àncora* / *ancóra*, *attàcchino* / *attacchìno*) keep both.
2. `check.py measure` aligns every letter of the text to the audio (torchaudio
   MMS_FA, 20 ms frames), then measures each vowel with Praat (Parselmouth):
   duration (from the vowel's first letter to the next consonant), highest
   pitch (semitones re 100 Hz) and loudest intensity (dB). Words missing from
   the lexicon get their stress from a written final accent (certain) or from
   espeak-ng on rule-based syllables (less reliable; the report names the
   source). With `--whisper` it also transcribes the chapter (Whisper
   large-v3-turbo: mlx-whisper on a Mac, faster-whisper on CPU), and it measures pitch, loudness and speed 3 s either side of
   every line break.
3. `report.py` applies the rules and writes `report.html` (clips + pictures)
   and `confirm.md` (one checkbox per suspect).

## The rules, and why they are strict

Calibrated on chapter 3 of the Gemini *Lucidità* reading (2026-12-06), where
almost every word is read right, so every flag is a potential false alarm:

- **Only neighbours compete.** The expected stressed syllable is compared with
  the syllable before and after it; the TTS error to catch is a shift by one
  (*sìndaco* → *sindàco*). Further away, secondary stress (*esplìcitaménte*)
  and the lift at the start of a phrase are normal. The word-final syllable
  never "wins": it is lengthened before pauses.
- **No pitch.** Italian sentence melody often peaks on the syllable *before*
  the stress and falls onto it (H+L*); on correct readings pitch pointed the
  wrong way so often that it is shown in the report but not counted.
- **Duration first, loudness half.** Vowel duration (letter-aligned) and peak
  loudness, each divided by its spread over the chapter, weights 1 and 0.5.
  On neighbour pairs the expected syllable wins 81 % of the time.
- **Durations only between open syllables.** Italian lengthens a stressed
  vowel only in an open syllable: before a double consonant or a cluster it
  stays short (*sa-rèb-be-ro*, *con-tég-gio*), and gn, gl(i), sc(i/e), z are
  always long (*bi-sò-gno*). Diphthongs and silent *i* (*pia*, *glie*) and a
  word-initial bare vowel (*è-ra-no*, clipped by the aligner) are skipped too.
- Vowels running straight into another vowel (*pa-e-se*) are skipped (the
  aligner cannot place that boundary), as are words the aligner found poorly.

A word is a suspect when its score is below -2.5 for every allowed stress:
about 2 words in a 35-minute chapter. A word whose mean score over at least 3
readings is below -1 is listed as well ("sounds off in most of its readings").
The lexicon can be wrong too, mostly on inflected forms: Wiktionary gives
*et-to-lì-tri* and *re-gi-strà-to-ri* where Treccani has *ettòlitri* and
*registratóri*, which is what Gemini read. So a suspect is dropped (and named
in the report) when espeak-ng puts the stress on the syllable the reading
stressed. On chapters 0-7 of *Lucidità*: 8 stress suspects in about 13,000
words tested; *decine*, *poligrafo* and *procedere* sound off in most readings.

**Words (W):** Whisper's transcript is diffed with the text. Whisper slips on
short words and double consonants, so a difference is listed only when the
letter aligner also struggled to find the written text there (score < 0.8;
< 0.5 for words of up to 3 letters), or the words really differ. Not listed,
only counted: near-spellings the aligner found cleanly, a lone *e/a/o/i*
merged into a neighbouring vowel (*sinalefe*), spelled-out initials (*pi di
emme* / PDM). The same difference again (*scheda* / "scada") is listed once
with a count; at most 10 per chapter, worst aligner score first.

**Joins (J) and lines (L):** pitch, loudness and speed 3 s either side of each
join between two TTS requests, and of each whole line, against the chapter's
other line breaks and lines (robust z ≥ 3.5, with a minimum spread because the
pipeline inserts fixed pauses). In a book where nearly every line is its own
request, ordinary line breaks already vary a lot, so L is the more useful one.

## Setup (Mac)

    brew install espeak-ng ffmpeg
    cd tools/prosody
    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python torch torchaudio praat-parselmouth mlx-whisper matplotlib numpy soundfile pytest
    .venv/bin/python -m pytest -q tests

The first run downloads the MMS_FA model (1.2 GB, torch hub cache; pinned, see
"Pinned models") and the Whisper model (about 1.6 GB, Hugging Face cache). An
earlier MMS_FA download named `model.pt` in torch hub's `checkpoints` folder is
no longer used and can be deleted. On the Mac, mlx-whisper's model is not
pinned.

## Setup (server)

Debian bookworm with its `python3` (3.11) and `python3-venv`, `espeak-ng` and
`ffmpeg` on `PATH`. The venv lives outside the repository (`VENV` below is a
folder of your choice, e.g. under a toolchain folder):

    python3 -m venv VENV
    VENV/bin/pip install --require-hashes -r tools/prosody/requirements-server.lock
    VENV/bin/python -m pytest -q tools/prosody/tests   # needs pytest: install it into a copy, not into VENV

`requirements-server.lock` holds the exact versions the server venv runs (torch
and torchaudio CPU wheels from the PyTorch CPU index, the rest from PyPI), each
with the sha256 of every wheel pip may pick for CPython 3.11 on Linux x86_64;
pip refuses any other file. Keep `VENV` to what the lock installs: the lock is
the record of what runs.

To move to newer versions, build a fresh venv from the direct dependencies in
`requirements-server.in` (the command is in that file: CPU wheels), check it,
then write the lock from it (outside the repository, as before):

    NEWVENV/bin/pip freeze --all > FREEZE.txt
    NEWVENV/bin/python -I tools/prosody/make_lock.py FREEZE.txt --out tools/prosody/requirements-server.lock

`make_lock.py` refuses a CUDA build of torch. Do not add pytest to `NEWVENV`
before locking it: everything `pip freeze --all` lists goes into the lock.

## Pinned models

| model | from | pin |
|---|---|---|
| MMS_FA aligner (torchaudio) | `dl.fbaipublicfiles.com/mms/torchaudio/ctc_alignment_mling_uroman/model.pt`, CC-BY-NC 4.0 | sha256 `20ef12963ab4924bef49ac4fc7f58ad5da2ee43b2c11bc8c853c9b90ecdbc680`, 1,262,047,414 bytes |
| Whisper large-v3-turbo (faster-whisper, server) | Hugging Face `mobiuslabsgmbh/faster-whisper-large-v3-turbo`, MIT | revision `0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf`; `model.bin` sha256 `e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da`, the small files by git blob id |

The constants are in `pins.py`, which also says where each hash came from
(MMS_FA: a download on 2026-12-29 whose size and S3 ETag matched the server's;
Meta publishes no hash). Neither model is part of this repository (the MMS_FA
licence is non-commercial); the first run fetches them:

- MMS_FA into torch hub's `checkpoints` folder (`TORCH_HOME`), as
  `mms-fa-<first 12 hash digits>.pt`;
- Whisper into the Hugging Face cache (`HF_HUB_CACHE`, else `HF_HOME/hub`,
  else `~/.cache/huggingface/hub`), at the pinned revision.

Every run checks the files before loading them and refuses one with another
hash (delete it to fetch the pinned file again). The aligner checkpoint is
unpickled with `weights_only=True`, so even a file that got past the check
cannot run code. Once the Whisper files are in the cache, `check.py` sets
`HF_HUB_OFFLINE=1` itself and loads the snapshot folder directly;
`HF_HUB_DISABLE_TELEMETRY=1` is always set.

**Unattended runs (a nightly runner):** fetch both models once by hand (one
`check.py measure ... --whisper` run, with `TORCH_HOME` and `HF_HOME` pointing at
cache folders the runner keeps), then set in the runner's check step

    export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1

so a missing model (Whisper or MMS_FA) stops the check with a clear error
instead of being fetched during the night. The cache folders should be writable
by the check's user only: the files are hashed and then opened again by path, so
a writer could swap one in between (`weights_only` still keeps code from running). A new pin is a deliberate change: edit `pins.py` and the table
above together.

## Use

    .venv/bin/python lexicon.py raw-wiktextract-data.jsonl.gz lexicon-it.json
    .venv/bin/python check.py measure WORK/ch003 --lexicon lexicon-it.json --out m/ch003.json --whisper
    .venv/bin/python report.py m/ch*.json --audio-root WORK --out REPORT_DIR --title "Book: check"

`WORK` is a book-daily `work/` folder (or a copy of its `chNNN/*.xhtml`,
`*.smil`, `batches.json` and `audio.mp3`). A 35-minute chapter takes about a
minute to align on an M3 and a few minutes with Whisper.

# Voice benchmark

One repeatable report per voice that says in numbers how a reading sounds, so a
new voice can be compared with the reference (the Gemini reading the owner
likes). `benchmark.py` measures, `bench_report.py` writes the pages,
`render_local.py` reads the benchmark text with a local engine.

## What is measured

A reading is cut into blocks of about one minute (whole lines). Per block:

- **Pace and pauses** (`t.*`), from `check.py measure`'s letter alignment:
  words per minute and syllables per second while speaking, pauses of at least
  0.2 s *inside* lines (between-line pauses are inserted by the pipeline, so
  they say nothing about the voice), share of commas with a pause, gap at a full
  stop, pauses where the text has no punctuation, and the aligner's confidence.
- **Stress** (`s.*`), the stress rule (S) above: how often the expected stressed
  syllable beats its neighbours, and stress suspects (per voice, with an exact
  95 % Poisson interval).
- **eGeMAPS v02 functionals** (`e.*`, 88 numbers from openSMILE): pitch level,
  range and movement, loudness, rhythm, voice quality, spectrum.
- **Naturalness** (`n.*`) on three 9 s windows per block: UTMOS22 strong,
  DNSMOS P.835 (signal, background, overall) and P.808, Distill-MOS. All are
  trained on English ratings: here they rank voices against each other and do
  not give absolute scores. DNSMOS mainly guards against noise and artefacts.
  On a long book `--naturalness-every N` scores every Nth block only (block 0
  of each chapter always), so those chapter values rest on fewer blocks; the
  output records N per chapter.

## Noise test

Every number is first checked for how much it moves on its own. For the
reference, a chapter's value is the duration-weighted mean of its blocks; the
chapter-to-chapter SD (chapters with at least 5 blocks) is how much the number
moves within one voice. Over the voices that read the benchmark text (the
reference included) a one-way ANOVA on block values gives the spread between
voices (corrected for block noise) and within a voice. A number is

- **not useful** when it moves more between the reference's chapters than
  between voices;
- **unproven** when the voices do not differ beyond block noise (p ≥ 0.001) on
  the audio there is: a longer benchmark text may settle it;
- **useful** when it tells voices apart over a whole reading;
- **useful per minute** when one minute of audio already tells them apart.

Only useful numbers enter the distances: z = (voice − reference on the same
text) / the SD that difference would have from noise alone (chapter SD plus
block noise over both block counts). An area's distance is the median |z| of
its numbers, the overall distance the median over the areas (pace, pauses,
melody, loudness, rhythm, voice quality, timbre, stress, naturalness, clarity),
so the 88 eGeMAPS numbers do not outvote the rest. Under 2 = like the
reference, 2-4 = different, over 4 = very different.

## Setup (server, CPU)

    python3 -m venv VENV
    VENV/bin/pip install -r requirements-bench.txt --extra-index-url https://download.pytorch.org/whl/cpu
    VENV/bin/pip install opensmile==2.6.0   # optional, see licence below

Model files go into a folder given as `--models-dir` (or `VOICE_BENCH_MODELS`);
`benchmark.py` checks each against its pinned sha256 before use:

| file | from | sha256 |
|---|---|---|
| `utmos22/utmos22_strong_step7459_v1.pt` | github.com/tarepan/SpeechMOS releases v1.0.0 (MIT) | `38aa51ab…e9bff` |
| `utmos22/SpeechMOS-v1.2.0.tar.gz` | github.com/tarepan/SpeechMOS archive v1.2.0 (MIT) | `bd1af5a6…03754` |
| `dnsmos/sig_bak_ovr.onnx` | microsoft/DNS-Challenge @591184a, DNSMOS/DNSMOS (MIT code, CC BY 4.0) | `269fbebd…f6edd` |
| `dnsmos/model_v8.onnx` | same folder | `9246480c…e91` |

Distill-MOS ships its weights in the wheel. Kokoro needs `kokoro-v1.0.onnx`
(`beb0d184…f0df3a`) and `voices-v1.0.bin` (`bca610b8…fbf7d`) from
kokoro-onnx's release model-files-v1.1; Pocket TTS downloads its Italian
weights from Hugging Face (set `HF_HOME`). The letter alignment uses the
prosody venv above (MMS_FA, 1.2 GB in the torch hub cache, `TORCH_HOME`;
pinned, see "Pinned models").

**openSMILE licence:** the `opensmile` package (code and bundled binary) is
under audEERING's research licence: personal, non-commercial use only, and
features extracted with it may not be used in a product. It is therefore an
optional install that you make yourself; nothing of it is in this repository.
Without it the `e.*` numbers are left out.

## Use

    # the benchmark text: the first lines of a measured book chapter
    benchmark.py lines MEASURE/ch002.json --first 37 --out lines.json
    # a local voice
    render_local.py --engine pocket --voice giovanni --model italian --lines lines.json --chapter ch002 --out V/pocket
    check.py measure V/pocket/ch002 --lexicon lexicon-it.json --out M/pocket/ch002.json     # prosody venv
    benchmark.py measure V/pocket --measure-dir M/pocket --voice pocket --out F/pocket.json
    # the reference on the same text, and on the whole book
    benchmark.py cut WORK MEASURE/ch002.json --first 37 --out V/gemini-sametext --measure-out M/gemini-sametext/ch002.json
    benchmark.py measure V/gemini-sametext --measure-dir M/gemini-sametext --voice gemini-sametext --out F/gemini-sametext.json
    benchmark.py measure WORK --measure-dir MEASURE --voice gemini-book --out F/gemini-book.json --naturalness-every 2
    # pages
    benchmark.py report F/*.json --reference gemini-book --same-text gemini-sametext \
        --voice-dir gemini-book=WORK --voice-dir gemini-sametext=V/gemini-sametext --voice-dir pocket=V/pocket \
        --description description.txt --out REPORT

`--reference-chapters` limits the reference profile to some chapters, e.g. when
part of a book was read differently (see the report's method notes).

A new voice later needs only its render, `check.py measure`, `benchmark.py
measure` and the report; the reference files are reused.
