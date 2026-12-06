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
   source). With `--whisper` it also transcribes the chapter (mlx-whisper,
   large-v3-turbo), and it measures pitch, loudness and speed 3 s either side of
   every line break.
3. `report.py` applies the rules and writes `report.html` (clips + pictures)
   and `confirm.md` (one checkbox per suspect).

## The rules, and why they are strict

Measured on chapter 3 of a Gemini reading (2026-12-06), the syllable that
should be stressed is the longest one 77 % of the time, the highest 65 %, the
loudest 62 %: in running speech many words carry little stress, and Italian
pitch peaks often fall just after the stressed syllable. Flagging every
disagreement would flag a third of all words. So a word is a suspect only if:

- another syllable's vowel is at least 35 % longer than the expected one, **and**
  at least 1.5 semitones higher or 2 dB louder, **and** not clearly weaker
  (more than 1 st / 1 dB) on the other cue;
- the word-final syllable is never the "winner" (it is lengthened before
  pauses and its end is not measurable); this keeps the common Italian TTS
  error, a swap between the third- and second-last syllable;
- vowels that run straight into another vowel (*pa-e-se*) are skipped: the
  aligner cannot place that boundary;
- pitch values more than 6 semitones outside the voice's usual range are
  treated as tracker errors.

A word that is a suspect in at least half of at least 3 readings is listed as
systematic and ranked first. Joins are compared with the chapter's ordinary
line breaks (robust z-score, |z| ≥ 3.5 on pitch, loudness, speed or pause).

## Setup (Mac)

    brew install espeak-ng ffmpeg
    cd tools/prosody
    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python torch torchaudio praat-parselmouth mlx-whisper matplotlib numpy soundfile pytest
    .venv/bin/python -m pytest -q tests

The first run downloads the MMS_FA model (1.2 GB, torch hub cache) and the
Whisper model (about 1.6 GB, Hugging Face cache).

## Use

    .venv/bin/python lexicon.py raw-wiktextract-data.jsonl.gz lexicon-it.json
    .venv/bin/python check.py measure WORK/ch003 --lexicon lexicon-it.json --out m/ch003.json --whisper
    .venv/bin/python report.py m/ch*.json --audio-root WORK --out REPORT_DIR --title "Book: check"

`WORK` is a book-daily `work/` folder (or a copy of its `chNNN/*.xhtml`,
`*.smil`, `batches.json` and `audio.mp3`). A 35-minute chapter takes about a
minute to align on an M3 and a few minutes with Whisper.
