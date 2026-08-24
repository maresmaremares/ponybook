#!/usr/bin/env python
"""LAN TTS server for MOSS-TTS-PNY.

Exposes an HTTP API so any device on the local network can request voiced lines
with a chosen speaker. Serves as the TTS backend for the Ponybook audiobook app.

Endpoints:
  GET  /health           -> {"status","model_loaded","device","sample_rate"}
  GET  /speakers         -> [{"id","name","label","language"}, ...]
  POST /tts              -> audio/wav  (or JSON base64 if format=="base64")
  GET  /tts?text=..&speaker_id=31  -> audio/wav  (browser-friendly quick test)
  GET  /                 -> tiny HTML test page

Run:
  venv/bin/python server.py --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import re
import sys
import threading
import time
import unicodedata
import wave
from pathlib import Path
from typing import Optional

# The runtime may os.execv-restart this process (to set LD_LIBRARY_PATH) using
# sys.argv. We chdir below, so argv[0] must be absolute or the re-exec can't find
# this file. Make it absolute before anything else.
sys.argv[0] = str(Path(__file__).resolve())

# --- locate the model bundle and make its modules importable -----------------
RELEASE_DIR = Path(__file__).resolve().parent / "release"
BUNDLE_DIR = RELEASE_DIR / "moss_tts_torchopt_runner_bundle"
if str(BUNDLE_DIR) not in sys.path:
    sys.path.insert(0, str(BUNDLE_DIR))
# run from the bundle dir so relative asset paths resolve
os.chdir(BUNDLE_DIR)

import base64

import numpy as np
import torch
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

# imported from the bundle (added to sys.path above)
from portable_tts_runtime import OptimizedTTSConfig, OptimizedTTSRunner  # noqa: E402

SPEAKER_CSV = BUNDLE_DIR / "speaker_id_map.csv"

# ----------------------------------------------------------------------------
# Global runner + a lock. model.generate() uses CUDA graphs and is stateful, so
# only ONE synthesis may run at a time. Requests serialize on this lock.
# ----------------------------------------------------------------------------
_runner: Optional[OptimizedTTSRunner] = None
_lock = threading.Lock()
_default_max_new_tokens = 256
# Default audio sampling temperature. Configurable (env MOSS_AUDIO_TEMPERATURE or
# --temperature); a request that doesn't set audio_temperature falls back to this.
_default_audio_temperature = float(os.environ.get("MOSS_AUDIO_TEMPERATURE", "0.85"))
# Preset hot-swap state (the web-page dropdown reloads the model in the background).
_reload_lock = threading.Lock()
_reload_state = {"busy": False, "target": None, "error": None}
PRESET_FILE = Path(__file__).resolve().parent / "preset.conf"


def load_speakers() -> list[dict]:
    speakers: list[dict] = []
    with open(SPEAKER_CSV, newline="") as f:
        for row in csv.DictReader(f):
            speakers.append(
                {
                    "id": int(row["speaker_id"]),
                    "name": row.get("display_name") or row.get("name") or "",
                    "label": row.get("label") or row.get("display_name") or "",
                    "language": "en",
                    "utterances": int(row.get("utterance_count", 0) or 0),
                }
            )
    speakers.sort(key=lambda s: s["id"])
    return speakers


SPEAKERS = load_speakers()
SPEAKER_IDS = {s["id"] for s in SPEAKERS}

# ----------------------------------------------------------------------------
# Text normalization
# ----------------------------------------------------------------------------
# The model has no phonemizer: the text string is tokenized and fed straight to
# the LM, which learned pronunciation from raw text. Two consequences this fixes:
#   1. Out-of-distribution punctuation (ellipses, em/en-dashes, asterisks, stray
#      symbols) pushes it off the rails -> screeching, or a 5-second hiss that
#      fades on a trailing "s". Mapping those to plain commas/periods stops it.
#   2. Some words it just says wrong (e.g. "beg" -> "borg"). There's no way to
#      fix that except spelling the word differently. That's the job of the
#      user-editable override dictionary in pronunciations.txt.
PROJECT_DIR = RELEASE_DIR.parent  # computed before the chdir into the bundle
PRONUNCIATION_FILE = PROJECT_DIR / "pronunciations.txt"

_SMART = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",  # single quotes
    "“": '"', "”": '"', "„": '"', "‟": '"',  # double quotes
    "–": "—", "—": "—", "―": "—", "−": "-",  # en/em/bar dashes -> pause mark, minus

    " ": " ", " ": " ", " ": " ", " ": " ",  # odd spaces
})

_ONES = ("zero one two three four five six seven eight nine ten eleven twelve "
         "thirteen fourteen fifteen sixteen seventeen eighteen nineteen").split()
_TENS = ("_ _ twenty thirty forty fifty sixty seventy eighty ninety").split()
_SCALES = ("_ thousand million billion trillion").split()


def _under_1000(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    return _ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + _under_1000(n % 100))


def _int_to_words(n: int) -> str:
    if n == 0:
        return "zero"
    if n < 0:
        return "minus " + _int_to_words(-n)
    groups = []
    while n > 0:
        n, r = divmod(n, 1000)
        groups.append(r)
    if len(groups) > len(_SCALES):
        return None  # too big to bother — leave the digits alone
    out = []
    for i in range(len(groups) - 1, -1, -1):
        if groups[i] == 0:
            continue
        out.append(_under_1000(groups[i]))
        if i > 0:
            out.append(_SCALES[i])
    return " ".join(out)


def _year_to_words(n: int) -> Optional[str]:
    """1996 -> 'nineteen ninety six', 2007 -> 'twenty oh seven', 2000 -> 'two thousand'."""
    if not (1000 <= n <= 2999):
        return None
    hi, lo = divmod(n, 100)
    if lo == 0:
        return _int_to_words(hi) + " hundred" if n % 1000 else _int_to_words(n)
    if n % 1000 < 10:  # 2007 -> twenty oh seven
        return _int_to_words(hi) + " oh " + _ONES[lo]
    return _int_to_words(hi) + " " + _under_1000(lo)


def _expand_number(m: re.Match) -> str:
    whole = m.group(0)
    # decimals: read digit-by-digit after the point
    if "." in whole:
        intpart, frac = whole.split(".", 1)
        words = _int_to_words(int(intpart)) if intpart else "zero"
        if words is None:
            return whole
        return words + " point " + " ".join(_ONES[int(d)] for d in frac)
    n = int(whole)
    if len(whole) == 4 and not whole.startswith("0"):
        y = _year_to_words(n)  # treat bare 4-digit numbers as years (common in dialogue)
        if y:
            return y
    w = _int_to_words(n)
    return w if w is not None else whole


def load_pronunciations() -> dict[str, str]:
    """Parse pronunciations.txt: `word = respelling`, one per line, # comments."""
    mapping: dict[str, str] = {}
    if not PRONUNCIATION_FILE.exists():
        return mapping
    for raw in PRONUNCIATION_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key:
            mapping[key.lower()] = val
    return mapping


# hot-reload cache: re-read the file only when it changes (so you can tune
# pronunciations live without restarting the server)
_pron_cache: tuple[float, dict[str, str], Optional[re.Pattern]] = (0.0, {}, None)


def _get_pronunciations() -> tuple[dict[str, str], Optional[re.Pattern]]:
    global _pron_cache
    try:
        mtime = PRONUNCIATION_FILE.stat().st_mtime if PRONUNCIATION_FILE.exists() else 0.0
    except OSError:
        mtime = 0.0
    if mtime != _pron_cache[0]:
        mapping = load_pronunciations()
        pattern = None
        if mapping:
            keys = sorted(mapping, key=len, reverse=True)
            pattern = re.compile(
                r"(?<!\w)(" + "|".join(re.escape(k) for k in keys) + r")(?!\w)",
                re.IGNORECASE,
            )
        _pron_cache = (mtime, mapping, pattern)
    return _pron_cache[1], _pron_cache[2]


def _apply_respellings(text: str) -> str:
    mapping, pattern = _get_pronunciations()
    if not pattern:
        return text

    def repl(m: re.Match) -> str:
        orig = m.group(0)
        sub = mapping[orig.lower()]
        # preserve a leading capital so sentence starts stay capitalized
        if orig[:1].isupper() and sub[:1].islower():
            sub = sub[:1].upper() + sub[1:]
        return sub

    return pattern.sub(repl, text)


# ----------------------------------------------------------------------------
# Auto-respell: a phonemizer IN FRONT of the model. The model reads graphemes,
# so we convert hard words to phonemes (CMU dict via `pronouncing`) and write
# the phonemes back out as spellings it reliably reads ("erosion" -> "ih roh
# zhuhn"). Applied only to words that are (a) rare enough that the show-dialogue
# finetune likely eroded them (wordfreq Zipf below MOSS_RESPELL_ZIPF) and
# (b) actually in the CMU dictionary — unknown words (pony names) are left
# alone, and pronunciations.txt overrides always win (they run first).
# ----------------------------------------------------------------------------
try:
    import pronouncing
    from wordfreq import zipf_frequency
    _RESPELL_AVAILABLE = True
except ImportError:  # optional: server still runs without the two packages
    _RESPELL_AVAILABLE = False

# Listening-test verdict: spaced-syllable respellings come out CHOPPY — the
# model reads the gaps as word boundaries. And the slurring turned out to be
# per-SPEAKER (Twilight fine, Maud/Celestia slur), so a global text rewrite is
# the wrong knob. OFF by default; kept for per-request experiments.
AUTO_RESPELL_DEFAULT = os.environ.get("MOSS_AUTO_RESPELL", "0") != "0"
# Zipf scale: ~7 = "the", ~4 = everyday word, <4 = uncommon. Words BELOW the
# threshold get respelled. Raise it to respell more aggressively.
RESPELL_ZIPF_THRESHOLD = float(os.environ.get("MOSS_RESPELL_ZIPF", "4.2"))

# Show vocabulary is rare in general English (zipf gates it in) but is exactly
# what the finetune knows best — never respell it. Speaker names + world words.
_RESPELL_SKIP: set[str] = {
    "pony", "ponies", "everypony", "anypony", "somepony", "nopony", "filly",
    "fillies", "colt", "colts", "foal", "foals", "mare", "mares", "stallion",
    "stallions", "pegasus", "pegasi", "unicorn", "unicorns", "alicorn",
    "griffon", "griffons", "equestria", "equestrian", "canterlot", "ponyville",
    "cloudsdale", "manehattan", "appleloosa", "harmony", "cutie", "wonderbolt",
    "wonderbolts", "changeling", "changelings", "timberwolf", "timberwolves",
}
for _s in SPEAKERS:
    _RESPELL_SKIP.update(re.findall(r"[a-z]+", _s["name"].lower()))

