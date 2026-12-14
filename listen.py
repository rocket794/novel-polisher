"""listen.py - Listen tab for Novel Polisher: offline text-to-speech with Kokoro (kokoro-onnx, CPU).

Reads polished chapters aloud paragraph by paragraph. Model files live in a "tts_models" folder next to
app.py / NovelPolisher.exe. Per-project files (created only when used): listen_state.json (where she stopped)
and pronunciation.json (how names are spoken). The chapter text itself is never changed.
"""
import importlib
import io
import re
import threading
import time
import wave
from collections import OrderedDict
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, request, send_from_directory, Response

import polisher as P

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
_CACHE = OrderedDict()
_CACHE_MAX = 80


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
            out.append({"name": str(e["name"]).strip(), "say": str(e.get("say") or "").strip()})
    return out


def save_pron(slug, entries):
    clean, seen = [], set()
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        n, s = str(e.get("name") or "").strip(), str(e.get("say") or "").strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            clean.append({"name": n, "say": s})
    P.write_json(_pron_path(slug), {"entries": clean})
    _CACHE.clear()
    return clean


# ---------------------------------------------------------------- pinyin names -> English-style spelling

_INITIALS = {"b": "b", "p": "p", "m": "m", "f": "f", "d": "d", "t": "t", "n": "n", "l": "l", "g": "g", "k": "k", "h": "h",
             "j": "j", "q": "ch", "x": "sh", "zh": "j", "ch": "ch", "sh": "sh", "r": "r", "z": "dz", "c": "ts", "s": "s", "": ""}
_FINALS = {"a": "ah", "o": "aw", "e": "uh", "ai": "eye", "ei": "ay", "ao": "ow", "ou": "oh", "an": "ahn", "en": "un",
           "ang": "ahng", "eng": "ung", "ong": "oong", "er": "ar", "i": "ee", "ia": "yah", "ie": "yeh", "iao": "yow",
           "iu": "yoh", "ian": "yen", "in": "een", "iang": "yahng", "ing": "ing", "iong": "yoong", "u": "oo", "ua": "wah",
           "uo": "waw", "uai": "wye", "ui": "way", "uan": "wahn", "un": "wun", "uang": "wahng", "ue": "yweh", "v": "yoo"}
_PALATAL_U = {"u": "yoo", "uan": "ywen", "un": "yoon", "ue": "yweh"}
_ZERO = {"yi": "ee", "ya": "yah", "ye": "yeh", "yao": "yow", "you": "yoh", "yan": "yen", "yin": "een", "yang": "yahng",
         "ying": "ying", "yong": "yoong", "yu": "yoo", "yue": "yweh", "yuan": "ywen", "yun": "yoon", "wu": "woo",
         "wa": "wah", "wo": "waw", "wai": "wye", "wei": "way", "wan": "wahn", "wen": "wun", "wang": "wahng", "weng": "wung",
         "a": "ah", "o": "aw", "e": "uh", "ai": "eye", "ei": "ay", "ao": "ow", "ou": "oh", "an": "ahn", "en": "un",
         "ang": "ahng", "eng": "ung", "er": "ar"}
_ENGLISH = {"long", "fan", "man", "men", "ran", "hang", "sang", "tang", "bin", "pin", "tin", "din", "gin", "hen", "pen",
            "ten", "den", "ban", "can", "pan", "wan", "ken", "he", "she", "me", "an", "in", "a", "o", "e", "bo", "mo",
            "lady", "sister", "brother", "young", "master", "miss", "mrs", "mr", "old", "big", "little", "the", "of",
            "king", "sing", "ding", "ping", "wing", "bang", "gang", "lane", "line", "chin", "shin", "sun", "gun", "run",
            "nun", "bun", "fun", "tea", "die", "tie", "lie", "pie", "hue", "cue", "sue", "bay", "may", "say", "way",
            "gay", "hay", "lay", "pay", "ray", "say", "you", "yang", "ah", "oh", "ha", "la", "ma", "pa", "na", "da"}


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
            if fin == "i" and ini in ("z", "c", "s"):
                fe = "uh"
            elif fin == "i" and ini in ("zh", "ch", "sh", "r"):
                fe = "r"
            if fin in ("v",) and ini not in ("n", "l"):
                continue
            out[ini + fin] = ie + fe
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


def respell(word):
    """'Xiao' -> 'Shyow', 'Lingran' -> 'Ling-rahn'. None if the word is not plain pinyin."""
    if not word or not word[0].isupper() or not word.isalpha() or word.lower() in _ENGLISH:
        return None
    segs = _segment(word)
    if not segs:
        return None
    out = "-".join(_SYL[s] for s in segs)
    return out[:1].upper() + out[1:]


def auto_names(slug):
    gl = P.load_glossary(slug)
    names = [c.get("target") or c.get("name") for c in gl.get("characters", [])]
    out = OrderedDict()
    for n in names:
        for tok in re.findall(r"[A-Za-z]+", str(n or "")):
            r = respell(tok)
            if r and tok not in out:
                out[tok] = r
    return out


def apply_pron(slug, text, use_auto):
    pairs = [(e["name"], e["say"]) for e in load_pron(slug) if e.get("say")]
    explicit = {n.lower() for n, _ in pairs}
    if use_auto:
        pairs += [(n, s) for n, s in auto_names(slug).items() if n.lower() not in explicit]
    pairs.sort(key=lambda p: -len(p[0]))
    for name, say in pairs:
        text = re.sub(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(name), say, text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------- chapters

_SKIP_SPEECH = re.compile(r"^[\W_]*$")


def done_chapters(slug):
    proj = P.load_project(slug) or {}
    return [{"num": int(c["num"]), "title": c.get("polished_title") or c.get("title") or ("Chapter %s" % c["num"])}
            for c in proj.get("chapters", []) if c.get("status") == "done"]


def chapter_paras(slug, num):
    proj = P.load_project(slug) or {}
    ch = next((c for c in proj.get("chapters", []) if int(c["num"]) == int(num)), None)
    if not ch or ch.get("status") != "done":
        raise KeyError(num)
    title = ch.get("polished_title") or ch.get("title") or ""
    head = "Chapter %d. %s" % (int(num), title) if title else "Chapter %d" % int(num)
    paras = [head] + P.split_paragraphs(P.read_text(P.pol_path(slug, num)))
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
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    k = get_engine()
    with _SYN_LOCK:
        if key in _CACHE:
            return _CACHE[key]
        lang = "en-gb" if voice.startswith("b") else "en-us"
        samples, sr = k.create(text, voice=voice, speed=speed, lang=lang)
        data = _wav(pad_tail(samples, sr), sr)
    _CACHE[key] = data
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return data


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
    return jsonify({"chapters": done_chapters(slug), "state": load_state(slug), "engine": engine_status()})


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
        return jsonify({"ok": False, "error": "chapter %d is not polished yet" % num}), 404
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
        text = apply_pron(slug, text, request.args.get("auto", "1") != "0")
        try:
            data = synth(text, voice, speed)
        except Exception as e:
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


@bp.post("/api/listen/preview")
def api_preview():
    d = request.get_json(silent=True) or {}
    voice = d.get("voice") if d.get("voice") in VOICE_IDS else DEFAULT_STATE["voice"]
    text = str(d.get("text") or "")[:400].strip() or "Hello."
    try:
        speed = round(max(0.5, min(float(d.get("speed") or 1.0), 2.0)), 2)
        data = synth(text, voice, speed)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return Response(data, mimetype="audio/wav", headers={"Cache-Control": "no-store"})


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
