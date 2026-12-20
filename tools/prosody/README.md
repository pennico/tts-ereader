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

The first run downloads the MMS_FA model (1.2 GB, torch hub cache) and the
Whisper model (about 1.6 GB, Hugging Face cache).

## Use

    .venv/bin/python lexicon.py raw-wiktextract-data.jsonl.gz lexicon-it.json
    .venv/bin/python check.py measure WORK/ch003 --lexicon lexicon-it.json --out m/ch003.json --whisper
    .venv/bin/python report.py m/ch*.json --audio-root WORK --out REPORT_DIR --title "Book: check"

`WORK` is a book-daily `work/` folder (or a copy of its `chNNN/*.xhtml`,
`*.smil`, `batches.json` and `audio.mp3`). A 35-minute chapter takes about a
minute to align on an M3 and a few minutes with Whisper.