# ARPAbet -> "spell what you hear". Vowel spellings chosen to be unambiguous
# English (igh = "eye" sound, oh, ee, ...) once glued to their syllable.
_ARPA_SPELL = {
    "AA": "ah", "AE": "a", "AH": "uh", "AO": "aw", "AW": "ow", "AY": "igh",
    "EH": "eh", "ER": "er", "EY": "ay", "IH": "ih", "IY": "ee", "OW": "oh",
    "OY": "oy", "UH": "oo", "UW": "oo",
    "B": "b", "CH": "ch", "D": "d", "DH": "th", "F": "f", "G": "g", "HH": "h",
    "JH": "j", "K": "k", "L": "l", "M": "m", "N": "n", "NG": "ng", "P": "p",
    "R": "r", "S": "s", "SH": "sh", "T": "t", "TH": "th", "V": "v", "W": "w",
    "Y": "y", "Z": "z", "ZH": "zh",
}
_ARPA_VOWELS = {"AA", "AE", "AH", "AO", "AW", "AY", "EH", "ER", "EY", "IH",
                "IY", "OW", "OY", "UH", "UW"}


def _phones_to_respelling(phones: str, sep: str = " ") -> str:
    """'IH0 R OW1 ZH AH0 N' -> 'ih roh zhuhn' (syllable chunks, stress dropped).
    Each vowel takes the single consonant before it as its onset; remaining
    consonants trail the previous syllable. sep='' joins into one word — the
    listening tests showed spaced syllables come out CHOPPY, joined reads fluent."""
    toks = [p.rstrip("012") for p in phones.split()]
    if not all(t in _ARPA_SPELL for t in toks):
        return ""  # unknown phone — bail, leave the word as written
    sylls: list[list[str]] = []
    cur: list[str] = []
    for i, t in enumerate(toks):
        if t in _ARPA_VOWELS and any(x in _ARPA_VOWELS for x in cur):
            # new syllable: steal at most one preceding consonant as onset
            onset = [cur.pop()] if cur and cur[-1] not in _ARPA_VOWELS else []
            sylls.append(cur)
            cur = onset
        cur.append(t)
    sylls.append(cur)
    return sep.join("".join(_ARPA_SPELL[t] for t in s) for s in sylls if s)


_VOICELESS = {"P", "T", "K", "F", "TH", "S", "SH", "CH", "HH"}
_SIBILANT = {"S", "Z", "SH", "ZH", "CH", "JH"}
_PREFIXES = (("mis", "M IH0 S"), ("over", "OW1 V ER0"), ("out", "AW1 T"),
             ("pre", "P R IY0"), ("re", "R IY0"), ("un", "AH0 N"))


def _phones_for(word: str, depth: int = 0) -> Optional[str]:
    """CMU phones for `word`, deriving inflections (ed/s/ing/ly) and common
    prefixes from a known stem when the exact form isn't in the dictionary."""
    hits = pronouncing.phones_for_word(word)
    if hits:
        return hits[0]
    if depth >= 2 or len(word) < 5:
        return None
    if word.endswith("ing"):
        for stem in (word[:-3], word[:-3] + "e"):
            p = _phones_for(stem, depth + 1)
            if p:
                return p + " IH0 NG"
    if word.endswith("ed"):
        for stem in (word[:-1], word[:-2]):
            p = _phones_for(stem, depth + 1)
            if p:
                last = p.split()[-1].rstrip("012")
                if last in ("T", "D"):
                    return p + " IH0 D"
                return p + (" T" if last in _VOICELESS else " D")
    if word.endswith("s") and not word.endswith("ss"):
        for stem in (word[:-1], word[:-2] if word.endswith("es") else word[:-1]):
            p = _phones_for(stem, depth + 1)
            if p:
                last = p.split()[-1].rstrip("012")
                if last in _SIBILANT:
                    return p + " IH0 Z"
                return p + (" S" if last in _VOICELESS else " Z")
    if word.endswith("ly"):
        p = _phones_for(word[:-2], depth + 1)
        if p:
            return p + " L IY0"
    for pre, pre_phones in _PREFIXES:
        if word.startswith(pre):
            p = _phones_for(word[len(pre):], depth + 1)
            if p:
                return pre_phones + " " + p
    return None


def _respell_word(word: str) -> str:
    """Respelling for one lowercase word, or '' to leave it untouched."""
    if len(word) < 4 or not word.isalpha() or word in _RESPELL_SKIP:
        return ""
    if zipf_frequency(word, "en") >= RESPELL_ZIPF_THRESHOLD:
        return ""  # common enough that the model says it fine
    phones = _phones_for(word)
    if not phones:
        return ""  # not in CMU dict even via stem (names etc.) — don't guess
    return _phones_to_respelling(phones)


_respell_cache: dict[str, str] = {}
_WORD_RE = re.compile(r"(?<![\w'])[A-Za-z]{4,}(?![\w'])")


def _auto_respell(text: str) -> tuple[str, dict[str, str]]:
    """Respell rare dictionary words in `text`. Returns (new_text, {word: respelling})."""
    applied: dict[str, str] = {}
    if not _RESPELL_AVAILABLE:
        return text, applied

    def repl(m: re.Match) -> str:
        orig = m.group(0)
        key = orig.lower()
        if key in _get_pronunciations()[0]:
            return orig  # word has a pronunciations.txt entry — the user owns it
        if key not in _respell_cache:
            _respell_cache[key] = _respell_word(key)
        sub = _respell_cache[key]
        if not sub:
            return orig
        applied[key] = sub
        if orig[:1].isupper():
            sub = sub[:1].upper() + sub[1:]
        return sub

    return _WORD_RE.sub(repl, text), applied


# ----------------------------------------------------------------------------
# Verified pronunciation cache + solver.
# Measured facts this design rests on (per-speaker Whisper matrix):
#   - Mispronunciation is PER-SPEAKER (data-starved voices slur — Maud has 177
#     training clips vs Twilight's 4628) and DETERMINISTIC (0/10 clean retries).
#   - JOINED respellings fix it ("precippitation", "erosean" -> 3/3 verified),
#     but the winning spelling differs per word AND per speaker.
# So: keep a per-(word, speaker) cache of Whisper-VERIFIED respellings. Cached
# winners substitute before synthesis; risky words with no verdict yet are
# transcribed back after synthesis (faster-whisper, CPU) and failures get a
# bounded in-line search over candidate respellings. Verified winners persist
# in pronunciation_cache.json (human-editable; delete an entry to re-solve).
# ----------------------------------------------------------------------------
import difflib
import json

PRON_CACHE_FILE = PROJECT_DIR / "pronunciation_cache.json"
# OFF by default: after the LoRA fine-tune, the model's raw
# output is what plays — no hidden verification/retries/respellings. Manual
# pronunciations.txt entries still apply. Set MOSS_FIX_PRON=1 to re-enable.
FIX_PRON_DEFAULT = os.environ.get("MOSS_FIX_PRON", "0") != "0"

# Phoneme-input mode: a phoneme-finetuned checkpoint (ckpt_phon) reads ARPAbet,
# not graphemes. This g2p's the text right before synth, in the SAME format the
# finetune trained on (g2p_en tokens, word boundary = '|'). OFF by default; set
# MOSS_PHONEME_INPUT=1 ONLY when serving a phoneme checkpoint (a grapheme model
# would choke on ARPAbet). Grapheme checkpoints must leave this off.
PHONEME_INPUT_DEFAULT = os.environ.get("MOSS_PHONEME_INPUT", "0") != "0"
_g2p_obj = None
_g2p_lock = threading.Lock()


def _to_phonemes(text: str) -> str:
    """Grapheme text -> ARPAbet respell string (CMUdict-based)."""
    global _g2p_obj
    with _g2p_lock:
        if _g2p_obj is None:
            from g2p_en import G2p
            _g2p_obj = G2p()
        toks = _g2p_obj(text)
    out = []
    for t in toks:
        if t == " ":
            out.append("|")
        elif t.strip():
            out.append(t)
    return " ".join(out) or text
PRON_OK_RATIO = 0.8            # Whisper fuzzy-match ratio counted as "said it right"
PRON_TRIES_PER_LINE = int(os.environ.get("MOSS_PRON_TRIES", "3"))

# Best-of-N rescoring: the sampler is stochastic, so a word slurred
# on one take is usually clean on another AT THE SAME QUALITY — no respelling.
# When best_of_n > 1 the line is rendered N times and the take whose Whisper
# transcript best matches the intended words wins. Unlike fix_pronunciation this
# never rewrites the text: every candidate is raw model output, so "raw output
# plays" still holds — we just stop serving the unlucky reroll. OFF by default
# (N=1 == today's single-take behavior); set MOSS_BEST_OF_N=3 to enable.
BEST_OF_N_DEFAULT = int(os.environ.get("MOSS_BEST_OF_N", "1"))
BEST_OF_N_MAX = int(os.environ.get("MOSS_BEST_OF_N_MAX", "8"))

_pron_lock = threading.Lock()


def _pron_load() -> dict:
    try:
        return json.loads(PRON_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# {word: {str(speaker_id): {"use": respelling ("" = plain verified), "tried": [...]}}}
_pron: dict = _pron_load()


def _pron_save() -> None:
    tmp = PRON_CACHE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_pron, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(PRON_CACHE_FILE)


def _pron_entry(word: str, sid: int) -> dict:
    return _pron.setdefault(word, {}).setdefault(str(sid), {})


_whisper = None
_whisper_lock = threading.Lock()


def _get_whisper():
    """faster-whisper on CPU int8 — verifies words without touching the GPU."""
    global _whisper
    with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel
            _whisper = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _whisper


def _transcribed_words(wav_bytes: bytes) -> list[str]:
    segs, _ = _get_whisper().transcribe(io.BytesIO(wav_bytes), beam_size=5)
    return re.findall(r"[a-z']+", " ".join(s.text for s in segs).lower())


def _word_edits(a: list[str], b: list[str]) -> int:
    """Levenshtein distance over two word lists (for line-level WER)."""
    if not a:
        return len(b)
    prev = list(range(len(b) + 1))
    for i, wa in enumerate(a, 1):
        cur = [i]
        for j, wb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (wa != wb)))
        prev = cur
    return prev[-1]


def _line_word_error(wav_bytes: bytes, expected: str) -> float:
    """Whisper WER of a rendered line vs its intended words (0 = perfect).
    Used to rank best-of-N candidates; the small.en CPU model is plenty for
    ranking short lines and never touches the GPU."""
    exp = re.findall(r"[a-z']+", expected.lower())
    if not exp:
        return 0.0
    heard = _transcribed_words(wav_bytes)
    return _word_edits(exp, heard) / len(exp)


