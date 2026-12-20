"""listen.py - Listen tab for Novel Polisher: offline text-to-speech with Kokoro (kokoro-onnx, CPU).

Reads polished chapters aloud paragraph by paragraph. Model files live in a "tts_models" folder next to
app.py / NovelPolisher.exe. Per-project files (created only when used): listen_state.json (where she stopped)
and pronunciation.json (how names are spoken). The chapter text itself is never changed.
"""
import gc
import importlib
import io
import re
import threading
import time
import wave
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote

from flask import Blueprint, abort, current_app, jsonify, request, send_from_directory, Response

import polisher as P
import wordcheck

bp = Blueprint("listen", __name__)

MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"
VOICES = [
    ("af_heart", "Heart (US woman, warm)"), ("af_bella", "Bella (US woman)"), ("af_nicole", "Nicole (US woman, soft)"),
    ("af_sarah", "Sarah (US woman)"), ("bf_emma", "Emma (British woman)"), ("bf_isabella", "Isabella (British woman)"),
    ("am_michael", "Michael (US man)"), ("am_fenrir", "Fenrir (US man, deep)"), ("bm_george", "George (British man)"),
    ("bm_fable", "Fable (British man, storyteller)"),
]
VOICE_IDS = {v for v, _ in VOICES}
DEFAULT_STATE = {"ch": None, "i": 0, "voice": "af_heart", "speed": 1.0, "volume": 0.9, "auto_names": True, "pause": 0.3}
# Silence added after the last sound of every spoken paragraph (seconds). Kokoro often ends a clip right on the
# last sound of the last word, and the audio output can still be playing the tail when the browser reports the end,
# so without this the last word can be cut off when the next paragraph starts.
TAIL_PAD_SEC = 0.25
TAIL_KEEP_SEC = 0.05   # quiet tail kept before the padding
PAUSE_MAX = 1.5

_ENGINE = {"k": None, "error": None, "loading": False}
_ENGINE_LOCK = threading.Lock()
_SYN_LOCK = threading.Lock()
_SYN_SEM = threading.BoundedSemaphore(2)
_CACHE_LOCK = threading.Lock()
_CACHE = OrderedDict()
_CACHE_MAX = 40
_CACHE_MAX_BYTES = 24 * 1024 * 1024  # 24 MB cap to prevent MemoryError
_CACHE_BYTES = 0


def _is_mem_error(exc):
    return isinstance(exc, MemoryError) or (
        isinstance(exc, RuntimeError) and "can't start new thread" in str(exc).lower()
    )


def clear_caches(slug=None):
    """1.5.6: Clear cached audio clips and (for slug or all) auto-generated name respellings."""
    global _CACHE_BYTES
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE_BYTES = 0
    if slug:
        _AUTO_CACHE.pop(slug, None)
    else:
        _AUTO_CACHE.clear()


def _cache_get(key):
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    return None


def _cache_put(key, data):
    global _CACHE_BYTES
    size = len(data) if data else 0
    if size > _CACHE_MAX_BYTES:
        return
    with _CACHE_LOCK:
        old = _CACHE.pop(key, None)
        if old is not None:
            _CACHE_BYTES = max(0, _CACHE_BYTES - len(old))
        _CACHE[key] = data
        _CACHE_BYTES += size
        while len(_CACHE) > _CACHE_MAX or _CACHE_BYTES > _CACHE_MAX_BYTES:
            _, evicted = _CACHE.popitem(last=False)
            _CACHE_BYTES = max(0, _CACHE_BYTES - len(evicted))


def models_dir():
    return Path(P.APP_DIR) / "tts_models"


def engine_status():
    d = models_dir()
    missing = [f for f in (MODEL_FILE, VOICES_FILE) if not (d / f).is_file()]
    if missing:
        return {"ok": False, "error": "Speech model files are missing from %s (%s). Run the update again." % (d, ", ".join(missing))}
    try:
        importlib.import_module("kokoro_onnx")
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": "The speech engine (kokoro-onnx) is not installed for this Python: %s" % e}
    if _ENGINE["error"]:
        return {"ok": False, "error": _ENGINE["error"]}
    return {"ok": True, "loaded": _ENGINE["k"] is not None}


def get_engine():
    with _ENGINE_LOCK:
        if _ENGINE["k"] is None:
            st = engine_status()
            if not st["ok"]:
                raise RuntimeError(st["error"])
            try:
                from kokoro_onnx import Kokoro
                d = models_dir()
                _ENGINE["k"] = Kokoro(str(d / MODEL_FILE), str(d / VOICES_FILE))
            except Exception as e:
                _ENGINE["error"] = "Could not load the speech model: %s" % e
                raise RuntimeError(_ENGINE["error"])
        return _ENGINE["k"]


# ---------------------------------------------------------------- per-project files

def _state_path(slug):
    return P.pdir(slug) / "listen_state.json"


def _pron_path(slug):
    return P.pdir(slug) / "pronunciation.json"


def load_state(slug):
    s = dict(DEFAULT_STATE)
    s.update(P.read_json(_state_path(slug), {}) or {})
    return s