def _heard_ratio(target: str, heard: list[str]) -> float:
    """Best fuzzy match of `target` against heard words (and adjacent pairs,
    since slurred audio often transcribes as two fragments)."""
    cands = heard + [a + b for a, b in zip(heard, heard[1:])]
    return max((difflib.SequenceMatcher(None, target, c).ratio() for c in cands), default=0.0)


def _heard_ok(target: str, heard: list[str]) -> bool:
    # long words need a stricter bar: at 0.8, "miscommuted" passed for
    # "miscommunicated" (a whole syllable swallowed) and got wrongly cached
    thr = 0.87 if len(target) >= 10 else PRON_OK_RATIO
    return _heard_ratio(target, heard) >= thr


def _risky_words(text: str) -> list[str]:
    """Rare words worth verifying: same gate as auto-respell, minus the CMU-dict
    requirement (the solver's mutations don't need phonemes to exist)."""
    if not _RESPELL_AVAILABLE:
        return []
    seen: set[str] = set()
    out: list[str] = []
    user_map = _get_pronunciations()[0]
    for m in _WORD_RE.finditer(text):
        w = m.group(0).lower()
        if w in seen or w in _RESPELL_SKIP or w in user_map:
            continue
        seen.add(w)
        if zipf_frequency(w, "en") < RESPELL_ZIPF_THRESHOLD:
            out.append(w)
    return out[:8]


# alternate vowel spellings for extra phoneme-respelling variants
_ARPA_ALT1 = {**_ARPA_SPELL, "AY": "y", "EY": "ai", "AH": "ah", "OW": "oe"}
_ARPA_ALT2 = {**_ARPA_SPELL, "AY": "eye", "IY": "ea", "UW": "ew", "ER": "ur"}


def _pron_candidates(word: str) -> list[str]:
    """Ranked respelling candidates, best rules first — each rule produced a
    Whisper-verified winner in testing: suffix swaps (erosion->erosean),
    consonant doubling (precippitation), joined phoneme respelling (plus vowel
    alternates), silent-letter simplifications, leading-vowel swaps."""
    out: list[str] = []
    for suf, reps in (("sion", ("sean", "shun", "zhun")), ("tion", ("shun", "tayshun")),
                      ("sure", ("zher",)), ("ture", ("cher",))):
        if word.endswith(suf):
            out += [word[: -len(suf)] + r for r in reps]
    for m in re.finditer(r"(?<=[aeiou])([bdfgklmnprstz])(?=[aeiouy])", word):
        i = m.start(1)
        out.append(word[:i] + word[i] + word[i:])
    for cluster, rep in (("gn", "n"), ("mb", "m"), ("bt", "t"), ("stle", "sle")):
        if cluster in word:
            out.append(word.replace(cluster, rep))
    p = _phones_for(word)
    if p:
        for table in (None, _ARPA_ALT1, _ARPA_ALT2):
            out.append(_phones_to_respelling(p, sep="") if table is None
                       else _phones_to_respelling_with(p, table))
    if word[0] in "aeiou":
        out.append({"a": "uh", "e": "i", "i": "ee", "o": "oh", "u": "oo"}[word[0]] + word[1:])
    seen: set[str] = set()
    res: list[str] = []
    for c in out:
        if c and c != word and c not in seen:
            seen.add(c)
            res.append(c)
    return res[:14]


def _phones_to_respelling_with(phones: str, table: dict[str, str]) -> str:
    toks = [p.rstrip("012") for p in phones.split()]
    if not all(t in table for t in toks):
        return ""
    return "".join(table[t] for t in toks)


def _sub_word(text: str, word: str, repl: str) -> str:
    """Whole-word, case-preserving substitution of one word."""
    def r(m: re.Match) -> str:
        s = repl
        if m.group(0)[:1].isupper() and s[:1].islower():
            s = s[:1].upper() + s[1:]
        return s
    return re.sub(rf"(?<![\w']){re.escape(word)}(?![\w'])", r, text, flags=re.IGNORECASE)


def normalize_text(text: str, expand_numbers: bool = True, auto_respell: bool = True) -> str:
    """Make text easier for the model to pronounce. Punctuation/symbol cleanup is
    always applied; word respellings come from pronunciations.txt, then rare
    words are auto-respelled from their CMU-dict phonemes (auto_respell)."""
    if not text:
        return text
    t = unicodedata.normalize("NFKC", text)
    t = t.translate(_SMART)

    # ALL-CAPS words (shouting / emphasis) make the model screech or drag out
    # the vowels. Fold them to a normal Titlecase word so it reads them plainly:
    #   "STOP" -> "Stop", "DON'T" -> "Don't", "WHAT" -> "What".
    # 1-letter words ("I", "A") don't match; acronyms get Titlecased too, which
    # the model pronounces far more reliably than a string of capitals.
    t = re.sub(r"\b[A-Z][A-Z']*[A-Z]\b", lambda m: m.group(0).capitalize(), t)

    # Quote marks around words/speech aren't spoken — strip them. Keep apostrophes
    # INSIDE a word (contractions: don't, o'clock, y'all) which the model needs;
    # only drop apostrophes at a word edge (i.e. used as quotes: 'allowed').
    t = t.replace('"', " ")
    t = re.sub(r"(?<![A-Za-z])'|'(?![A-Za-z])", "", t)

    t = _apply_respellings(t)                       # user overrides (beg -> behg, etc.)
    if auto_respell:
        t, _ = _auto_respell(t)                     # rare words -> phonetic respelling

    t = t.replace("…", "...")                  # unicode ellipsis -> dots
    t = re.sub(r"(?<=\w)-(?=\w)", " ", t)           # hard-to-pronounce -> hard to pronounce
    t = re.sub(r"\s*-{2,}\s*", "—", t)              # -- pause dash -> pause mark
    t = re.sub(r"\s+-\s+", "—", t)                  # spaced hyphen pause -> pause mark

    if expand_numbers:
        t = re.sub(r"\$\s?(\d[\d,]*)", lambda m: _int_to_words(int(m.group(1).replace(",", ""))) + " dollars", t)
        t = t.replace(",", "\0")                    # protect existing commas from the digit-group strip
        t = re.sub(r"(?<=\d)\0(?=\d{3}\b)", "", t)  # 1,000 -> 1000 (drop thousands separators)
        t = t.replace("\0", ",")
        t = re.sub(r"\d+\.\d+|\d+", _expand_number, t)

    t = t.replace("&", " and ").replace("%", " percent ").replace("@", " at ")
    t = t.replace("°", " degrees ").replace("+", " plus ").replace("=", " equals ")

    # strip symbols the model never saw cleanly (asterisks/markdown/brackets/etc.)
    t = re.sub(r"[\(\)\[\]\{\}]", ", ", t)          # parentheticals -> comma pauses
    t = re.sub(r"[*_~`#^|<>\\/]", " ", t)           # stray markup/symbols -> space

    # ellipses: drop leading, soften trailing to a period, internal -> pause mark
    t = re.sub(r"^\s*\.{2,}\s*", "", t)
    t = re.sub(r"\s*\.{2,}\s*$", ". ", t)
    t = re.sub(r"\s*\.{2,}\s*", "—", t)

    # pause marks (—): the model never saw them, so they are NOT sent to it —
    # the /tts endpoint splits the text here and inserts real silence between
    # the pieces. Tidy them: collapse runs, drop at the edges (trailing -> .)
    t = re.sub(r"(\s*—\s*)+", "—", t)
    t = re.sub(r"^—", "", t)
    t = re.sub(r"—(?=[.!?,;:])", "", t)
    t = re.sub(r"—\s*$", ".", t)

    # collapse runaway terminal punctuation: "?!?!" / "!!!" -> one mark
    t = re.sub(r"[!?]{2,}", lambda m: "?" if "?" in m.group(0) else "!", t)

    t = re.sub(r"\s+([,.!?;:])", r"\1", t)          # no space before punctuation
    t = re.sub(r"([,;:])(?=\S)", r"\1 ", t)          # one space after a comma
    t = re.sub(r",\s*(?=[,.!?;:])", "", t)           # drop comma stacked on other punct
    t = re.sub(r"[ \t]+", " ", t).strip()            # collapse whitespace

    if t and t[-1] not in ".!?,;:\"'":               # ensure it ends on a sentence mark
        t += "."
    return t


# ----------------------------------------------------------------------------
# Emotion / energy control (MOSS-TTS-PNY style_feature_dim=2 checkpoint).
# The model takes an emotion class id (0-11) plus an energy scalar in [0,1]. The
# client writes a leading tag like "[happy:0.8]" (or just "[happy]") on each
# line; we parse it here, map the name -> id, clamp energy, and strip the tag
# before synthesis. Keeping this server-side means the name->id map is one place
# and the emotion logic is shared by every client.
# ----------------------------------------------------------------------------
EMOTION_IDS = {
    "neutral": 0, "happy": 1, "sad": 2, "angry": 3, "annoyed": 4,
    "fearful": 5, "surprised": 6, "calm": 7, "disgusted": 8,
    "whispering": 9, "nonverbal": 10, "shouting": 11,
}
# id 10 ("nonverbal") is a reserved placeholder and does nothing yet —
# never send it to the model; fold it to neutral.
FORBIDDEN_EMOTION_IDS = {10}
# Classes the model renders badly get remapped rather than sent as-is.
# 9 ("whispering") doesn't produce a convincing whisper in this model —
# fold it to calm, keeping the tag's energy.
EMOTION_REMAP = {9: 7}
DEFAULT_EMOTION_ID = 0            # neutral
DEFAULT_ENERGY = 0.5

# words the AI might use -> one of the 11 usable classes (nonverbal excluded)
_EMOTION_ALIASES = {
    "neutral": "neutral", "flat": "neutral", "normal": "neutral",
    "happy": "happy", "joy": "happy", "joyful": "happy", "cheerful": "happy", "excited": "happy",
    "sad": "sad", "sorrow": "sad", "sorrowful": "sad", "depressed": "sad", "down": "sad",
    "angry": "angry", "mad": "angry", "furious": "angry", "enraged": "angry",
    "annoyed": "annoyed", "irritated": "annoyed", "frustrated": "annoyed",
    "fearful": "fearful", "afraid": "fearful", "scared": "fearful", "nervous": "fearful", "anxious": "fearful",
    "surprised": "surprised", "shocked": "surprised", "astonished": "surprised",
    "calm": "calm", "relaxed": "calm", "content": "calm", "gentle": "calm", "soft": "calm",
    "disgusted": "disgusted", "disgust": "disgusted", "grossed": "disgusted",
    "whispering": "whispering", "whisper": "whispering", "hushed": "whispering",
    "shouting": "shouting", "shout": "shouting", "yelling": "shouting", "screaming": "shouting",
}

# leading "[emotion]" or "[emotion:energy]" (energy may be 0-1 or 0-100)
_EMOTION_TAG = re.compile(
    r"^\s*\[\s*([A-Za-z]+)\s*(?::\s*([0-9]*\.?[0-9]+)\s*(?::\s*([0-9]*\.?[0-9]+)\s*)?)?\]\s*"
)


def parse_emotion_tag(
    text: str,
    default_id: int = DEFAULT_EMOTION_ID,
    default_energy: float = DEFAULT_ENERGY,
) -> tuple[int, float, Optional[float], str]:
    """Pull a leading [emotion:energy] or [emotion:energy:strength] tag off `text`.
    Returns (emotion_id, energy, strength_or_None, remaining_text). Unknown or
    forbidden emotion -> neutral; missing/garbage energy -> default. Energy accepts
    0..1 or 0..100. Strength (optional 3rd slot) over-drives the emotion conditioning
    — 1.0 normal, up to 3.0 for characters whose personality resists the tag."""
    m = _EMOTION_TAG.match(text or "")
    if not m:
        return default_id, default_energy, None, text
    canon = _EMOTION_ALIASES.get(m.group(1).lower())
    eid = EMOTION_IDS.get(canon, default_id) if canon else default_id
    if eid in FORBIDDEN_EMOTION_IDS:
        eid = DEFAULT_EMOTION_ID
    energy = default_energy
    if m.group(2):
        try:
            energy = float(m.group(2))
            if energy > 1.0:            # tolerate "80" meaning 0.8
                energy = energy / 100.0
            energy = max(0.0, min(1.0, energy))
        except ValueError:
            energy = default_energy
    strength: Optional[float] = None
    if m.group(3):
        try:
            strength = max(0.0, min(2.3, float(m.group(3))))
        except ValueError:
            strength = None
    return eid, energy, strength, text[m.end():]


def shorten_silences(
    audio: torch.Tensor,
    sample_rate: int,
    max_gap_ms: int = 300,
    edge_ms: int = 40,
    thresh_db: float = -40.0,
    min_run_ms: int = 120,
) -> torch.Tensor:
    """Collapse the long dead-air gaps the model emits at commas/ellipses/sentence
    breaks. Internal silences longer than `max_gap_ms` are shrunk to `max_gap_ms`;
    leading/trailing silence is trimmed to `edge_ms`. Speech is untouched — a run
    must be quieter than `thresh_db` (relative to the clip's peak) AND longer than
    `min_run_ms` to count as a gap, so natural short pauses inside words survive.
    """
    x = audio.detach().cpu().numpy().astype(np.float32).reshape(-1)
    n = x.size
    if n == 0:
        return audio
    peak = float(np.max(np.abs(x)))
    if peak <= 0.0:
        return audio
    thresh = peak * (10.0 ** (thresh_db / 20.0))
    silent = (np.abs(x) < thresh).astype(np.int8)

    max_gap = int(sample_rate * max_gap_ms / 1000)
    edge = int(sample_rate * edge_ms / 1000)
    min_run = int(sample_rate * min_run_ms / 1000)

    # boundaries of each contiguous silent run
    edges = np.flatnonzero(np.diff(np.concatenate(([0], silent, [0]))))
    starts, ends = edges[0::2], edges[1::2]  # ends are exclusive

    keep = np.ones(n, dtype=bool)
    for s, e in zip(starts, ends):
        run = e - s
        at_start, at_end = (s == 0), (e == n)
        if run < min_run and not (at_start or at_end):
            continue  # short internal pause — leave it
        target = edge if (at_start or at_end) else max_gap
        if run <= target:
            continue
        if at_start:
            keep[s : e - target] = False          # keep the tail of leading silence
        elif at_end:
            keep[s + target : e] = False           # keep the head of trailing silence
        else:
            half = target // 2
            keep[s + half : e - half] = False      # keep a short pause, drop the middle

    if keep.all():
        return audio
    return torch.from_numpy(x[keep])


def audio_to_wav_bytes(audio: torch.Tensor, sample_rate: int) -> bytes:
    pcm = (audio.clamp(-1.0, 1.0) * 32767.0).to(torch.int16).cpu().numpy()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(pcm.tobytes())
    return buf.getvalue()


# ----------------------------------------------------------------------------
class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1)
    speaker_id: int = 31
    language: str = "en"
    format: str = "wav"  # "wav" | "base64"
    audio_temperature: Optional[float] = None  # None => server default (_default_audio_temperature)
    audio_top_p: float = 0.95
    audio_top_k: int = 50
    audio_repetition_penalty: float = 1.05  # model authors' default; tames the drone/hiss. 1.1+ destabilizes -> cut-off sentences
    max_new_tokens: Optional[int] = None
    trim_silence: bool = True          # collapse the long pauses at punctuation
    silence_max_gap_ms: int = 300      # longest internal pause to keep
    normalize: bool = True             # clean punctuation/symbols + apply respellings
    expand_numbers: bool = True        # 100 -> "one hundred" (only if normalize)
    auto_respell: bool = AUTO_RESPELL_DEFAULT  # rare words -> phonetic respelling (only if normalize)
    fix_pronunciation: bool = FIX_PRON_DEFAULT  # verify rare words via Whisper; solve + cache respellings
    best_of_n: int = BEST_OF_N_DEFAULT  # render N raw takes, serve the clearest by Whisper (no respelling)
    style_emotion_id: Optional[int] = None   # 0-11; None => use [tag] in text, else Neutral
    style_energy: Optional[float] = None      # 0..1; None => use [tag] in text, else 0.5
    style_strength: Optional[float] = None    # emotion over-drive: 1.0 normal, >1 exaggerates (clamped 0..2.3; past ~2.3 the model destabilizes)


app = FastAPI(title="MOSS-TTS-PNY LAN server")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _synthesize(req: TTSRequest) -> dict:
    if req.speaker_id not in SPEAKER_IDS:
        raise HTTPException(
            status_code=400,
            detail=f"unknown speaker_id {req.speaker_id}; see GET /speakers",
        )
    assert _runner is not None, "model not loaded"
    mnt = req.max_new_tokens or _default_max_new_tokens
    temp = req.audio_temperature if req.audio_temperature is not None else _default_audio_temperature
    # Pull a leading [emotion:energy(:strength)] tag off the text (AI-written, per
    # line). A tag in the text wins; otherwise explicit request fields, then defaults.
    emo_id, energy, tag_strength, raw = parse_emotion_tag(
        req.text,
        default_id=req.style_emotion_id if req.style_emotion_id is not None else DEFAULT_EMOTION_ID,
        default_energy=req.style_energy if req.style_energy is not None else DEFAULT_ENERGY,
    )
    if emo_id in FORBIDDEN_EMOTION_IDS:      # belt-and-suspenders nonverbal guard
        emo_id = DEFAULT_EMOTION_ID
    emo_id = EMOTION_REMAP.get(emo_id, emo_id)
    strength = tag_strength if tag_strength is not None else req.style_strength
    text = (normalize_text(raw, expand_numbers=req.expand_numbers, auto_respell=req.auto_respell)
            if req.normalize else raw)
    if not text.strip():
        raise HTTPException(status_code=400, detail="text is empty after normalization")
    return _synth_pauses(text, req, mnt, temp, emo_id, energy, strength)


PAUSE_SEC = 0.45        # real silence inserted per pause mark (em-dash/ellipsis)
_PAUSE_MAX_SEGS = 6


def _synth_bestof(text: str, req: TTSRequest, mnt: int, temp: float,
                  emo_id: int, energy: float, strength: Optional[float]) -> dict:
    """Render the line up to N times and return the take whose Whisper
    transcript best matches the intended words. N=1 is the plain single-take
    path (zero overhead). No respelling: every candidate is raw model output,
    so this only discards the unlucky reroll, it never rewrites the text."""
    n = max(1, min(int(getattr(req, "best_of_n", 1) or 1), BEST_OF_N_MAX))
    if n == 1:
        return _synth_verified(text, req, mnt, temp, emo_id, energy, strength)
    best, best_err = None, float("inf")
    for i in range(n):
        cand = _synth_verified(text, req, mnt, temp, emo_id, energy, strength)
        try:
            err = _line_word_error(cand["wav"], text)
        except Exception as exc:  # noqa: BLE001 — whisper down => accept first
            print(f"[best-of-{n}] rank unavailable ({exc}); serving take {i}",
                  flush=True)
            return cand
        if err < best_err:
            best, best_err = cand, err
        if best_err == 0.0:            # perfect read, stop early
            break
    print(f"[best-of-{n}] spk={req.speaker_id} err={best_err:.3f} "
          f"text={text[:40]!r}", flush=True)
    return best


def _synth_pauses(text: str, req: TTSRequest, mnt: int, temp: float,
                  emo_id: int, energy: float, strength: Optional[float]) -> dict:
    """Written pauses (em-dashes, internal ellipses) used to be flattened to
    commas the model barely honors. normalize_text now keeps them as — marks;
    here the line is split at those marks, each piece is synthesized alone,
    and the pieces are joined with real silence."""
    parts = [p.strip() for p in text.split("—") if p.strip()]
    if len(parts) > _PAUSE_MAX_SEGS:    # dash spam: cap the number of pauses
        parts = parts[:_PAUSE_MAX_SEGS - 1] + [", ".join(parts[_PAUSE_MAX_SEGS - 1:])]
    outs = []
    for i, p in enumerate(parts):
        if p[-1] not in ".!?,;:":
            # continuation intonation mid-line, sentence-final on the last piece
            p += "," if i < len(parts) - 1 else "."
        # loop guard, part 1: budget tokens to the piece length (~14 tok/audio-
        # sec measured). When the model misses end-of-speech and repeats the
        # sentence, this stops it within seconds instead of at the service-wide
        # cap (1024 tokens = ~75s of the same phrase looping).
        seg_mnt = min(mnt, max(96, len(p) * 3 + 64))
        outs.append(_synth_bestof(p, req, seg_mnt, temp, emo_id, energy, strength))
    if len(outs) == 1:
        return outs[0]
    sr = outs[0]["sample_rate"]
    gap = np.zeros(int(sr * PAUSE_SEC), dtype=np.int16)
    pieces = []
    for i, o in enumerate(outs):
        with wave.open(io.BytesIO(o["wav"]), "rb") as h:
            pieces.append(np.frombuffer(h.readframes(h.getnframes()), dtype=np.int16))
        if i < len(outs) - 1:
            pieces.append(gap)
    full = np.concatenate(pieces)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as h:
        h.setnchannels(1)
        h.setsampwidth(2)
        h.setframerate(sr)
        h.writeframes(full.tobytes())
    return {"wav": buf.getvalue(), "sample_rate": sr,
            "duration_sec": float(len(full)) / sr,
            "normalized_text": " -- ".join(o["normalized_text"] for o in outs),
            "timing": " | ".join(o.get("timing", "") for o in outs)}