def save_state(slug, new):
    s = load_state(slug)
    for k in DEFAULT_STATE:
        if k in new and new[k] is not None:
            s[k] = new[k]
    try:
        s["ch"] = int(s["ch"]) if s.get("ch") is not None else None
        s["i"] = max(0, int(s.get("i") or 0))
        s["speed"] = round(max(0.5, min(float(s.get("speed") or 1.0), 2.0)), 2)
        s["volume"] = round(max(0.0, min(float(s.get("volume") or 0), 1.0)), 2)
    except (TypeError, ValueError):
        pass
    try:
        p = s.get("pause")
        p = DEFAULT_STATE["pause"] if p is None or p == "" else float(p)
        s["pause"] = round(max(0.0, min(p, PAUSE_MAX)), 2)
    except (TypeError, ValueError):
        s["pause"] = DEFAULT_STATE["pause"]
    if s.get("voice") not in VOICE_IDS:
        s["voice"] = DEFAULT_STATE["voice"]
    s["auto_names"] = bool(s.get("auto_names"))
    s["saved"] = time.strftime("%Y-%m-%d %H:%M:%S")
    P.write_json(_state_path(slug), s)
    return s


def load_pron(slug):
    d = P.read_json(_pron_path(slug), {}) or {}
    out = []
    for e in d.get("entries", []) or []:
        if isinstance(e, dict) and str(e.get("name") or "").strip():
            row = {"name": str(e["name"]).strip(), "say": str(e.get("say") or "").strip()}
            if e.get("source") == "auto":
                row["source"] = "auto"
            out.append(row)
    return out


def save_pron(slug, entries):
    # One entry per name (case-insensitive). If a name is listed twice the LOWER row wins (a row added later is
    # usually the newer one); it keeps the position of the first row.
    order, by = [], {}
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        n, s = str(e.get("name") or "").strip(), str(e.get("say") or "").strip()
        if n:
            if n.lower() not in by:
                order.append(n.lower())
            row = {"name": n, "say": s}
            if e.get("source") == "auto":
                row["source"] = "auto"
            by[n.lower()] = row
    clean = [by[k] for k in order]
    P.write_json(_pron_path(slug), {"entries": clean})
    clear_caches(slug)
    return clean