def _loop_guard_trim(audio, text: str, sr: int, capped: bool):
    """Loop guard, part 2: the model sometimes misses end-of-speech and repeats
    the line (the same phrase repeated over and over). A looping generation
    NEVER emits end-of-speech, so it always runs into the token budget — `capped`
    is that signal. Only then is the (CPU-expensive) whisper pass worth it:
    transcribe with word timestamps and cut right after the expected number of
    words, so one clean read-through survives. Honest lines — even slow, breathy,
    over-driven ones — stop on their own and never pay this cost."""
    if not capped:
        return audio
    dur = float(audio.numel()) / sr
    try:
        target_n = len(re.findall(r"[a-z']+", text.lower()))
        if target_n == 0:
            return audio
        wav = audio_to_wav_bytes(audio, sr)
        segs, _ = _get_whisper().transcribe(io.BytesIO(wav), beam_size=5,
                                            word_timestamps=True)
        words = [w for s in segs for w in (s.words or [])]
        # long-but-honest (slow delivery, big pauses) is fine; only cut when we
        # actually heard the text substantially more than once
        if len(words) <= int(target_n * 1.5) + 2:
            return audio
        cut = min(dur, float(words[target_n - 1].end) + 0.35)
        n_samp = min(audio.numel(), int(cut * sr))
        print(f"[loop-guard] heard {len(words)} words for a {target_n}-word line; "
              f"trimmed {dur:.1f}s -> {cut:.1f}s", flush=True)
        return audio[..., :n_samp] if audio.dim() > 1 else audio[:n_samp]
    except Exception as exc:  # noqa: BLE001 — guard must never break synthesis
        print(f"[loop-guard] skipped ({exc})", flush=True)
        return audio


def _synth_once(text: str, req: TTSRequest, mnt: int, temp: float,
                emo_id: int, energy: float, strength: Optional[float] = None) -> dict:
    text = text.replace("—", ", ")   # pause marks are for _synth_pauses, never the model
    with _lock:
        _blend_sync_for_speaker(req.speaker_id)
        # emotion over-drive: the model's conditioner takes a strength multiplier
        # (config.style_feature_scale); it's read per forward pass, so set it per
        # request and always reset — 1.0 when the request doesn't ask.
        strength = 1.0 if strength is None else max(0.0, min(2.3, float(strength)))
        inner = getattr(getattr(_runner, "model", None), "model", None)
        if inner is not None and hasattr(inner, "style_feature_scale"):
            inner.style_feature_scale = strength
        if PHONEME_INPUT_DEFAULT:
            try:
                text = _to_phonemes(text)
            except Exception as exc:  # noqa: BLE001 — g2p down => serve raw text
                print(f"[phoneme] g2p failed ({exc}); raw text", flush=True)
        try:
            result = _runner.synthesize(
                text=text,
                language=req.language,
                speaker_id=req.speaker_id,
                max_new_tokens=mnt,
                audio_temperature=temp,
                audio_top_p=req.audio_top_p,
                audio_top_k=req.audio_top_k,
                audio_repetition_penalty=req.audio_repetition_penalty,
                style_emotion_id=emo_id,
                style_energy=energy,
            )
            audio = result["audio"]
            _gen_tok = int(result.get("generated_tokens", 0) or 0)
            audio = _loop_guard_trim(audio, text, _runner.sample_rate,
                                     _gen_tok >= mnt - 2)
            if req.trim_silence:
                audio = shorten_silences(
                    audio, _runner.sample_rate, max_gap_ms=req.silence_max_gap_ms
                )
            duration = float(audio.numel() / _runner.sample_rate)
            wav = audio_to_wav_bytes(audio, _runner.sample_rate)
            timing = (f"gen={result.get('generate_sec', 0):.2f} "
                      f"dec={result.get('decode_sec', 0):.2f} "
                      f"audio={result.get('audio_sec', 0):.2f} "
                      f"tok={result.get('generated_tokens', 0)}")
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            # Recover the GPU so one bad request doesn't poison later ones, and
            # return a clean, retryable error instead of an opaque 500.
            _recover_gpu()
            msg = str(exc)
            if _is_oom(msg):
                raise HTTPException(
                    status_code=503,
                    detail="GPU out of memory (line too long for free VRAM). "
                    "Retry, shorten the line, or lower max_new_tokens.",
                ) from exc
            raise HTTPException(status_code=500, detail=f"synthesis failed: {msg}") from exc
    return {"wav": wav, "sample_rate": _runner.sample_rate, "duration_sec": duration,
            "normalized_text": text, "timing": timing}


def _synth_verified(text: str, req: TTSRequest, mnt: int, temp: float,
                    emo_id: int, energy: float, strength: Optional[float] = None) -> dict:
    """Synthesize with the verified-pronunciation loop: substitute cached
    respelling winners, Whisper-verify risky words with no verdict yet, and run
    a bounded respelling search on failures (see the pron-cache section)."""
    fix = req.fix_pronunciation and _RESPELL_AVAILABLE
    risky = _risky_words(text) if fix else []
    spelling: dict[str, str] = {}          # word -> spelling currently in the text
    for w in risky:
        e = _pron.get(w, {}).get(str(req.speaker_id))
        spelling[w] = e["use"] if (e and e.get("use")) else w
        if spelling[w] != w:
            text = _sub_word(text, w, spelling[w])
    out = _synth_once(text, req, mnt, temp, emo_id, energy, strength)
    if not risky:
        return out
    # ALWAYS verify lines with risky words — a respelling verified in one
    # sentence can still come out slurred in another (measured, not theory).
    try:
        heard = _transcribed_words(out["wav"])
    except Exception as exc:  # noqa: BLE001 — no whisper => serve unverified
        print(f"[pron] verify unavailable ({exc}); serving unverified", flush=True)
        return out
    solved: dict[str, str] = {}
    with _pron_lock:
        failed = [w for w in risky if not _heard_ok(w, heard)]
        for w in risky:
            if w not in failed and spelling[w] == w:
                _pron_entry(w, req.speaker_id).setdefault("use", "")  # plain verified
        if not failed:
            _pron_save()
            return out
        cands: dict[str, list[str]] = {}
        for w in failed:
            tried = _pron_entry(w, req.speaker_id).setdefault("tried", [])
            pool = _pron_candidates(w)
            if spelling[w] != w:
                pool = [w] + pool  # cached variant flopped here — plain gets a shot too
            cands[w] = [c for c in pool if c not in tried and c != spelling[w]]
        best, best_score = out, sum(_heard_ratio(w, heard) for w in failed)
        cur = text
        for _ in range(PRON_TRIES_PER_LINE):
            attempt = {w: cands[w].pop(0) for w in failed if w not in solved and cands[w]}
            if not attempt:
                break
            for w, c in attempt.items():
                cur = _sub_word(cur, spelling[w], c)
                spelling[w] = c
            res = _synth_once(cur, req, mnt, temp, emo_id, energy, strength)
            h2 = _transcribed_words(res["wav"])
            score = 0.0
            for w in failed:
                r = _heard_ratio(w, h2)
                score += r
                if w in attempt:
                    _pron_entry(w, req.speaker_id)["tried"].append(attempt[w])
                    if _heard_ok(w, h2):
                        solved[w] = attempt[w]
                        _pron_entry(w, req.speaker_id)["use"] = attempt[w]
            if score >= best_score:
                best, best_score = res, score
            if len(solved) == len(failed):
                best = res
                break
        _pron_save()
        print(f"[pron] spk={req.speaker_id} failed={failed} solved={solved}", flush=True)
    return best


def _is_oom(msg: str) -> bool:
    m = msg.lower()
    return "out of memory" in m or "failed to allocate" in m or "bfc_arena" in m


def _recover_gpu() -> None:
    try:
        import gc

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        pass


@app.get("/health")
def health():
    return {
        "status": "ok" if _runner is not None else "loading",
        "model_loaded": _runner is not None,
        "device": str(_runner.device) if _runner else None,
        "sample_rate": _runner.sample_rate if _runner else None,
        "num_speakers": len(SPEAKERS),
        "preset": _active_preset,
        "presets": list(PRESETS),
        "max_new_tokens": _default_max_new_tokens,
        "audio_temperature": _default_audio_temperature,
        "reloading": _reload_state["busy"],
        "reload_target": _reload_state["target"],
        "reload_error": _reload_state["error"],
    }


@app.get("/gpu")
def gpu():
    if not torch.cuda.is_available():
        return {"cuda": False}
    free, total = torch.cuda.mem_get_info()
    return {
        "cuda": True,
        "name": torch.cuda.get_device_name(0),
        "total_mb": round(total / 1024**2),
        "free_mb": round(free / 1024**2),
        "torch_reserved_mb": round(torch.cuda.memory_reserved() / 1024**2),
        "torch_allocated_mb": round(torch.cuda.memory_allocated() / 1024**2),
    }


@app.get("/speakers")
def speakers():
    return SPEAKERS


PRESET_INFO = {
    "quality":  "~16 GB VRAM — fastest, best quality",
    "balanced": "~10-12 GB — fast, vocoder on CPU",
    "low_vram": "~8 GB — vocoder on CPU, no CUDA-graph",
    "potato":   "~6 GB — int8, ~10x slower (caching hides it)",
}


@app.get("/preset")
def preset_get():
    """Current preset + the menu for the web-page dropdown."""
    return {
        "active": _active_preset,
        "reloading": _reload_state["busy"],
        "target": _reload_state["target"],
        "error": _reload_state["error"],
        "options": [{"id": k, "label": f"{k} — {PRESET_INFO.get(k, '')}"} for k in PRESETS],
    }


@app.post("/preset")
def preset_set(name: str = Query(..., description="quality|balanced|low_vram|potato")):
    """Hot-swap the performance/VRAM preset: reloads the model in the background
    (~30-90s). The page polls /health until the new preset is live."""
    if name not in PRESETS:
        raise HTTPException(status_code=400, detail=f"unknown preset '{name}'; pick one of {list(PRESETS)}")
    if name == _active_preset and not _reload_state["busy"]:
        return {"status": "unchanged", "active": _active_preset}
    with _reload_lock:
        if _reload_state["busy"]:
            raise HTTPException(status_code=409, detail=f"already reloading to '{_reload_state['target']}'")
        _reload_state["busy"] = True
        _reload_state["target"] = name
        _reload_state["error"] = None
    threading.Thread(target=_reload_worker, args=(name,), daemon=True).start()
    return {"status": "reloading", "target": name, "from": _active_preset}