def clean_pron(slug):
    """1.5.6: Clean stale/junk auto-suggested rows from pronunciation.json while ALWAYS preserving manual user rows.
    Auto-suggested rows ('source': 'auto') that are 1-2 letter fragments, ordinary English words, or no longer in the
    cleaned glossary are removed. Manual/untagged rows are never removed automatically; suspicious ones are returned
    in 'flagged' so the user can review them by hand."""
    entries = load_pron(slug)
    if not entries:
        return {"entries": [], "removed": [], "flagged": []}
    gl = P.load_glossary(slug)
    valid_tokens = set()
    valid_names = set()
    for c in gl.get("characters", []) or []:
        if not isinstance(c, dict):
            continue
        for nm in (c.get("target"), c.get("name")):
            nm_s = str(nm or "").strip()
            if nm_s:
                valid_names.add(nm_s.lower())
                for tok in re.findall(r"[A-Za-z]+", nm_s):
                    if len(tok) >= 3:
                        valid_tokens.add(tok.lower())
        for a in (c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []:
            a_s = str(a or "").strip()
            if not a_s or P.alias_problem(a_s):
                continue
            alpha = re.sub(r"[^A-Za-z]", "", a_s)
            if alpha and len(alpha) <= 2:
                continue
            valid_names.add(a_s.lower())
            for tok in re.findall(r"[A-Za-z]+", a_s):
                if len(tok) >= 3:
                    valid_tokens.add(tok.lower())

    cand_words = []
    for e in entries:
        for w in re.findall(r"[A-Za-z]+", e["name"]):
            if w not in cand_words:
                cand_words.append(w)
    stats = book_word_stats(slug, cand_words) if cand_words else None

    kept, removed, flagged = [], [], []
    for e in entries:
        name = e["name"]
        say = e["say"]
        is_auto = (e.get("source") == "auto")
        alpha = re.sub(r"[^A-Za-z]", "", name)
        toks = [w.lower() for w in re.findall(r"[A-Za-z]+", name)]
        reason = ""
        if alpha and len(alpha) <= 2:
            reason = "1-2 letter fragment"
        elif len(toks) == 1 and wordcheck.is_ordinary_word(toks[0], stats):
            reason = "ordinary English word"
        elif name.lower() not in valid_names and not any(t in valid_tokens for t in toks):
            reason = "not in current glossary"
        if not reason:
            kept.append(e)
            continue
        if is_auto:
            removed.append({"name": name, "say": say, "reason": reason})
        else:
            # Always preserve manual/untagged user rows; only flag suspicious ones for review
            kept.append(e)
            if reason != "not in current glossary" or (len(toks) == 1 and respell(name, stats) == say):
                flagged.append({"name": name, "say": say, "reason": reason})
    if removed:
        save_pron(slug, kept)
    return {"entries": kept, "removed": removed, "flagged": flagged}


# ---------------------------------------------------------------- pinyin names -> English-style spelling
# The respellings must be words that espeak (the sound step of the speech engine) says as a word. espeak spells out
# letter by letter anything it cannot parse: "Jw" -> "jay-w", "Hw" -> "aitch-w", "Shr" -> "S-H-R", "Dz" -> "D-z".
# So those clusters are never produced: a "w" glide after most consonants is written as its own part ("Hoo-wah"),
# "y" after a consonant is written "ee-..." ("Shee-ahng"), and zhi/chi/shi/ri end in "ur". respell() also checks
# every result with espeak (looks_spelled_out) and returns None, so the name is left as written, if it would be spelled out.
_INITIALS = {"b": "b", "p": "p", "m": "m", "f": "f", "d": "d", "t": "t", "n": "n", "l": "l", "g": "g", "k": "k", "h": "h",
             "j": "j", "q": "ch", "x": "sh", "zh": "j", "ch": "ch", "sh": "sh", "r": "r", "z": "z", "c": "ts", "s": "s", "": ""}
_FINALS = {"a": "ah", "o": "aw", "e": "uh", "ai": "eye", "ei": "ay", "ao": "ow", "ou": "oh", "an": "ahn", "en": "un",
           "ang": "ahng", "eng": "ung", "ong": "oong", "er": "ar", "i": "ee", "ia": "ee-ah", "ie": "ee-eh", "iao": "ee-ow",
           "iu": "ee-oh", "ian": "ee-en", "in": "een", "iang": "ee-ahng", "ing": "ing", "iong": "ee-oong", "u": "oo",
           "ua": "wah", "uo": "waw", "uai": "wye", "ui": "way", "uan": "wahn", "un": "wun", "uang": "wahng",
           "ue": "oo-eh", "v": "oo"}
_PALATAL_U = {"u": "oo", "uan": "oo-wen", "un": "oon", "ue": "oo-eh"}   # ju/qu/xu, juan/quan/xuan, jun/qun/xun, jue/que/xue
_I_AFTER = {"z": "uh", "c": "ur", "s": "uh", "zh": "ur", "ch": "ur", "sh": "ur", "r": "ur"}   # zi ci si, zhi chi shi ri
_ZERO = {"yi": "ee", "ya": "yah", "ye": "yeh", "yao": "yow", "you": "yoh", "yan": "yen", "yin": "een", "yang": "yahng",
         "ying": "ying", "yong": "yoong", "yu": "yoo", "yue": "yoo-eh", "yuan": "yoo-en", "yun": "yoon", "wu": "woo",
         "wa": "wah", "wo": "waw", "wai": "wye", "wei": "way", "wan": "wahn", "wen": "wun", "wang": "wahng", "weng": "wung",
         "a": "ah", "o": "aw", "e": "uh", "ai": "eye", "ei": "ay", "ao": "ow", "ou": "oh", "an": "ahn", "en": "un",
         "ang": "ahng", "eng": "ung", "er": "ar"}
_FIXES = {"zheng": "jerng"}   # "Jung" would be read as the German name ("yung")
# 1.3.6: the hand-written _ENGLISH list (words never to respell) is gone. Whether a name word is an ordinary English
# word is now decided from the book's own text by wordcheck.is_ordinary_word (see auto_names). Before, any glossary
# name word that happened to split into pinyin syllables was respelled everywhere in the book: "Her Majesty" made
# every "her" say "Har", "Woman A" made "woman" say "Waw-mahn", "Eternal Life" made "life" say "Lee-fuh".


def _syllables():
    out = dict(_ZERO)
    for ini, ie in _INITIALS.items():
        if not ini:
            continue
        for fin, fe in _FINALS.items():
            if ini in ("j", "q", "x") and fin in _PALATAL_U:
                fe = _PALATAL_U[fin]
            elif ini in ("j", "q", "x") and not (fin.startswith("i") or fin in _PALATAL_U):
                continue
            if fin == "i" and ini in _I_AFTER:
                fe = _I_AFTER[ini]
            if fin == "v":
                if ini not in ("n", "l"):
                    continue
            elif fe.startswith("w") and ie not in ("k", "g", "d", "t"):
                fe = "oo-" + fe     # "Hwah" is spelled out by espeak, "Hoo-wah" is a word
            out[ini + fin] = ie + fe
    out.update(_FIXES)
    return out


_SYL = _syllables()


def _segment(word):
    w = word.lower()
    best = [None] * (len(w) + 1)
    best[0] = []
    for i in range(len(w)):
        if best[i] is None:
            continue
        for L in range(6, 0, -1):
            s = w[i:i + L]
            if len(s) == L and s in _SYL and best[i + L] is None:
                best[i + L] = best[i] + [s]
    return best[len(w)]


# ---- guard: would the speech engine spell this word out letter by letter?

_GUARD = {"tok": None, "names": None, "cache": {}}
_STRESS = str.maketrans("", "", "\u02c8\u02cc")
_VOWEL_PHONES = set("aeiouyɑɐɒæɔəɘɚɛɜɝɞɪɨʉʊʌɯɤøœɶɵᵻᵿ")


def _tokenizer():
    k = _ENGINE["k"]
    if k is not None:
        return k.tokenizer
    try:
        if _GUARD["tok"] is None:
            from kokoro_onnx.tokenizer import Tokenizer
            _GUARD["tok"] = Tokenizer()
        return _GUARD["tok"]
    except Exception:
        return None


def _phonemes(text):
    tok = _tokenizer()
    if tok is None:
        return None
    try:
        with _SYN_LOCK:
            return tok.phonemize(text, "en-us")
    except Exception:
        return None


def _letter_names():
    names = _GUARD["names"]
    if names is None:
        names = {}
        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            p = _phonemes(ch)
            if not p:
                return None
            names[ch.lower()] = re.sub(r"[\s.,!?;:\"'()-]", "", p.translate(_STRESS))
        _GUARD["names"] = names
    return names


def looks_spelled_out(word):
    """True if the speech engine would read this one word as separate letters, or with a letter name in front of
    it ("Hmph" -> aitch-em-pee-aitch, "Jwahng" -> jay-wahng, "Hwah" -> aitch-wah, "Shr", "Lv"). False if it reads as a
    word, or if the check cannot run (then the word is left alone)."""
    word = "".join(c for c in str(word) if c.isalpha())
    if not word:
        return False
    key = word.lower()
    if key in _GUARD["cache"]:
        return _GUARD["cache"][key]
    res = False
    ph, names = _phonemes(word), _letter_names()
    if ph is not None and names is not None:
        s = re.sub(r"[\s.,!?;:\"'()-]", "", ph.translate(_STRESS))
        if not any(c in _VOWEL_PHONES for c in s):
            res = True
        else:
            pos = run = 0
            for c in key:
                n = names.get(c)
                if n and s.startswith(n, pos):
                    pos += len(n)
                    run += 1
                else:
                    break
            if run >= 2:
                res = True
            elif run == 1 and len(key) > 1 and key[0] not in "aeiouy" and key[1] not in "aeiouy":
                res = True
    _GUARD["cache"][key] = res
    return res


def respelling_ok(text):
    return not any(looks_spelled_out(w) for w in re.findall(r"[A-Za-z]+", text or ""))


def respell(word, stats=None):
    """'Xiao' -> 'Shee-ow', 'Lingran' -> 'Ling-rahn'. None if the word is not plain pinyin, if it is an ordinary English
    word (wordcheck.is_ordinary_word, with the book's own text as evidence when stats is given), or if the respelling
    would be spelled out letter by letter (then the name is left as it is written)."""
    if not word or not word[0].isupper() or not word.isalpha():
        return None
    if wordcheck.is_ordinary_word(word, stats):
        return None
    segs = _segment(word)
    if not segs:
        return None
    out = "-".join(_SYL[s] for s in segs)
    out = out[:1].upper() + out[1:]
    return out if respelling_ok(out) else None


BOOK_SAMPLE_CHAPTERS = 400     # chapters read (evenly spread) to see how the book itself writes a word
_AUTO_CACHE = {}


def _sample_nums(nums, n=BOOK_SAMPLE_CHAPTERS):
    if len(nums) <= n:
        return list(nums)
    step = len(nums) / float(n)
    return [nums[int(i * step)] for i in range(n)]


def book_word_stats(slug, words):
    """wordcheck.WordStats for these words over the book's polished chapters (the text the reader speaks), or over the
    original chapters when nothing is polished yet. None if the book has no readable text."""
    proj = P.load_project(slug) or {}
    chs = proj.get("chapters", [])
    done = [int(c["num"]) for c in chs if c.get("status") == "done"]
    paths = [P.pol_path(slug, n) for n in _sample_nums(done)] if done else \
        [P.src_path(slug, n) for n in _sample_nums([int(c["num"]) for c in chs])]
    st = wordcheck.WordStats(words)
    for path in paths:
        try:
            st.add(P.read_text(path))
        except Exception:
            pass
    return st if st.texts else None


def _auto_key(slug):
    def mt(path):
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0
    proj = P.load_project(slug) or {}
    done = sum(1 for c in proj.get("chapters", []) if c.get("status") == "done")
    return (mt(P.pdir(slug) / "glossary.json"), done // 25, len(proj.get("chapters", [])))


def auto_names(slug):
    """Automatic pinyin respellings for the name words of the glossary characters: {word: respelling}. A word the book
    itself writes as an ordinary lowercase word is never respelled (wordcheck.is_ordinary_word), so glossary entries
    such as "Her Majesty", "Woman A" or "Eternal Life" can no longer change how "her", "woman" or "life" are spoken.
    Cached per book until the glossary changes or more chapters are polished."""
    key = _auto_key(slug)
    hit = _AUTO_CACHE.get(slug)
    if hit and hit[0] == key:
        return OrderedDict(hit[1])
    gl = P.load_glossary(slug)
    names = [c.get("target") or c.get("name") for c in gl.get("characters", [])]
    for c in gl.get("characters", []):     # 1.5.6: skip 1-2 letter fragments and aliases failing alias_problem
        for a in (c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []:
            if not isinstance(a, str):
                continue
            a_s = a.strip()
            alpha = re.sub(r"[^A-Za-z]", "", a_s)
            if not a_s or (alpha and len(alpha) <= 2) or P.alias_problem(a_s):
                continue
            names.append(a_s)
    toks = []
    for n in names:
        for tok in re.findall(r"[A-Za-z]+", str(n or "")):
            if len(tok) >= 3 and tok[:1].isupper() and tok not in toks:
                toks.append(tok)
    cand = [t for t in toks if t.isalpha() and len(t) >= 3 and _segment(t)]
    stats = book_word_stats(slug, cand) if cand else None
    out = OrderedDict()
    for tok in cand:
        r = respell(tok, stats)
        if r:
            out[tok] = r
    _AUTO_CACHE[slug] = (key, list(out.items()))
    return out


# ---------------------------------------------------------------- name pronunciation applied to the text

def _norm_name(s):
    return re.sub(r"\s+", " ", str(s).replace("\u2019", "'")).strip().lower()


def apply_pron(slug, text, use_auto, extra=None):
    """Replace names in the text by their pronunciation: the saved list of this book first, then (if use_auto) the
    automatic Chinese-name spellings. extra = [(name, say)] typed in the panel but not saved yet: it replaces a saved
    entry with the same name (used by Try, so Try speaks exactly what the reader will say).
    Saved/typed rows match in any case. Automatic spellings (1.3.6) only replace the word when it is written with a
    capital letter, as a name is: an automatic "Song" never changes "a song"."""
    pairs = [(e["name"], e["say"]) for e in load_pron(slug) if e.get("say")] if slug else []
    if extra:
        typed = [(str(n).strip(), str(s or "").strip()) for n, s in extra if str(n or "").strip()]
        skip = {_norm_name(n) for n, _ in typed}
        pairs = [p for p in pairs if _norm_name(p[0]) not in skip] + [p for p in typed if p[1]]
    explicit = {_norm_name(n) for n, _ in pairs}
    auto = []
    if use_auto and slug:
        auto = [(n, s) for n, s in auto_names(slug).items() if _norm_name(n) not in explicit]
    if not (pairs or auto) or not text:
        return text
    lookup = {}
    for n, s in pairs + auto:
        lookup.setdefault(_norm_name(n), s)
    auto_names_set = {n for n, _ in auto}

    def part(n):
        p = re.escape(re.sub(r"\s+", " ", n.replace("\u2019", "'"))).replace("\\ ", r"\s+").replace("'", "['\u2019]")
        if n in auto_names_set and n[:1].isalpha():
            # first letter must be the capital: (?-i:X) switches case-insensitive matching off for that letter
            p = "(?-i:%s)%s" % (re.escape(n[0].upper()), p[len(re.escape(n[0])):])
        return p
    names = sorted({n for n, _ in pairs + auto}, key=lambda n: -len(n))
    # one pass over the text, so a respelling is never matched again by another name; letters on either side = not a match
    rx = re.compile(r"(?<![^\W\d_])(?:%s)(?![^\W\d_])" % "|".join(part(n) for n in names), re.IGNORECASE)
    return rx.sub(lambda m: lookup.get(_norm_name(m.group(0)), m.group(0)), text)


# Sounds written in novels that the engine would spell out letter by letter ("Hmph" -> "aitch-em-pee-aitch"), and
# game words. Applied to the spoken text only, after the name list (so a name entry always wins).
SAYABLE = {
    "hm": "hmm", "mm": "hmm", "mmm": "hmm", "mmmm": "hmm", "hrm": "hmm", "mn": "hmm", "mnn": "hmm",
    "hmph": "humf", "hmmph": "humf", "hmmmph": "humf", "hrmph": "humf", "mmph": "humf", "hmpf": "humf",
    "mhm": "uh-huh", "mmhm": "uh-huh", "mmhmm": "uh-huh",
    "sh": "shush", "shh": "shush", "shhh": "shush", "shhhh": "shush", "ssh": "shush", "sssh": "shush",
    "ng": "ung", "tch": "tsk", "tsch": "tsk",
    "pfft": "pah", "pff": "pah", "pfff": "pah", "pft": "pah",
    "grr": "growl", "grrr": "growl", "grrrr": "growl", "brr": "burr", "brrr": "burr",
    "zzz": "snore", "zzzz": "snore", "zzzzz": "snore",
    "hn": "uh", "hnn": "uh", "hnnn": "uh", "hnnng": "uh", "nnh": "uh", "hng": "uh",
    "lv": "level", "lvl": "level",
}
_LEVEL_RX = re.compile(r"(?<![^\W\d_])(?:lv|lvl)\.?\s*(?=\d)", re.IGNORECASE)
_SAYABLE_RX = re.compile(r"(?<![^\W\d_])(?<!\d)(?<!\d\s)(%s)(?![^\W\d_])" % "|".join(sorted(SAYABLE, key=lambda w: -len(w))), re.IGNORECASE)


# 1.5.2: Laugh, cry, sob, and stretched-letter TTS normalization (spoken text only, runs after apply_pron so user
# pronunciation rows always win, and never alters written chapter text).
_WB_L = r"(?<![^\W\d_])"
_WB_R = r"(?![^\W\d_])"
_LAUGH_MWA_RX = re.compile(_WB_L + r"(?:mu|mwa+)[-]?(?:ha+)(?:[-]?ha+)+" + _WB_R, re.IGNORECASE)
_LAUGH_BWA_RX = re.compile(_WB_L + r"bwa+[-]?(?:ha+)(?:[-]?ha+)+" + _WB_R, re.IGNORECASE)
_LAUGH_GA_RX = re.compile(_WB_L + r"ga+[-]?(?:ha+)(?:[-]?ha+)+" + _WB_R, re.IGNORECASE)
_LAUGH_HA_RX = re.compile(_WB_L + r"ha+(?:[-]?ha+)+" + _WB_R, re.IGNORECASE)
_LAUGH_HE_RX = re.compile(_WB_L + r"hee?(?:[-]?hee?)+" + _WB_R, re.IGNORECASE)
_LAUGH_HO_RX = re.compile(_WB_L + r"ho+(?:[-]?ho+)+" + _WB_R, re.IGNORECASE)
_LAUGH_HI_RX = re.compile(_WB_L + r"hi+(?:[-]?hi+)+" + _WB_R, re.IGNORECASE)
_LAUGH_ANIME_RX = re.compile(_WB_L + r"(?:ku(?:[-]?ku)+|ke(?:[-]?ke)+|fu(?:[-]?fu)+|kh(?:[-]?kh)+)" + _WB_R, re.IGNORECASE)

_CRY_WU_RX = re.compile(_WB_L + r"wu+(?:[-\s]?wu+)+" + _WB_R, re.IGNORECASE)
_CRY_WAH_RX = re.compile(_WB_L + r"(?:(?:u|b)?wa{2,}h+|(?:u|b)?wa+h{2,})" + _WB_R, re.IGNORECASE)
_CRY_BOOHOO_RX = re.compile(_WB_L + r"boo+[-\s]?hoo+" + _WB_R, re.IGNORECASE)
_CRY_SOB_RX = re.compile(_WB_L + r"sob(?:[-\s]+sob)+" + _WB_R, re.IGNORECASE)
_CRY_SNIFF_RX = re.compile(_WB_L + r"sniff(?:[-\s]+sniff)+" + _WB_R, re.IGNORECASE)
_CRY_HIC_RX = re.compile(_WB_L + r"hic(?:[-\s]+hic)+" + _WB_R, re.IGNORECASE)

_STRETCH_AH_RX = re.compile(_WB_L + r"(?:a{2,}h{2,}|a{3,}h*|ah{3,})" + _WB_R, re.IGNORECASE)
_STRETCH_OH_RX = re.compile(_WB_L + r"(?:o{2,}h{2,}|o{3,}h+|oh{3,})" + _WB_R, re.IGNORECASE)
_STRETCH_UH_RX = re.compile(_WB_L + r"(?:u{2,}h{2,}|u{3,}h+|uh{3,})" + _WB_R, re.IGNORECASE)
_STRETCH_EH_RX = re.compile(_WB_L + r"(?:e{2,}h{2,}|e{3,}h+|eh{3,})" + _WB_R, re.IGNORECASE)
_STRETCH_COMMON_RX = re.compile(_WB_L + r"(no{3,}|sto{3,}p|he{3,}lp|ple{3,}ase|wh+y{3,})" + _WB_R, re.IGNORECASE)
_STRETCH_WORD_RX = re.compile(_WB_L + r"[A-Za-z]*([A-Za-z])\1{2,}[A-Za-z]*" + _WB_R)


def _cap_like(src, rep):
    return (rep[:1].upper() + rep[1:]) if (src and src[:1].isupper()) else rep


def _repeat_laugh(src, unit, syl_rx):
    n = len(re.findall(syl_rx, src, re.IGNORECASE))
    rep = ", ".join([unit] * (2 if n <= 2 else 3))
    return _cap_like(src, rep)


def _collapse_stretched_word(m):
    w = m.group(0)
    if w == "III":
        return w
    def _rep_run(rm):
        ch = rm.group(1)
        return (ch * 2) if ch.lower() in ("e", "o") else ch
    return re.sub(r"([A-Za-z])\1{2,}", _rep_run, w)


def apply_sayable(text):
    if not text:
        return text
    text = _LEVEL_RX.sub(lambda m: "Level " if m.group(0)[:1].isupper() else "level ", text)

    def one(m):
        w = m.group(1)
        r = SAYABLE.get(w.lower(), w)
        return _cap_like(w, r)
    text = _SAYABLE_RX.sub(one, text)

    # Laughs (evil/prefixed first, then plain unbroken/hyphenated laughs)
    text = _LAUGH_MWA_RX.sub(lambda m: _cap_like(m.group(0), "mwa ha ha"), text)
    text = _LAUGH_BWA_RX.sub(lambda m: _cap_like(m.group(0), "bwa ha ha"), text)
    text = _LAUGH_GA_RX.sub(lambda m: _cap_like(m.group(0), "ga ha ha"), text)
    text = _LAUGH_HA_RX.sub(lambda m: _repeat_laugh(m.group(0), "ha", r"ha+"), text)
    text = _LAUGH_HE_RX.sub(lambda m: _repeat_laugh(m.group(0), "heh", r"hee?"), text)
    text = _LAUGH_HO_RX.sub(lambda m: _repeat_laugh(m.group(0), "ho", r"ho+"), text)
    text = _LAUGH_HI_RX.sub(lambda m: _repeat_laugh(m.group(0), "hee", r"hi+"), text)
    text = _LAUGH_ANIME_RX.sub(lambda m: _repeat_laugh(m.group(0), "heh", r"ku|ke|fu|kh"), text)

    # Crying, sobbing & wailing
    text = _CRY_WU_RX.sub(lambda m: _cap_like(m.group(0), "boo hoo"), text)
    text = _CRY_WAH_RX.sub(lambda m: _cap_like(m.group(0), "wah"), text)
    text = _CRY_BOOHOO_RX.sub(lambda m: _cap_like(m.group(0), "boo hoo"), text)
    text = _CRY_SOB_RX.sub(lambda m: _cap_like(m.group(0), "sob, sob"), text)
    text = _CRY_SNIFF_RX.sub(lambda m: _cap_like(m.group(0), "sniff, sniff"), text)
    text = _CRY_HIC_RX.sub(lambda m: _cap_like(m.group(0), "hic, hic"), text)

    # Stretched interjections & stretched letters
    text = _STRETCH_AH_RX.sub(lambda m: _cap_like(m.group(0), "ah"), text)
    text = _STRETCH_OH_RX.sub(lambda m: _cap_like(m.group(0), "oh"), text)
    text = _STRETCH_UH_RX.sub(lambda m: _cap_like(m.group(0), "uh"), text)
    text = _STRETCH_EH_RX.sub(lambda m: _cap_like(m.group(0), "eh"), text)
    def _common_stretch(m):
        w = m.group(1)
        wl = w.lower()
        if wl.startswith("no"):
            return _cap_like(w, "no")
        if wl.startswith("sto"):
            return _cap_like(w, "stop")
        if wl.startswith("he"):
            return _cap_like(w, "help")
        if wl.startswith("ple"):
            return _cap_like(w, "please")
        return _cap_like(w, "why")
    text = _STRETCH_COMMON_RX.sub(_common_stretch, text)
    text = _STRETCH_WORD_RX.sub(_collapse_stretched_word, text)
    return text


def speak_text(slug, text, use_auto=True, extra=None):
    """The text exactly as it is given to the speech engine: name pronunciations, then the sayable sounds."""
    return apply_sayable(apply_pron(slug, text, use_auto, extra))


# Try uses this sentence, with the name in it twice (once with 's), so a name is heard in a sentence like in the book.
CARRIER = "This is %s. Then %s's voice said hello."


# ---------------------------------------------------------------- chapters

_SKIP_SPEECH = re.compile(r"^[\W_]*$")


def use_original(slug):
    """1.4.0: per-book setting "Read the original text (no polishing)" (project settings: listen_original)."""
    proj = P.load_project(slug) or {}
    return bool((proj.get("settings") or {}).get("listen_original"))


def set_original(slug, on):
    P.update_settings(slug, {"listen_original": bool(on)})
    return use_original(slug)


def _source_of(ch, mode):
    """"polished" / "original" for one chapter, or None when it cannot be read in this mode."""
    if mode == "original":
        return "original"
    if ch.get("status") == "done":
        return "polished"
    return "original" if mode == "fill" else None


def _mode(slug, mode=None):
    """mode: "original" (all chapters, original text), "polished" (polished chapters only, the old behaviour) or
    "fill" (polished text where there is one, else the original - offered by Export audiobook). Default: the setting."""
    if mode in ("original", "polished", "fill"):
        return mode
    return "original" if use_original(slug) else "polished"


def _title_of(ch, src):
    if src == "polished":
        return ch.get("polished_title") or ch.get("title") or ("Chapter %s" % ch["num"])
    return ch.get("title") or ("Chapter %s" % ch["num"])


def done_chapters(slug, mode=None):
    """The chapters that can be read aloud: polished ones, or (1.4.0, original-text mode) every chapter."""
    mode = _mode(slug, mode)
    proj = P.load_project(slug) or {}
    out = []
    for c in proj.get("chapters", []):
        src = _source_of(c, mode)
        if src:
            num = int(c["num"])
            title = _title_of(c, src)
            path = P.pol_path(slug, num) if src == "polished" else P.src_path(slug, num)
            try:
                st = path.stat()
                sig = "%d:%d:%s" % (st.st_mtime_ns, st.st_size, title)
            except OSError:
                sig = title
            out.append({"num": num, "title": title, "source": src, "sig": sig})
    return out


def chapter_paras(slug, num, mode=None):
    mode = _mode(slug, mode)
    proj = P.load_project(slug) or {}
    ch = next((c for c in proj.get("chapters", []) if int(c["num"]) == int(num)), None)
    src = _source_of(ch, mode) if ch else None
    if not src:
        raise KeyError(num)
    title = (ch.get("polished_title") or ch.get("title") or "") if src == "polished" else (ch.get("title") or "")
    head = "Chapter %d. %s" % (int(num), title) if title else "Chapter %d" % int(num)
    path = P.pol_path(slug, num) if src == "polished" else P.src_path(slug, num)
    paras = [head] + P.split_paragraphs(P.read_text(path))
    return title, paras


def _wav(samples, sr):
    import numpy as np
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


def _silence(sec=0.25, sr=24000):
    import numpy as np
    return _wav(np.zeros(int(sr * sec), dtype="float32"), sr)


def pad_tail(samples, sr, pad=TAIL_PAD_SEC):
    """Trim the silent tail after the last sound (keeping TAIL_KEEP_SEC of it), then add pad seconds of silence."""
    import numpy as np
    x = np.asarray(samples, dtype="float32").reshape(-1)
    peak = float(np.max(np.abs(x))) if x.size else 0.0
    if peak > 0:
        loud = np.nonzero(np.abs(x) > max(0.003, peak * 0.01))[0]
        if loud.size:
            x = x[:min(x.size, int(loud[-1]) + 1 + int(sr * TAIL_KEEP_SEC))]
    return np.concatenate([x, np.zeros(int(sr * pad), dtype="float32")])


def synth(text, voice, speed):
    key = (text, voice, speed)
    hit = _cache_get(key)
    if hit is not None:
        return hit
    if not _SYN_SEM.acquire(timeout=30):
        raise TimeoutError("Speech engine is busy with other paragraphs. Wait a moment and try again.")
    try:
        hit = _cache_get(key)
        if hit is not None:
            return hit
        k = get_engine()
        with _SYN_LOCK:
            hit = _cache_get(key)
            if hit is not None:
                return hit
            lang = "en-gb" if voice.startswith("b") else "en-us"
            samples, sr = k.create(text, voice=voice, speed=speed, lang=lang)
            data = _wav(pad_tail(samples, sr), sr)
        _cache_put(key, data)
        return data
    except Exception as e:
        if _is_mem_error(e):
            clear_caches()
            gc.collect()
            raise MemoryError("The computer ran low on memory while generating speech. Audio cache was cleared — wait a moment and press Play again.")
        raise
    finally:
        _SYN_SEM.release()


# ---------------------------------------------------------------- routes

def _slug_ok(slug):
    try:
        if not P.load_project(slug):
            abort(404)
    except ValueError:
        abort(404)


@bp.get("/listen/static/<name>")
def static_file(name):
    if name not in ("listen_tab.js", "listen_tab.css"):
        abort(404)
    return send_from_directory(current_app.template_folder, name, max_age=0)


@bp.get("/api/listen/status")
def api_status():
    return jsonify({"engine": engine_status(), "voices": [{"id": v, "label": l} for v, l in VOICES]})


@bp.get("/api/projects/<slug>/listen")
def api_overview(slug):
    _slug_ok(slug)
    return jsonify({"chapters": done_chapters(slug), "state": load_state(slug), "engine": engine_status(),
                    "original": use_original(slug)})


@bp.post("/api/projects/<slug>/listen/source")
def api_source(slug):
    """1.4.0: turn "Read the original text (no polishing)" on or off for this book."""
    _slug_ok(slug)
    d = request.get_json(silent=True) or {}
    on = set_original(slug, bool(d.get("original")))
    P.log_event("listen: %s reads the %s text" % (slug, "original" if on else "polished"))
    return jsonify({"ok": True, "original": on, "chapters": done_chapters(slug)})


@bp.post("/api/projects/<slug>/listen/state")
def api_state(slug):
    _slug_ok(slug)
    return jsonify({"ok": True, "state": save_state(slug, request.get_json(silent=True) or {})})


@bp.get("/api/projects/<slug>/listen/chapter/<int:num>")
def api_chapter(slug, num):
    _slug_ok(slug)
    try:
        title, paras = chapter_paras(slug, num)
    except KeyError:
        return jsonify({"ok": False, "error": "chapter %d is not polished yet (turn on \"Read the original text\" to hear it unpolished)" % num}), 404
    return jsonify({"ok": True, "num": num, "title": title, "paras": paras})


@bp.get("/api/projects/<slug>/listen/audio")
def api_audio(slug):
    _slug_ok(slug)
    try:
        num, i = int(request.args.get("ch")), int(request.args.get("i"))
        speed = round(max(0.5, min(float(request.args.get("speed") or 1.0), 2.0)), 2)
    except (TypeError, ValueError):
        abort(400)
    voice = request.args.get("voice") or DEFAULT_STATE["voice"]
    if voice not in VOICE_IDS:
        voice = DEFAULT_STATE["voice"]
    try:
        _, paras = chapter_paras(slug, num)
    except KeyError:
        abort(404)
    if i < 0 or i >= len(paras):
        abort(404)
    text = paras[i]
    if _SKIP_SPEECH.match(text) or P.is_ellipsis_line(text):
        data = _silence(0.6)
    else:
        text = speak_text(slug, text, request.args.get("auto", "1") != "0")
        try:
            data = synth(text, voice, speed)
        except (MemoryError, TimeoutError) as e:
            return jsonify({"ok": False, "error": str(e)}), 503
        except Exception as e:
            if _is_mem_error(e):
                clear_caches()
                gc.collect()
                return jsonify({"ok": False, "error": "The computer ran low on memory while generating speech. Audio cache was cleared — wait a moment and press Play again."}), 503
            return jsonify({"ok": False, "error": str(e)}), 500
    return Response(data, mimetype="audio/wav", headers={"Cache-Control": "no-store"})


@bp.get("/api/projects/<slug>/listen/pronunciation")
def api_pron(slug):
    _slug_ok(slug)
    auto = auto_names(slug)
    return jsonify({"entries": load_pron(slug), "auto": [{"name": n, "say": s} for n, s in auto.items()]})


@bp.post("/api/projects/<slug>/listen/pronunciation")
def api_pron_save(slug):
    _slug_ok(slug)
    d = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "entries": save_pron(slug, d.get("entries"))})


@bp.post("/api/projects/<slug>/listen/pronunciation/clean")
def api_pron_clean(slug):
    _slug_ok(slug)
    res = clean_pron(slug)
    return jsonify({"ok": True, "entries": res["entries"], "removed": res["removed"], "flagged": res["flagged"]})


@bp.post("/api/listen/preview")
def api_preview():
    """Try button. With a name: the name goes through the same text steps as the reader (saved list + the typed,
    maybe unsaved row + automatic names + sayable sounds) inside a short carrier sentence. The spoken text comes back
    in the X-Spoken-Text header. Without a name: speaks the given text as it is."""
    d = request.get_json(silent=True) or {}
    voice = d.get("voice") if d.get("voice") in VOICE_IDS else DEFAULT_STATE["voice"]
    spoken, spelled = None, []
    name = str(d.get("name") or "").strip()[:80]
    if name:
        say = str(d.get("say") or "").strip()[:120]
        slug = str(d.get("slug") or "")
        try:
            slug = slug if slug and P.load_project(slug) else None
        except ValueError:
            slug = None
        use_auto = d.get("auto", True) not in (False, 0, "0", "false")
        text = speak_text(slug, CARRIER % (name, name), use_auto, extra=[(name, say)])[:600]
        spoken = text
        spelled = [w for w in re.findall(r"[A-Za-z]+", say) if looks_spelled_out(w)]
    else:
        text = str(d.get("text") or "")[:400].strip() or "Hello."
    try:
        speed = round(max(0.5, min(float(d.get("speed") or 1.0), 2.0)), 2)
        data = synth(text, voice, speed)
    except (MemoryError, TimeoutError) as e:
        return jsonify({"ok": False, "error": str(e)}), 503
    except Exception as e:
        if _is_mem_error(e):
            clear_caches()
            gc.collect()
            return jsonify({"ok": False, "error": "The computer ran low on memory while generating speech. Audio cache was cleared — wait a moment and try again."}), 503
        return jsonify({"ok": False, "error": str(e)}), 500
    headers = {"Cache-Control": "no-store"}
    if spoken is not None:
        headers["X-Spoken-Text"] = quote(spoken)
        if spelled:
            headers["X-Spelled-Out"] = quote(", ".join(spelled))
    return Response(data, mimetype="audio/wav", headers=headers)


def warm_up():
    """Load the model in the background so the first Play is quick."""
    def _go():
        time.sleep(3)
        try:
            if engine_status()["ok"]:
                get_engine()
        except Exception:
            pass
    threading.Thread(target=_go, daemon=True).start()


def register(app):
    app.register_blueprint(bp)
    warm_up()