# ----------------------------------------------------------------------------
# Sound effects: a client can write [sfx: description] stage directions;
# and ask this endpoint for a matching sound, served as MP3 (any client plays
# AudioStreamMP3 natively — no transcode dependency). Sources, in order:
#   1. disk cache (each distinct query is fetched exactly once)
#   2. Freesound.org API — only if a free API key is present
#      (https://freesound.org/apiv2/apply -> freesound_key.txt or FREESOUND_API_KEY)
#   3. Freesound.org public search page — NO key needed; the same preview MP3s
#      the site plays in your browser, parsed straight off the search results
#   4. BBC Sound Effects archive (~33k pro recordings, public API, NO key needed)
#      https://sound-effects.bbcrewind.co.uk — RemArc licence, personal use
#   5. fuzzy match against the shipped/pre-seeded sound pack (offline fallback)
# So a plain install gets dynamic, on-demand sounds with zero setup.
# ----------------------------------------------------------------------------
import hashlib
import urllib.parse
import urllib.request as _urlreq

SFX_CACHE_DIR = PROJECT_DIR / "sfx_cache"
SFX_KEY_FILE = PROJECT_DIR / "freesound_key.txt"
SFX_MAX_DURATION = 12.0   # seconds; filter applied at search time


def _freesound_key() -> str:
    key = os.environ.get("FREESOUND_API_KEY", "").strip()
    if not key and SFX_KEY_FILE.exists():
        key = SFX_KEY_FILE.read_text(encoding="utf-8").strip()
    return key


def _sfx_cache_path(query: str) -> Path:
    digest = hashlib.sha1(query.strip().lower().encode()).hexdigest()[:20]
    return SFX_CACHE_DIR / f"{digest}.mp3"


# manifest maps cache filename -> original query text, so no-key installs can
# fuzzy-match new descriptions onto the shipped, pre-seeded sound pack
SFX_MANIFEST = SFX_CACHE_DIR / "manifest.json"
_sfx_manifest_lock = threading.Lock()


def _sfx_manifest_load() -> dict:
    try:
        return json.loads(SFX_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sfx_manifest_add(query: str, filename: str) -> None:
    with _sfx_manifest_lock:
        m = _sfx_manifest_load()
        m[filename] = query.strip().lower()
        SFX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        SFX_MANIFEST.write_text(json.dumps(m, indent=1, sort_keys=True), encoding="utf-8")


def _sfx_fuzzy_match(query: str) -> Optional[Path]:
    """Closest already-cached sound for `query` (token overlap + string ratio).
    A near-miss sound beats silence — thresholds are deliberately forgiving."""
    m = _sfx_manifest_load()
    if not m:
        return None
    q = query.strip().lower()
    q_tokens = set(re.findall(r"[a-z]+", q))
    best_name, best_score = None, 0.0
    for filename, text in m.items():
        t_tokens = set(re.findall(r"[a-z]+", text))
        jacc = len(q_tokens & t_tokens) / max(len(q_tokens | t_tokens), 1)
        ratio = difflib.SequenceMatcher(None, q, text).ratio()
        score = max(jacc, ratio)
        if score > best_score:
            best_name, best_score = filename, score
    if best_name and best_score >= 0.3:
        p = SFX_CACHE_DIR / best_name
        if p.exists():
            return p
    return None


_FS_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


# the site's full-text search ANDs every word, so flavour words ("comedic",
# "angrily") zero out results — the retry ladder strips them progressively
_FS_STOPWORDS = {"a", "an", "the", "of", "in", "on", "at", "with", "and",
                 "sound", "sounds", "sfx", "effect", "noise", "comedic",
                 "cartoonish", "dramatic"}


def _fs_web_search(query: str) -> list:
    """One search-page fetch -> scored [(score, preview_url), ...]."""
    url = ("https://freesound.org/search/?q=" + urllib.parse.quote_plus(query)
           + "&f=" + urllib.parse.quote(f"duration:[0.3 TO {SFX_MAX_DURATION:g}]"))
    req = _urlreq.Request(url, headers={"User-Agent": _FS_UA})
    with _urlreq.urlopen(req, timeout=15) as r:
        html = r.read().decode("utf-8", "replace")
    q_tokens = set(re.findall(r"[a-z]+", query.lower()))
    cands = []
    for m in re.finditer(r'class="bw-player"', html):
        tag = html[m.start():html.find(">", m.start())]
        mp3 = re.search(r'data-mp3="([^"]+)"', tag)
        if not mp3:
            continue
        title = re.search(r'data-title="([^"]*)"', tag)
        dls = re.search(r'data-num-downloads="(\d+)"', tag)
        t_tokens = set(re.findall(r"[a-z]+", (title.group(1) if title else "").lower()))
        jacc = len(q_tokens & t_tokens) / max(len(q_tokens | t_tokens), 1)
        # title relevance, nudged by popularity, minus a small page-order decay
        score = (jacc + min(int(dls.group(1)) if dls else 0, 5000) / 50000.0
                 - len(cands) * 0.01)
        cands.append((score, mp3.group(1)))
    cands.sort(key=lambda c: -c[0])
    return cands


def _sfx_fetch_web(query: str) -> bytes:
    """No-key Freesound: parse the public search-results page and download the
    best hit's preview MP3 (the same file the in-browser player streams)."""
    words = re.findall(r"[A-Za-z]+", query.lower())
    core = [w for w in words if w not in _FS_STOPWORDS and not
            (w.endswith("ly") and len(w) > 4)]
    variants = [query]
    if core and core != words:
        variants.append(" ".join(core))
    if len(core) > 2:
        variants.append(" ".join(core[:2]))
    if core and len(core[0]) >= 3:
        variants.append(core[0])
    cands = []
    for v in dict.fromkeys(variants):  # dedupe, keep order
        cands = _fs_web_search(v)
        if cands:
            break
    if not cands:
        raise HTTPException(status_code=404, detail=f"no freesound match for {query!r}")
    lq = cands[0][1]
    for u in (lq.replace("-lq.mp3", "-hq.mp3"), lq):  # HQ preview first
        try:
            with _urlreq.urlopen(_urlreq.Request(u, headers={"User-Agent": _FS_UA}),
                                 timeout=20) as r:
                return r.read()
        except Exception:  # noqa: BLE001
            continue
    raise HTTPException(status_code=502, detail=f"freesound preview download failed for {query!r}")


_BBC_SEARCH = "https://sound-effects-api.bbcrewind.co.uk/api/sfx/search"
_BBC_MEDIA = "https://sound-effects-media.bbcrewind.co.uk/mp3/{sid}.mp3"


def _sfx_fetch_bbc(query: str) -> bytes:
    """Search the BBC Sound Effects archive (no key needed), download best MP3."""
    body = json.dumps({"criteria": {"from": 0, "size": 30, "query": query}}).encode()
    req = _urlreq.Request(_BBC_SEARCH, data=body,
                          headers={"Content-Type": "application/json",
                                   "User-Agent": "ponybook-tts/1.0"})
    with _urlreq.urlopen(req, timeout=15) as r:
        results = json.loads(r.read()).get("results", [])
    q_tokens = set(re.findall(r"[a-z]+", query.lower()))

    def _pick(max_dur: float):
        best_id, best_key = None, None
        for s in results:
            dur = float(s.get("duration") or 0) / 1000.0  # BBC reports milliseconds
            if not 0.3 <= dur <= max_dur:
                continue  # skip multi-minute ambience beds — this is a one-shot cue
            text = (s.get("description") or "") + " " + " ".join(s.get("tags") or [])
            t_tokens = set(re.findall(r"[a-z]+", text.lower()))
            jacc = len(q_tokens & t_tokens) / max(len(q_tokens | t_tokens), 1)
            # relevance first, then a shorter clip on ties (snappier stage cue)
            key = (-jacc, dur)
            if best_key is None or key < best_key:
                best_id, best_key = s.get("id"), key
        return best_id

    # BBC has lots of longer recordings (clocks, crowds, weather) — if nothing
    # fits the snappy one-shot window, accept a medium-length clip over silence
    best_id = _pick(SFX_MAX_DURATION) or _pick(30.0)
    if not best_id:
        raise HTTPException(status_code=404, detail=f"no BBC sound found for {query!r}")
    with _urlreq.urlopen(_BBC_MEDIA.format(sid=best_id), timeout=25) as r:
        return r.read()


def _sfx_fetch(query: str, key: str) -> bytes:
    """Search Freesound, download the best short clip's HQ preview."""
    params = urllib.parse.urlencode({
        "query": query,
        "token": key,
        "fields": "id,name,previews,duration,avg_rating,num_ratings",
        "filter": f"duration:[0.3 TO {SFX_MAX_DURATION}]",
        "sort": "score",
        "page_size": "8",
    })
    with _urlreq.urlopen(f"https://freesound.org/apiv2/search/text/?{params}", timeout=15) as r:
        results = json.loads(r.read()).get("results", [])
    if not results:
        raise HTTPException(status_code=404, detail=f"no sound found for {query!r}")
    # prefer decently-rated hits, otherwise take the top relevance match
    rated = [s for s in results if float(s.get("avg_rating") or 0) >= 3.5
             and int(s.get("num_ratings") or 0) >= 2]
    best = (rated or results)[0]
    url = best["previews"].get("preview-hq-mp3") or best["previews"].get("preview-lq-mp3")
    if not url:
        raise HTTPException(status_code=404, detail=f"no preview for {query!r}")
    with _urlreq.urlopen(url, timeout=20) as r:
        return r.read()


@app.get("/sfx")
def sfx(query: str = Query(..., min_length=2, max_length=120)):
    """Sound effect for a short description. Cached on disk: each distinct query
    is fetched exactly once, so replays are instant and offline.
    Fetch order: Freesound API (if a key is configured) -> Freesound public
    search page (no key) -> BBC archive (no key) -> fuzzy match against
    whatever is already in the pack."""
    cache = _sfx_cache_path(query)
    if cache.exists():
        return Response(cache.read_bytes(), media_type="audio/mpeg")
    data: Optional[bytes] = None
    key = _freesound_key()
    if key:
        try:
            data = _sfx_fetch(query, key)
        except Exception:  # noqa: BLE001 — no match / API down: try keyless paths
            data = None
    if data is None:
        try:
            data = _sfx_fetch_web(query)
        except Exception:  # noqa: BLE001 — no hit on the site: try the BBC archive
            data = None
    if data is None:
        try:
            data = _sfx_fetch_bbc(query)
        except Exception:  # noqa: BLE001 — offline or no hit: fall back to pack
            data = None
    if data is None:
        near = _sfx_fuzzy_match(query)
        if near is not None:
            return Response(near.read_bytes(), media_type="audio/mpeg")
        raise HTTPException(status_code=404,
                            detail=f"no sound found for {query!r} (Freesound/BBC/pack)")
    SFX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(data)
    _sfx_manifest_add(query, cache.name)
    return Response(data, media_type="audio/mpeg")


@app.get("/normalize")
def normalize_preview(text: str = Query(..., min_length=1), expand_numbers: bool = True,
                      auto_respell: bool = True):
    """See exactly what text the model will receive (no synthesis). Handy for
    tuning pronunciations.txt: GET /normalize?text=I%20beg%20you..."""
    mapping, _ = _get_pronunciations()
    # run the respell pass separately so the preview can report what it did
    _, respelled = _auto_respell(_apply_respellings(text)) if auto_respell else (text, {})
    return {
        "input": text,
        "normalized": normalize_text(text, expand_numbers=expand_numbers, auto_respell=auto_respell),
        "auto_respelled": respelled,
        "pronunciation_overrides": len(mapping),
    }


def _audio_response(out: dict, fmt: str) -> Response:
    if fmt == "base64":
        return JSONResponse(
            {
                "audio_b64": base64.b64encode(out["wav"]).decode("ascii"),
                "sample_rate": out["sample_rate"],
                "duration_sec": out["duration_sec"],
                "normalized_text": out.get("normalized_text", ""),
                "format": "wav",
            }
        )
    return Response(
        content=out["wav"],
        media_type="audio/wav",
        headers={
            "X-Duration-Sec": f"{out['duration_sec']:.3f}",
            "X-Sample-Rate": str(out["sample_rate"]),
            # ASCII-safe so it's always a legal HTTP header value
            "X-Normalized-Text": out.get("normalized_text", "").encode("ascii", "replace").decode(),
            "X-Timing": out.get("timing", ""),
        },
    )


@app.post("/tts")
def tts_post(req: TTSRequest):
    return _audio_response(_synthesize(req), req.format)


@app.get("/tts")
def tts_get(
    text: str = Query(..., min_length=1),
    speaker_id: int = 31,
    language: str = "en",
    format: str = "wav",
    audio_temperature: Optional[float] = None,
    max_new_tokens: Optional[int] = None,
    trim_silence: bool = True,
    silence_max_gap_ms: int = 300,
    normalize: bool = True,
):
    req = TTSRequest(
        text=text,
        speaker_id=speaker_id,
        language=language,
        format=format,
        audio_temperature=audio_temperature,
        max_new_tokens=max_new_tokens,
        trim_silence=trim_silence,
        silence_max_gap_ms=silence_max_gap_ms,
        normalize=normalize,
    )
    return _audio_response(_synthesize(req), req.format)


@app.get("/", response_class=HTMLResponse)
def index():
    opts = "".join(
        f'<option value="{s["id"]}">{s["label"]}</option>' for s in SPEAKERS
    )
    return f"""<!doctype html><html><head><meta charset=utf-8>
<title>MOSS-TTS-PNY</title>
<style>body{{font-family:system-ui;max-width:640px;margin:40px auto;padding:0 16px}}
textarea,select,button{{font-size:16px;width:100%;margin:6px 0;padding:8px}}</style></head>
<style>.box{{border:1px solid #ccc;border-radius:8px;padding:8px 12px;margin:10px 0;background:#f7f7f7}}
.box label{{font-weight:600}} #pstat{{font-size:14px;color:#555}}</style>
<body><h2>MOSS-TTS-PNY &mdash; LAN test</h2>
<div class=box>
<label for=preset>Quality / VRAM</label>
<select id=preset onchange=setPreset()></select>
<p id=pstat>&nbsp;</p>
</div>
<textarea id=t rows=3>Hello there! Welcome to Ponyville.</textarea>
<select id=s>{opts}</select>
<label>temperature <input id=temp type=number step=0.05 value={_default_audio_temperature}></label>
<button id=speak onclick=go()>Speak</button>
<p id=st></p><audio id=a controls></audio>
<script>
const presetSel=document.getElementById('preset'),pstat=document.getElementById('pstat'),
      speakBtn=document.getElementById('speak');
async function loadPresets(){{
 const p=await (await fetch('/preset')).json();
 presetSel.innerHTML=p.options.map(o=>`<option value="${{o.id}}">${{o.label}}</option>`).join('');
 presetSel.value=p.active;
}}
async function setPreset(){{
 const name=presetSel.value;
 const r=await fetch('/preset?name='+encodeURIComponent(name),{{method:'POST'}});
 if(!r.ok){{pstat.textContent='error: '+(await r.json()).detail;return;}}
 const j=await r.json();
 if(j.status==='unchanged'){{pstat.textContent='already on '+name;return;}}
 presetSel.disabled=true;speakBtn.disabled=true;
 pstat.textContent='reloading model into '+name+' (~30-90s)...';
 poll();
}}
async function poll(){{
 try{{
  const h=await (await fetch('/health')).json();
  if(h.reload_error){{pstat.textContent='reload failed: '+h.reload_error;}}
  else if(h.reloading||!h.model_loaded){{pstat.textContent='reloading into '+(h.reload_target||'...')+' (~30-90s)...';return setTimeout(poll,2000);}}
  else{{pstat.textContent='ready on '+h.preset;presetSel.value=h.preset;}}
 }}catch(e){{return setTimeout(poll,2000);}}
 presetSel.disabled=false;speakBtn.disabled=false;
}}
async function go(){{
 const st=document.getElementById('st');st.textContent='generating...';
 const body={{text:document.getElementById('t').value,
   speaker_id:+document.getElementById('s').value,
   audio_temperature:+document.getElementById('temp').value}};
 const r=await fetch('/tts',{{method:'POST',headers:{{'Content-Type':'application/json'}},
   body:JSON.stringify(body)}});
 if(!r.ok){{st.textContent='error '+r.status;return;}}
 const b=await r.blob();document.getElementById('a').src=URL.createObjectURL(b);
 st.textContent='ok ('+(r.headers.get('X-Duration-Sec')||'?')+'s)';
 document.getElementById('a').play();
}}
loadPresets();
</script></body></html>"""


# ----------------------------------------------------------------------------
# Performance presets — trade quality/speed for VRAM so smaller NVIDIA cards work.
# NOTE: the model needs an NVIDIA GPU (the codec/decoder4 is CUDA-fp16 only — there
# is no CPU build), so these tune VRAM *within* CUDA; they don't enable CPU-only.
#   opt      = torch sampler mode (cudagraph = fastest + most VRAM; fixed-full = less)
#   vocoder  = where the iSTFTNet2 vocoder runs (onnx_hybrid/onnx_cuda use VRAM; onnx_cpu frees ~5GB)
#   tokens   = default max_new_tokens ceiling (lower = lower peak memory on long lines)
# ----------------------------------------------------------------------------
PRESETS: dict[str, dict] = {
    # ~14-16 GB cards: fastest, best quality headroom. GPU vocoder (onnx_cuda).
    "quality":  {"opt": "fixed-full-cudagraph", "compile": "max-autotune-no-cudagraphs",
                 "vocoder": "onnx_cuda", "tokens": 1024, "quant": "none"},
    # NOTE: FP8 quantization was tried as a "speed" preset and does
    # NOT work here: dynamic-activation FP8 destabilizes the model (near-instant
    # EOS, ~0.5s garbage clips), weight-only FP8 crashes torchao 0.17 at load
    # (scale reshape on this model's layer shapes). Bundle docs also dropped int8
    # for audible quality loss. Use "quality" (GPU vocoder) as the fast option.
    # ~9-12 GB cards: fast LM on GPU, vocoder on CPU (frees the ~5GB vocoder arena so
    # sustained heavy load can't OOM the GPU). Same voices/quality as quality.
    "balanced": {"opt": "fixed-full-cudagraph", "compile": "max-autotune-no-cudagraphs",
                 "vocoder": "onnx_cpu", "tokens": 1024, "quant": "none"},
    # ~7-8 GB cards: drop CUDA-graph capture too, vocoder on CPU, shorter cap
    "low_vram": {"opt": "fixed-full", "compile": "default",
                 "vocoder": "onnx_cpu", "tokens": 768, "quant": "none"},
    # weakest cards: smallest token cap, vocoder on CPU
    "potato":   {"opt": "fixed-full", "compile": "default",
                 "vocoder": "onnx_cpu", "tokens": 512, "quant": "none"},
}
# Default to "balanced": same voices/quality as "quality" but the vocoder runs on
# the CPU, so it CANNOT exhaust GPU VRAM under sustained load (the OOM crash).
# Strong-card users can switch to "quality" in the web dropdown for max speed.
DEFAULT_PRESET = "balanced"
_active_preset = DEFAULT_PRESET


def build_runner(preset: str, max_new_tokens: Optional[int] = None) -> None:
    global _runner, _default_max_new_tokens, _active_preset
    preset = preset if preset in PRESETS else DEFAULT_PRESET
    _active_preset = preset
    cfg_p = PRESETS[preset]
    # env still wins (back-compat / power users): MOSS_DECODER_RUNTIME overrides vocoder
    decoder_runtime = os.environ.get("MOSS_DECODER_RUNTIME", cfg_p["vocoder"])
    _default_max_new_tokens = max_new_tokens or cfg_p["tokens"]
    print(f"[server] loading MOSS-TTS-PNY (preset={preset}, first call compiles ~1-2 min)...", flush=True)
    quant = os.environ.get("MOSS_QUANT", cfg_p.get("quant", "none"))
    cfg = OptimizedTTSConfig(
        decoder_runtime=decoder_runtime,
        torch_opt_mode=cfg_p["opt"],
        compile_mode=cfg_p["compile"],
        tts_quantization=quant,
    )
    print(f"[server] vocoder={decoder_runtime} opt={cfg_p['opt']} quant={quant} "
          f"max_new_tokens={_default_max_new_tokens}", flush=True)
    _runner = OptimizedTTSRunner(cfg)
    # warm up so the first real request is fast
    print("[server] warming up...", flush=True)
    with _lock:
        _runner.synthesize(text="Warm up.", speaker_id=31, max_new_tokens=_default_max_new_tokens,
                           style_emotion_id=DEFAULT_EMOTION_ID, style_energy=DEFAULT_ENERGY)
    if _RESPELL_AVAILABLE and FIX_PRON_DEFAULT:
        # preload whisper (CPU) in the background so the first verified line is fast
        threading.Thread(target=_get_whisper, daemon=True).start()
    print(f"[server] ready. device={_runner.device} sr={_runner.sample_rate} "
          f"speakers={len(SPEAKERS)} temp={_default_audio_temperature}", flush=True)


# ----------------------------------------------------------------------------
# Voice-patch blend (dynamic): the deployed model is base + 1.0x the LoRA delta.
# Because delta = (alpha/r) * B@A from the 101MB adapter, the live weights can be
# shifted to ANY blend s in seconds: W += (s_new - s_cur) * delta. s=0 is the
# original base voices, s=1 the full pronunciation fine-tune. Mid values trade a
# little of the fine-tune's pronunciation for more of the base model's prosody on
# data-rich speakers (Dash, Twilight, ...).
# ----------------------------------------------------------------------------
VOICE_BLEND_FILE = PROJECT_DIR / "voice_blend.json"
_VOICE_PATCH_DIRS = [
    Path(os.environ.get("MOSS_VOICE_PATCH_DIR", "")),
    PROJECT_DIR / "voice_patch",
]
_blend_scale: float = 1.0            # what the live weights currently contain
_blend_factors = None                # name -> (A, B) on CPU, loaded lazily
_blend_scaling: float = 2.0          # alpha/r from adapter_config.json
_blend_default: float = 1.0          # config: scale for speakers with no override
# config: per-speaker overrides. Weak-data speakers NEED the full patch (measured:
# Maud at 0.6 says "urchin pests" for "erosion deposits"); data-rich speakers keep
# perfect pronunciation at partial blend and regain the base model's prosody.
_blend_per_speaker: dict[int, float] = {}


def _blend_desired(speaker_id: int) -> float:
    return _blend_per_speaker.get(speaker_id, _blend_default)


def _blend_save() -> None:
    try:
        VOICE_BLEND_FILE.write_text(json.dumps(
            {"default": _blend_default,
             "per_speaker": {str(k): v for k, v in sorted(_blend_per_speaker.items())}},
            indent=1), encoding="utf-8")
    except OSError:
        pass


def _blend_load_config() -> None:
    global _blend_default, _blend_per_speaker
    try:
        cfg = json.loads(VOICE_BLEND_FILE.read_text())
    except (OSError, ValueError):
        return
    if "scale" in cfg and "default" not in cfg:   # migrate the old single-scale format
        cfg = {"default": cfg["scale"], "per_speaker": {}}
    try:
        _blend_default = max(0.0, min(1.5, float(cfg.get("default", 1.0))))
        _blend_per_speaker = {int(k): max(0.0, min(1.5, float(v)))
                              for k, v in (cfg.get("per_speaker") or {}).items()}
    except (TypeError, ValueError):
        pass


def _voice_patch_dir() -> Optional[Path]:
    for d in _VOICE_PATCH_DIRS:
        if d and (d / "adapter_model.safetensors").exists():
            return d
    return None


def _blend_load_factors() -> dict:
    """name (module path in the loaded model) -> (lora_A, lora_B), CPU fp32."""
    global _blend_factors, _blend_scaling
    if _blend_factors is not None:
        return _blend_factors
    d = _voice_patch_dir()
    if d is None:
        raise HTTPException(status_code=503, detail="voice patch adapter not found; blend unavailable")
    cfg = json.loads((d / "adapter_config.json").read_text())
    _blend_scaling = float(cfg.get("lora_alpha", 32)) / float(cfg.get("r", 16))
    from safetensors import safe_open
    pairs: dict[str, dict] = {}
    with safe_open(str(d / "adapter_model.safetensors"), framework="pt") as f:
        for k in f.keys():
            # base_model.model.<path>.lora_A.weight -> <path>
            m = re.match(r"base_model\.model\.(.+)\.lora_([AB])\.weight$", k)
            if not m:
                continue
            pairs.setdefault(m.group(1), {})[m.group(2)] = f.get_tensor(k).float()
    _blend_factors = {n: (ab["A"], ab["B"]) for n, ab in pairs.items()
                      if "A" in ab and "B" in ab}
    print(f"[blend] adapter loaded: {len(_blend_factors)} layers, scaling={_blend_scaling}", flush=True)
    return _blend_factors


def _blend_shift_locked(target: float) -> int:
    """Shift live weights by (target - current) * delta. CALLER HOLDS _lock.
    Returns the number of layers updated (0 if already at target)."""
    global _blend_scale
    target = max(0.0, min(1.5, float(target)))
    factors = _blend_load_factors()
    assert _runner is not None, "model not loaded"
    diff = target - _blend_scale
    if abs(diff) < 1e-6:
        return 0
    # The runner nests modules differently than the PEFT training wrap did:
    # torch.compile inserts "._orig_mod" into paths (language_model), and the
    # top-level wrapper may add/omit a leading "model.". Index the live tree
    # under de-noised names and resolve each adapter name across variants.
    modules: dict = {}
    for n, m in _runner.model.named_modules():
        modules.setdefault(n, m)
        modules.setdefault(n.replace("._orig_mod", ""), m)

    def _resolve(n: str):
        for cand in (n, n.removeprefix("model."), "model." + n):
            m = modules.get(cand)
            if m is not None and hasattr(m, "weight"):
                return m
        return None

    resolved = {n: _resolve(n) for n in factors}
    missing = [n for n, m in resolved.items() if m is None]
    if missing:
        raise HTTPException(status_code=500,
                            detail=f"blend name mismatch: {len(missing)} adapter layers "
                                   f"not found in model (e.g. {missing[0]})")
    # pre-flight shape check: abort BEFORE touching any weight, never mid-loop
    for n, (A, B) in factors.items():
        if tuple(resolved[n].weight.shape) != (B.shape[0], A.shape[1]):
            raise HTTPException(status_code=500,
                                detail=f"blend shape mismatch at {n}: weight "
                                       f"{tuple(resolved[n].weight.shape)} vs delta "
                                       f"{(B.shape[0], A.shape[1])}")
    t0 = time.time()
    with torch.no_grad():
        for name, (A, B) in factors.items():
            w = resolved[name].weight
            delta = (B.to(w.device) @ A.to(w.device)) * (_blend_scaling * diff)
            w.add_(delta.to(w.dtype))
    _blend_scale = target
    print(f"[blend] weights now at {_blend_scale:g}x voice patch "
          f"({len(factors)} layers, {time.time() - t0:.1f}s)", flush=True)
    return len(factors)


def _blend_sync_for_speaker(speaker_id: int) -> None:
    """Called inside _synth_once (lock held): make the live weights match this
    speaker's configured blend. No-op when nothing needs to change or when no
    adapter is available. Never breaks synthesis."""
    if _voice_patch_dir() is None:
        return
    try:
        want = _blend_desired(speaker_id)
        if abs(want - _blend_scale) >= 1e-6:
            _blend_shift_locked(want)
    except Exception as exc:  # noqa: BLE001
        print(f"[blend] per-speaker sync failed ({exc}); staying at {_blend_scale:g}", flush=True)


class BlendRequest(BaseModel):
    scale: float = Field(..., ge=-1.0, le=1.5)   # -1 clears a per-speaker override
    speaker_id: Optional[int] = None


@app.get("/voice_blend")
def voice_blend_get():
    return {
        "default": _blend_default,
        "per_speaker": {str(k): v for k, v in sorted(_blend_per_speaker.items())},
        "live_scale": _blend_scale,
        "available": _voice_patch_dir() is not None,
        "hint": "0 = original voices, 1 = full pronunciation patch. POST "
                "{\"scale\": 0.6} sets the default; add \"speaker_id\" for one "
                "speaker; scale -1 clears that speaker's override.",
    }


@app.post("/voice_blend")
def voice_blend_set(req: BlendRequest):
    global _blend_default
    if req.speaker_id is not None:
        if req.speaker_id not in SPEAKER_IDS:
            raise HTTPException(status_code=400, detail=f"unknown speaker_id {req.speaker_id}")
        if req.scale < 0:
            _blend_per_speaker.pop(req.speaker_id, None)
        else:
            _blend_per_speaker[req.speaker_id] = req.scale
    else:
        if req.scale < 0:
            raise HTTPException(status_code=400, detail="default scale must be 0..1.5")
        _blend_default = req.scale
    _blend_save()
    # weights re-sync lazily per request; nudge them now so a curl test hears it
    if _voice_patch_dir() is not None:
        with _lock:
            try:
                _blend_shift_locked(req.scale if (req.speaker_id is None and req.scale >= 0)
                                    else _blend_default)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=500, detail=f"blend failed: {exc}") from exc
    return voice_blend_get()


def _persisted_preset() -> Optional[str]:
    """Preset saved by the web-page dropdown, if any (survives restarts)."""
    try:
        if PRESET_FILE.exists():
            val = PRESET_FILE.read_text(encoding="utf-8").strip()
            return val if val in PRESETS else None
    except OSError:
        pass
    return None


def _reload_worker(preset: str) -> None:
    """Drop the current model, free VRAM, and load a new preset. Runs in a thread
    so the HTTP request that triggered it returns immediately; the web page polls
    /health to see when the new preset is ready."""
    global _runner
    try:
        # Take the synthesis lock so no request runs mid-swap, then free the old model.
        with _lock:
            old, _runner = _runner, None
            del old
            _recover_gpu()
        build_runner(preset)             # sets _runner + _active_preset, warms up
        global _blend_scale
        _blend_scale = 1.0               # fresh load = the on-disk (merged, 1.0x) weights
        try:
            PRESET_FILE.write_text(preset + "\n", encoding="utf-8")  # persist across restarts
        except OSError:
            pass
        _reload_state["error"] = None
    except Exception as exc:  # noqa: BLE001
        _reload_state["error"] = str(exc)
        print(f"[server] preset reload FAILED: {exc}", flush=True)
    finally:
        _reload_state["busy"] = False
        _reload_state["target"] = None


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--max-new-tokens", type=int, default=None,
                   help="override the preset's token ceiling")
    p.add_argument("--temperature", type=float, default=None,
                   help="default audio sampling temperature for requests that don't set one "
                        "(default: env MOSS_AUDIO_TEMPERATURE, then 0.85)")
    p.add_argument("--preset", default=None, choices=list(PRESETS),
                   help="performance/VRAM preset (default: env MOSS_PERF_PRESET, "
                        "then preset.conf, then 'quality')")
    args = p.parse_args()

    # Resolve preset: CLI flag > env > persisted preset.conf (set by the dropdown) > default
    if args.preset is None:
        args.preset = os.environ.get("MOSS_PERF_PRESET") or _persisted_preset() or DEFAULT_PRESET

    # CLI --temperature overrides the env/hardcoded default
    if args.temperature is not None:
        global _default_audio_temperature
        _default_audio_temperature = args.temperature

    # build model BEFORE uvicorn binds the socket (the runtime may os.execv-restart
    # the process to set LD_LIBRARY_PATH; doing it first keeps that clean).
    build_runner(args.preset, args.max_new_tokens)
    _blend_load_config()                 # per-speaker blends re-sync lazily per request

    import uvicorn

    print(f"[server] listening on http://{args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
