"""polisher.py - Ollama client, per-book resumable project store, background polish worker and glossary (stdlib only)."""
import hashlib
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import epub_io
import wordcheck

APP_DIR = Path(__file__).resolve().parent
PROJECTS_DIR = APP_DIR / "projects"
EXPORTS_DIR = APP_DIR / "exports"
UPLOADS_DIR = APP_DIR / "uploads"
PROMPTS_PATH = APP_DIR / "prompts.json"

_LOCK = threading.RLock()

# ---------------------------------------------------------------- Windows-safe file I/O


def _retry_io(fn, tries=12):
    last = None
    for i in range(tries):
        try:
            return fn()
        except FileNotFoundError:
            raise
        except (PermissionError, OSError) as e:
            last = e
            time.sleep(min(0.05 * (2 ** i), 0.6))
    raise last


def write_text(path, text):
    path = Path(path)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            _retry_io(lambda: os.replace(tmp, path))
        except BaseException:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise


def read_text(path, default=""):
    path = Path(path)
    with _LOCK:
        if not path.exists():
            return default
        def _r():
            with open(path, encoding="utf-8") as fh:
                return fh.read()
        return _retry_io(_r)


def write_json(path, obj):
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


def read_json(path, default=None):
    with _LOCK:
        t = read_text(path, None)
        if t is None:
            return default
        try:
            return json.loads(t)
        except ValueError:
            return default


def load_prompts():
    return read_json(PROMPTS_PATH, {}) or {}


def fill(template, values):
    """Replace {key} for known keys only (leaves JSON braces and unknown keys alone)."""
    def rep(m):
        k = m.group(1)
        return str(values[k]) if k in values else m.group(0)
    return re.sub(r"\{(\w+)\}", rep, template or "")


# ---------------------------------------------------------------- Ollama

def ollama_models(url="http://127.0.0.1:11434", timeout=10):
    req = urllib.request.Request(url.rstrip("/") + "/api/tags")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    out = []
    for m in data.get("models", []):
        out.append({"name": m.get("name") or m.get("model"), "size": m.get("size", 0),
                    "params": (m.get("details") or {}).get("parameter_size", "")})
    out.sort(key=lambda x: (x["name"] or "").lower())
    return out


def ollama_chat(settings, system, user, fmt=None, temperature=None, think=None, model=None):
    """think: None = do not send it (the model's default); True/False, or "low"/"medium"/"high" for models that take a
    level (gpt-oss). model overrides settings["model"] (the glossary review can use another model than the polisher)."""
    url = (settings.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
    body = {
        "model": model or settings.get("model"),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "stream": False,
        "options": {"temperature": float(settings.get("temperature", 0.4) if temperature is None else temperature),
                    "num_ctx": int(settings.get("num_ctx", 16384))},
    }
    if settings.get("keep_alive"):
        body["keep_alive"] = settings["keep_alive"]
    if fmt:
        body["format"] = fmt
    if think is not None:
        body["think"] = think
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=float(settings.get("timeout_sec", 900))) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    content = ((data.get("message") or {}).get("content") or "")
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S | re.I)
    return content.strip(), data.get("done_reason") or ""


def ollama_show(url, model, timeout=15):
    """/api/show for one model (capabilities, details). {} when Ollama does not answer."""
    try:
        req = urllib.request.Request((url or "http://127.0.0.1:11434").rstrip("/") + "/api/show",
                                     data=json.dumps({"model": model}).encode("utf-8"), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")) or {}
    except Exception:
        return {}


def thinking_mode(url, model):
    """What to send as "think" for this model: "high" for models that take a level (gpt-oss), True for other thinking
    models (Ollama capability "thinking": qwen3, deepseek-r1, magistral ...), None for models that cannot think."""
    name = str(model or "").lower()
    if "gpt-oss" in name:
        return "high"
    caps = [str(c).lower() for c in (ollama_show(url, model).get("capabilities") or [])]
    return True if "thinking" in caps else None


# ---------------------------------------------------------------- text helpers

def words(s):
    return epub_io.text_words(s)


def split_paragraphs(text):
    return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]


def chunk_text(text, max_words):
    """Split text on paragraph boundaries into balanced chunks of roughly <= max_words."""
    paras = split_paragraphs(text)
    total = sum(words(p) for p in paras)
    max_words = max(200, int(max_words or 1400))
    if total <= max_words or len(paras) < 2:
        return ["\n\n".join(paras)]
    n = int(math.ceil(total / float(max_words)))
    target = total / float(n)
    chunks, cur, cw = [], [], 0
    for p in paras:
        pw = words(p)
        if cur and cw + pw / 2.0 > target and len(chunks) < n - 1:
            chunks.append(cur)
            cur, cw = [], 0
        cur.append(p)
        cw += pw
    if cur:
        chunks.append(cur)
    out = []
    for c in chunks:
        while c and c[0] == epub_io.SCENE_BREAK and out:
            out[-1].append(c.pop(0))
        if c:
            out.append(c)
    return ["\n\n".join(c) for c in out]


ELLIPSIS_LINE_RE = re.compile(r"^[\s.\u2026\u22ef\u00b7]*[\u2026\u22ef.][\s.\u2026\u22ef\u00b7]*$")


def is_ellipsis_line(line):
    """True for a line that is only an ellipsis, e.g. '...', '\u2026', '. . .' (TTS stumbles on these)."""
    s = (line or "").strip().strip("\"'\u201c\u201d\u2018\u2019").strip()
    if not s or not ELLIPSIS_LINE_RE.match(s):
        return False
    return "\u2026" in s or "\u22ef" in s or s.count(".") >= 3


def clean_model_text(text, prompts):
    t = (text or "").replace("\r\n", "\n").strip()
    t = "\n".join(ln for ln in t.split("\n") if not is_ellipsis_line(ln))
    t = re.sub(r"^\s*(<<<SOURCE|SOURCE>>>|<<<|>>>)\s*$", "", t, flags=re.M)
    t = re.sub(r"^\s*\x60{3}[a-z]*\s*$", "", t, flags=re.M)
    for pat in prompts.get("strip_preambles", []):
        try:
            if pat.startswith("\\n"):
                t = re.sub(pat, "\n", t, flags=re.I | re.S).strip()
            else:
                t = re.sub(pat, "", t, count=1, flags=re.I).strip()
        except re.error:
            pass
    paras = []
    for p in re.split(r"\n\s*\n", t):
        p = p.strip()
        if not p:
            continue
        p = re.sub(r"^#{1,6}\s+", "", p)
        p = re.sub(r"\*\*(.+?)\*\*", r"\g<1>", p)
        if re.fullmatch(r"\[\[\s*SCENE[_ ]BREAK\s*\]\]", p, flags=re.I) or epub_io.is_scene_line(p):
            if paras and paras[-1] != epub_io.SCENE_BREAK:
                paras.append(epub_io.SCENE_BREAK)
            continue
        lines = [ln.strip() for ln in p.split("\n") if ln.strip()]
        if len(lines) > 1 and all(len(ln) < 400 for ln in lines) and sum(1 for ln in lines if ln[:1] in "\"\u201c'") >= 2:
            paras.extend(lines)
        else:
            paras.append(" ".join(lines))
    while paras and paras[0] == epub_io.SCENE_BREAK:
        paras.pop(0)
    while paras and paras[-1] == epub_io.SCENE_BREAK:
        paras.pop()
    return "\n\n".join(paras)


# ---------------------------------------------------------------- glossary

def empty_glossary():
    return {"characters": [], "terms": []}


# ---- gender timeline: a character's gender/pronouns can change during the story (transformation, reveal)
# gender/pronouns on the entry are the BASE (valid before the first change); "gender_changes" is a list of
# {"from_chapter", "gender", "pronouns", "note", "auto"} sorted by chapter. Entries without it work exactly as before.
GT_GENDERS = ("male", "female", "nonbinary", "other")
GT_SYNONYMS = {"male": "male", "man": "male", "boy": "male", "m": "male", "female": "female", "woman": "female",
               "girl": "female", "f": "female", "nonbinary": "nonbinary", "non-binary": "nonbinary", "neutral": "nonbinary",
               "enby": "nonbinary", "other": "other"}
GT_DEFAULT_PRONOUNS = {"male": "he/him", "female": "she/her", "nonbinary": "they/them"}
GT_FLIP_GAP = 5      # a change back to the previous gender sooner than this many chapters after a change is ignored
GT_MAX_AUTO = 8      # most automatic changes recorded for one character
GT_DEFAULTS = {
    "rule": "NOTE: some characters below change gender during the story (marked in their line). For them use exactly the pronouns given for THIS chapter and never 'correct' them back to an earlier gender; this overrides any instruction about fixing pronouns.",
    "at_change": "{old_gender} until {until}; becomes {new_gender} in THIS chapter: {old_pronouns} before the change, {new_pronouns} from the change on; mixed pronouns around the change can be correct",
    "after_change": "formerly {old_gender}, changed in chapter {from_chapter}; always {new_pronouns} now",
    "extract_rule": "Optional gender change: add a \"gender_change\" object to a character ONLY when THIS chapter clearly and explicitly shows that the character's body or gender really changes (a transformation, body swap, curse, rebirth as the other sex) or plainly reveals that the character's gender is not what the story said before (for example a disguise is removed). Shape: {\"gender\": \"male|female|nonbinary|other\", \"pronouns\": \"he/him|she/her|they/them\", \"kind\": \"transformation|reveal\", \"in_this_chapter\": true, \"evidence\": \"short quote or phrase from this chapter that shows it\"}. Never use it for machine-translation pronoun mistakes, for a character who is merely mistaken for or called the other gender, for a disguise that is still in place, for dreams, jokes, hypotheticals or events only mentioned from long ago, or to correct a gender you misjudged (use the normal gender field for that). If nothing like that happens in this chapter, leave gender_change out.",
}


def _gt_text(prompts, key):
    sec = (prompts or {}).get("gender_timeline")
    v = sec.get(key) if isinstance(sec, dict) else None
    return v if isinstance(v, str) else GT_DEFAULTS[key]


def _norm_gender(g):
    g = re.sub(r"\s+", " ", str(g or "").strip().lower())
    return GT_SYNONYMS.get(g, "")


def _norm_pron(p, gender):
    p = re.sub(r"\s+", "", str(p or "").strip().lower())[:30]
    return p or GT_DEFAULT_PRONOUNS.get(gender, "")


def clean_gender_changes(lst):
    """Valid timeline entries only, one per chapter (the last one wins), sorted by chapter."""
    out = {}
    for x in lst if isinstance(lst, list) else []:
        if not isinstance(x, dict):
            continue
        try:
            fc = int(x.get("from_chapter"))
        except (TypeError, ValueError):
            continue
        g = _norm_gender(x.get("gender"))
        if fc < 1 or not g:
            continue
        e = {"from_chapter": fc, "gender": g, "pronouns": _norm_pron(x.get("pronouns"), g)}
        if str(x.get("note") or "").strip():
            e["note"] = str(x["note"]).strip()[:160]
        if x.get("auto") is True:
            e["auto"] = True
        out[fc] = e
    return [out[k] for k in sorted(out)]


def _clean_pending(lst):
    out, seen = [], set()
    for e in clean_gender_changes(lst):
        k = "%d:%s" % (e["from_chapter"], e["gender"])
        if k not in seen:
            seen.add(k)
            e.pop("auto", None)
            out.append(e)
    return out[:6]


def _clean_dismissed(lst):
    out = []
    for k in lst if isinstance(lst, list) else []:
        k = str(k or "").strip().lower()
        if re.fullmatch(r"\d{1,6}:[a-z]{1,12}", k) and k not in out:
            out.append(k)
    return out[-60:]


def gender_state(c, chapter=None):
    """(current, previous, change) valid for a chapter. current/previous are {"gender","pronouns"};
    change is the timeline entry in force (None before the first change). chapter=None means the latest state."""
    cur = {"gender": str(c.get("gender") or "").strip(), "pronouns": str(c.get("pronouns") or "").strip()}
    prev, hit = None, None
    for ch in clean_gender_changes(c.get("gender_changes")):
        if chapter is not None and ch["from_chapter"] > chapter:
            break
        prev, cur, hit = cur, {"gender": ch["gender"], "pronouns": ch["pronouns"]}, ch
    return cur, prev, hit


def _pron_of(s):
    pr = (s.get("pronouns") or "").strip()
    return pr or GT_DEFAULT_PRONOUNS.get(_norm_gender(s.get("gender")), "")


def _gender_note(c, chapter, prompts):
    cur, prev, hit = gender_state(c, chapter)
    if not hit:
        return ""
    old = prev or {}
    vals = {"old_gender": (old.get("gender") or "").strip() or "a different gender", "new_gender": hit["gender"],
            "old_pronouns": _pron_of(old) or "the earlier pronouns", "new_pronouns": _pron_of(cur) or "the new pronouns",
            "from_chapter": hit["from_chapter"],
            "until": ("chapter %d" % (hit["from_chapter"] - 1)) if hit["from_chapter"] > 1 else "the change"}
    key = "at_change" if (chapter is not None and hit["from_chapter"] == chapter) else "after_change"
    return fill(_gt_text(prompts, key), vals).strip()


# 1.4.1: character names stay as written. On mum's PC the auto glossary had 232 terms whose source is a character's
# name with another target ("<name> -> Ninth Brother", "<nickname> -> <full name>"), because the extraction prompt asks
# for natural English renderings of terms and never said names are not terms; the polish prompt then rewrote the names.
# Code keeps such automatic terms out of the glossary and out of the polish prompt (the user's own terms are kept).

def name_letters(s):
    """Only the letters and digits, lower case: spacing, hyphens, apostrophes and case do not count."""
    return re.sub(r"[\W_]+", "", str(s or "").lower())


def character_names(gl):
    """Letters-only forms of every character name and alias in the glossary."""
    out = set()
    for c in (gl or {}).get("characters", []) or []:
        if not isinstance(c, dict):
            continue
        al = list(c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []
        for n in [c.get("name")] + al:
            k = name_letters(n)
            if len(k) >= 2:
                out.add(k)
    return out


def term_renames_character(t, names):
    """True when an automatic term maps a character's name to something else (a title, kinship word, nickname or another
    name). A pure spacing/case fix of the same name is allowed."""
    if not isinstance(t, dict) or not t.get("auto"):
        return False
    src, tgt = name_letters(t.get("source")), name_letters(t.get("target"))
    return bool(tgt) and src != tgt and src in names


def _term_in_text(term, text_lower):
    s = (term or "").strip().lower()
    if not s or len(s) < 2 or s not in text_lower:
        return False
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(s) + r"(?![a-z0-9_])", text_lower))


def glossary_summary(gl, settings, chapter=None, prompts=None, rule=True, text=None):
    """Glossary lines for a prompt. chapter = the chapter being polished: characters whose gender changes get the
    pronouns valid for THAT chapter (an early chapter keeps the old gender). chapter=None gives the latest state.
    1.5.4: when text is provided, prioritize every character (name/target/alias) and term (source/target) appearing
    in text first, then pad with top main-cast characters and terms up to the prompt cap."""
    maxc = int(settings.get("glossary_inject_max_characters", 60))
    maxt = int(settings.get("glossary_inject_max_terms", 60))
    order = lambda c: (0 if not c.get("auto") else 1, -int(c.get("seen", 1) or 1))
    corder = lambda c: (0 if c.get("gender_changes") else 1,) + order(c)
    all_chars = sorted(gl.get("characters", []), key=corder)
    names = character_names(gl)       # 1.4.1: automatic terms that rename a character are left out of the prompt
    all_terms = sorted([t for t in gl.get("terms", []) if not term_renames_character(t, names)], key=order)
    if text:
        tl = text.lower()
        matched_c, other_c = [], []
        for c in all_chars:
            forms = [c.get("name"), c.get("target")] + (list(c.get("aliases") or []) if isinstance(c.get("aliases"), list) else [])
            if any(_term_in_text(f, tl) for f in forms if f):
                matched_c.append(c)
            else:
                other_c.append(c)
        pad_c = max(0, min(maxc - len(matched_c), 10))
        chars = matched_c + other_c[:pad_c]

        matched_t, other_t = [], []
        for t in all_terms:
            if _term_in_text(t.get("source"), tl) or _term_in_text(t.get("target"), tl):
                matched_t.append(t)
            else:
                other_t.append(t)
        pad_t = max(0, min(maxt - len(matched_t), 10))
        terms = matched_t + other_t[:pad_t]
    else:
        chars = all_chars[:maxc]
        terms = all_terms[:maxt]
    lines, changing = [], False
    for c in chars:
        bits = [(c.get("name") or "").strip()]
        cur, _prev, _hit = gender_state(c, chapter)
        pr = _pron_of(cur)
        if pr:
            bits.append(pr)
        if (c.get("target") or "").strip():
            bits.append("call: " + c["target"].strip())
        als = [str(a).strip() for a in (c.get("aliases") or []) if str(a or "").strip()] if isinstance(c.get("aliases"), list) else []
        if als:
            bits.append("also called: " + ", ".join(als[:6]))
        if (c.get("notes") or "").strip():
            bits.append(c["notes"].strip()[:120])
        gnote = _gender_note(c, chapter, prompts)
        if gnote:
            bits.append(gnote)
            changing = True
        if bits[0]:
            lines.append("- " + " | ".join(bits))
    for t in terms:
        if (t.get("source") or "").strip():
            s = "- term: %s -> %s" % (t["source"].strip(), (t.get("target") or t["source"]).strip())
            if (t.get("notes") or "").strip():
                s += " (" + t["notes"].strip()[:100] + ")"
            lines.append(s)
    if rule and changing:
        r = _gt_text(prompts, "rule").strip()
        if r:
            lines.insert(0, r)
    return "\n".join(lines)


def _key(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# ---------------------------------------------------------------- 1.4.3: aliases (other names of one character)
# Root cause of the 1,680-entry character list on mum's PC: extraction listed every nickname, short name and title form
# ("Aran", "Ah Ran", "Miss Murong", "Brother Jiu") as its own character, and the only way to fold one into its character
# was a review "merge". A character now carries its other names in "aliases": extraction attaches them (aliases /
# alias_of), the Glossary tab shows and edits them, "Merge into..." moves a row into another character, and the review
# suggests "Add as alias of X". The polish prompt lists them ("also called"), so the book's wording is never changed.
MAX_ALIASES = 40


def alias_list(v, name=None):
    """A clean alias list from a list or a comma-separated string: trimmed, at most 60 characters each, no duplicates
    (case and spacing ignored), and not the character's own name."""
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, (list, tuple)):
        return []
    out, have = [], {_key(name)} if name else set()
    for a in v:
        a = re.sub(r"\s+", " ", str(a or "")).strip()[:60]
        if a and _key(a) not in have:
            have.add(_key(a))
            out.append(a)
    return out[:MAX_ALIASES]


_TITLE_M = {"mr", "mister", "brother", "uncle", "grandpa", "grandfather", "sir", "lord", "father", "dad", "prince", "king",
            "emperor", "husband", "master", "gentleman"}
_TITLE_F = {"mrs", "miss", "ms", "madam", "madame", "sister", "aunt", "auntie", "aunty", "grandma", "grandmother", "granny",
            "lady", "princess", "queen", "empress", "wife", "mistress"}


def title_gender(name):
    """male / female when the name starts with a gendered title ("Mr. Wan", "Sister-in-law Tian"), else None."""
    m = re.match(r"\s*([A-Za-z]+)", str(name or ""))
    w = m.group(1).lower() if m else ""
    return "male" if w in _TITLE_M else ("female" if w in _TITLE_F else None)


def title_conflict(name, other):
    """Why name cannot be another name of the character other (a male title for a female character or the other way
    round, or "Mr. X" vs "Mrs. X"), or ""."""
    tg = title_gender(name)
    if not tg or not isinstance(other, dict):
        return ""
    og = title_gender(other.get("name")) or _norm_gender(other.get("gender"))
    if og in ("male", "female") and og != tg:
        return "%s is a %s title, but %s is %s" % (str(name).split()[0], tg, other.get("name"), og)
    return ""


_REL_WORD = (r"(?:(?:younger|older|elder|eldest|big|little|first|second|third|fourth|fifth|half|step|twin|adoptive|foster)[\s-]+)?"
             r"(?:brother|sister|father|mother|dad|daddy|mom|mum|mama|papa|wife|husband|son|daughter|cousin|uncle|aunt|auntie|"
             r"grandfather|grandmother|grandpa|grandma|grandson|granddaughter|nephew|niece|sibling|twin|parent|child|"
             r"fiance|fiancee|concubine|stepson|stepdaughter)(?:[\s-]+in[\s-]+law)?")


def _name_rx(name):
    parts = [re.escape(x) for x in re.split(r"[\s-]+", str(name or "").strip()) if x]
    return r"[\s-]*".join(parts) if parts else None


def is_relative_of(notes, name):
    """True when the notes call this entry a relative of name: "Name's younger brother", "brother of Name",
    "Name's sister-in-law", "wife to Name"."""
    t = str(notes or "")
    n = _name_rx(name)
    if not t or not n:
        return False
    pats = (r"(?<![\w])" + n + r"\s*['\u2019]s?\s+(?:[\w-]+\s+){0,2}?" + _REL_WORD + r"\b",
            r"\b" + _REL_WORD + r"\s+(?:of|to)\s+(?:the\s+)?" + n + r"(?![\w])")
    return any(re.search(x, t, re.I) for x in pats)


_ALIAS_WORDS = (r"(?:alias|nick-?name|pet\s+name|short(?:ened)?\s+(?:name|form)|another\s+name|other\s+name|title\s+form|"
                r"form\s+of\s+address|courtesy\s+name|childhood\s+name|milk\s+name|diminutive)")


def says_alias_of(notes, names):
    """True when the notes say this entry is another name of one of names: "alias of X", "nickname for X", "short for X",
    "same person as X", "also called X", "X's nickname", "X, also known as ..."."""
    t = str(notes or "")
    if not t:
        return False
    for name in names or []:
        n = _name_rx(name)
        if not n or len(re.sub(r"[\W_]+", "", str(name))) < 2:
            continue
        nb = r"(?:the\s+)?" + n + r"(?![\w])"
        pats = (_ALIAS_WORDS + r"\s+(?:of|for|used\s+for)\s+" + nb,
                r"\bshort\s+for\s+" + nb,
                r"\bsame\s+(?:person|character)\s+as\s+" + nb,
                r"\b(?:also\s+called|also\s+known\s+as|a\.?k\.?a\.?)\s+" + nb,
                r"(?<![\w])" + n + r"\s*['\u2019]s?\s+" + _ALIAS_WORDS + r"\b",
                r"(?<![\w])" + n + r",?\s+(?:also\s+called|also\s+known\s+as|a\.?k\.?a\.?)\b")
        if any(re.search(x, t, re.I) for x in pats):
            return True
    return False


def add_aliases(other, c):
    """Add c's name, target and aliases to other's aliases (and "also called ..." to its notes). Returns the names added.
    1.3.8: an alias merged into an existing entry ("A Ran" -> Murong Lingran) stays known to the polish prompt."""
    have = {_key(other.get("name"))} | {_key(a) for a in (other.get("aliases") or []) if isinstance(a, str)}
    if other.get("target"):
        have.add(_key(other["target"]))
    aliases = alias_list(other.get("aliases") or [], other.get("name"))
    added = []
    for a in [c.get("name"), c.get("target")] + list(c.get("aliases") or []):
        a = re.sub(r"\s+", " ", str(a or "")).strip()[:60]
        if a and _key(a) not in have and len(aliases) < MAX_ALIASES:
            have.add(_key(a))
            aliases.append(a)
            added.append(a)
    other["aliases"] = aliases
    notes = str(other.get("notes") or "").strip()
    miss = [a for a in added if a.lower() not in notes.lower()]
    if miss:
        other["notes"] = (notes.rstrip(" .;") + ("; " if notes else "") + "also called " + ", ".join(miss)).strip()
    if other.get("auto") and added:
        other["auto"] = False
    return added


def backup_glossary(slug):
    """Copy glossary.json to glossary_backups/ and return the backup's file name."""
    bdir = pdir(slug) / "glossary_backups"
    bdir.mkdir(parents=True, exist_ok=True)
    backup = bdir / ("glossary-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    write_text(backup, read_text(pdir(slug) / "glossary.json", "{}"))
    return backup.name


def merge_character_into(gl, src_name, dst_name):
    """1.4.3 "Merge into...": the character row src_name becomes an alias of dst_name (found by name or alias). Its name,
    target and aliases go into dst's aliases, the counts are added up, the earlier first chapter is kept, a missing
    gender or notes are taken over, and the src row is removed. Returns {"source", "target", "added"}."""
    chars = gl.setdefault("characters", [])
    src = next((c for c in chars if isinstance(c, dict) and _key(c.get("name")) == _key(src_name)), None)
    if src is None:
        raise ValueError("no character called %s" % src_name)
    dst = next((c for c in chars if isinstance(c, dict) and _key(c.get("name")) == _key(dst_name)), None)
    if dst is None:
        dst = next((c for c in chars if isinstance(c, dict) and c is not src and
                    _key(dst_name) in {_key(a) for a in (c.get("aliases") or []) if isinstance(a, str)}), None)
    if dst is None:
        raise ValueError("no character called %s" % dst_name)
    if dst is src:
        raise ValueError("choose another character to merge into")
    added = add_aliases(dst, src)
    try:
        dst["seen"] = int(dst.get("seen", 1) or 1) + int(src.get("seen", 1) or 1)
    except (TypeError, ValueError):
        pass
    try:
        if src.get("first_ch") and (not dst.get("first_ch") or int(src["first_ch"]) < int(dst["first_ch"])):
            dst["first_ch"] = src["first_ch"]
    except (TypeError, ValueError):
        pass
    if _norm_gender(dst.get("gender")) in ("", "unknown") and _norm_gender(src.get("gender")) not in ("", "unknown"):
        dst["gender"], dst["pronouns"] = src.get("gender"), src.get("pronouns") or dst.get("pronouns", "")
    if not str(dst.get("notes") or "").strip() and str(src.get("notes") or "").strip():
        dst["notes"] = src["notes"]
    dst["auto"] = False
    gl["characters"] = [c for c in chars if c is not src]
    return {"source": src.get("name"), "target": dst.get("name"), "added": added}


def _record_gender_change(e, gc, chapter):
    """Apply a gender_change reported by the extraction for this chapter. Auto entries get a timeline entry;
    user-edited entries only get a pending suggestion. Returns 1 if something was stored, else 0.
    Guards: the report must be a clear transformation/reveal in THIS chapter with evidence, the character must
    already have a known gender it really differs from, reports older than the latest recorded change are ignored,
    and a swing back to the previous gender right after a change is ignored."""
    if not isinstance(gc, dict) or chapter is None:
        return 0
    try:
        ch = int(chapter)
    except (TypeError, ValueError):
        return 0
    if ch < 1 or str(gc.get("kind") or "").strip().lower() not in ("transformation", "reveal"):
        return 0
    if str(gc.get("in_this_chapter")).strip().lower() not in ("true", "yes", "1"):
        return 0
    evidence = re.sub(r"\s+", " ", str(gc.get("evidence") or "").strip())
    g = _norm_gender(gc.get("gender"))
    if len(evidence) < 8 or not g:
        return 0
    pron = _norm_pron(gc.get("pronouns"), g)
    if g in GT_DEFAULT_PRONOUNS and pron != GT_DEFAULT_PRONOUNS[g] and g != "nonbinary":
        pron = GT_DEFAULT_PRONOUNS[g]  # pronouns that contradict the gender are noise
    changes = clean_gender_changes(e.get("gender_changes"))
    cur, _prev, _hit = gender_state(e, ch)
    cur_g = _norm_gender(cur.get("gender"))
    if not cur_g or cur_g == g:
        return 0  # no known gender to change from, or no real change (also repolishing the change chapter)
    if changes:
        last = changes[-1]
        if ch <= last["from_chapter"]:
            return 0  # older than (or the same chapter as) the latest recorded change
        before = gender_state(e, last["from_chapter"] - 1)[0]
        if g == _norm_gender(before.get("gender")) and ch - last["from_chapter"] < GT_FLIP_GAP:
            return 0  # flip-flop
    entry = {"from_chapter": ch, "gender": g, "pronouns": pron, "note": evidence[:160]}
    if e.get("auto"):
        if sum(1 for x in changes if x.get("auto")) >= GT_MAX_AUTO:
            return 0
        entry["auto"] = True
        e["gender_changes"] = clean_gender_changes(changes + [entry])
        return 1
    key = "%d:%s" % (ch, g)
    pend = _clean_pending(e.get("gender_pending"))
    if key in _clean_dismissed(e.get("gender_dismissed")) or any("%d:%s" % (p["from_chapter"], p["gender"]) == key for p in pend):
        return 0
    if len(pend) >= 6:
        return 0
    e["gender_pending"] = pend + [entry]
    return 1


_LABEL_TAIL = re.compile(r"^(?:[A-Z]|\d+)$")

# 1.5.0: strict code guardrails shared by Scan Novel and chapter-by-chapter auto-glossary
_GROUP_FACTION_HEADS = frozenset({
    "tribe", "tribes", "clan", "clans", "family", "families", "house", "houses", "dynasty",
    "warriors", "soldiers", "army", "armies", "legion", "legions", "regiment", "battalion",
    "brigade", "division", "corps", "empire", "kingdom", "duchy", "principality", "republic",
    "federation", "nation", "state", "realm", "domain", "territory", "guild", "guilds",
    "order", "sect", "sects", "school", "academy", "institute", "college", "squad", "squadron",
    "team", "party", "band", "gang", "crew", "company", "troop", "troops", "knights", "guards",
    "guardsmen", "militia", "mercenaries", "bandits", "raiders", "pirates", "assassins",
    "hunters", "scouts", "mages", "wizards", "priests", "paladins", "monks", "disciples",
    "elders", "nobles", "villagers", "citizens", "residents", "monsters", "beasts", "creatures",
    "demons", "devils", "undead", "goblins", "orcs", "elves", "dwarves", "humans", "dragons",
    "titans", "giants", "trolls", "wolves", "tigers", "lions", "eagles", "race", "races",
    "species", "kind", "folk", "people", "peoples", "council", "alliance", "coalition",
    "league", "union", "syndicate", "cartel", "brotherhood", "sisterhood", "fellowship",
    "association", "society", "organization", "faction", "factions", "cult", "church",
    "temple", "pavilion", "hall", "palace", "court", "committee", "assembly", "senate",
    "parliament", "forces", "fleet", "navy", "cavalry", "infantry", "archers", "vanguard",
    "garrison", "patrol", "unit", "units", "branch", "branches", "pack", "herd", "flock",
    "swarm", "horde", "mob", "crowd", "village", "town", "city", "fortress", "citadel",
    "castle", "tower", "forest", "woods", "mountain", "mountains", "valley", "river", "lake",
    "sea", "ocean", "island", "desert", "plains", "swamp", "cave", "dungeon", "ruins",
    "continent", "world",
})

_GROUP_OF_RE = re.compile(
    r"^(?:order|guild|church|temple|kingdom|empire|council|alliance|clan|tribe|house|legion|"
    r"army|sect|band|company|knights|warriors|guards|fellowship|brotherhood|sisterhood)\s+of\b",
    re.I,
)

_GENERIC_ALIAS_WORDS = frozenset({
    "his", "her", "your", "my", "our", "their", "the", "a", "an", "this", "that",
    "highness", "majesty", "excellency", "lordship", "ladyship", "grace", "holiness", "eminence",
    "big", "little", "old", "young", "elder", "eldest", "first", "second", "third", "fourth", "fifth",
    "sis", "bro", "sister", "brother", "mother", "father", "mom", "mum", "dad", "uncle", "aunt", "auntie",
    "grandpa", "grandma", "grandfather", "grandmother", "king", "queen", "prince", "princess",
    "emperor", "empress", "lord", "lady", "duke", "duchess", "baron", "count", "earl", "sir",
    "madam", "madame", "miss", "mister", "mr", "mrs", "ms", "dr", "master", "mistress",
    "chief", "leader", "head", "boss", "captain", "commander", "general", "marshal", "officer",
    "knight", "paladin", "warrior", "soldier", "guard", "scout", "hunter", "assassin", "thief",
    "bandit", "priest", "priestess", "cleric", "bishop", "pope", "sage", "saint", "saintess",
    "mage", "wizard", "witch", "sorcerer", "sorceress", "warlock", "shaman", "druid", "alchemist",
    "healer", "doctor", "physician", "scholar", "teacher", "mentor", "disciple", "apprentice",
    "student", "servant", "maid", "butler", "slave", "merchant", "blacksmith", "smith", "villager",
    "peasant", "farmer", "citizen", "noble", "hero", "villain", "champion", "god", "goddess",
    "deity", "angel", "spirit", "ghost", "demon", "devil", "fiend", "monster", "beast", "creature",
    "man", "woman", "boy", "girl", "child", "kid", "person", "stranger", "guest", "enemy", "foe",
    "rival", "ally", "friend", "companion", "partner", "spouse", "husband", "wife", "son", "daughter",
    "heir", "successor", "patriarch", "matriarch", "chancellor", "minister", "advisor", "steward",
    "warden", "keeper", "guardian", "protector", "ruler", "monarch", "sovereign", "overlord",
    "senior", "junior", "fellow", "daoist", "immortal", "cultivator", "grandmaster", "archmage",
    "archbishop", "high", "great", "grand", "royal", "imperial", "divine", "holy", "dark", "shadow",
    "goblin", "goblins", "hobgoblin", "orc", "orcs", "elf", "elves", "dwarf", "dwarves",
    "human", "humans", "dragon", "dragons", "slime", "kobold", "troll", "ogre", "giant", "giants",
    "titan", "titans", "vampire", "werewolf", "wolf", "wolves", "fox", "cat", "dog", "bear",
    "tiger", "lion", "eagle", "owl", "snake", "serpent", "spider", "bug", "insect", "undead",
    "skeleton", "zombie", "lich", "imp", "fairy", "fae", "dryad", "nymph", "mermaid", "centaur",
    "minotaur", "lizardman", "beastman", "beastkin", "demihuman", "ghoul", "wraith", "golem",
    "gargoyle", "wyvern", "griffin", "phoenix", "unicorn",
})

_DIMINUTIVE_WORDS = frozenset({"ah", "a", "xiao", "lao", "er", "zi", "ge", "gege", "jie", "jiejie", "mei", "meimei", "di", "didi"})

_HUMAN_TITLE_PREFIXES = frozenset({
    "general", "captain", "lord", "lady", "duke", "count", "baron", "sir", "king", "queen",
    "prince", "princess", "elder", "master", "miss", "mr", "mrs", "ms", "dr", "professor",
    "uncle", "aunt", "brother", "sister",
})

# 1.5.1: standalone sound effects, onomatopoeia, and system chimes/UI words (never real characters)
_SOUND_EFFECT_WORDS = frozenset({
    "ding", "dong", "bang", "boom", "beep", "boop", "ping", "pong", "crack", "crackle", "snap", "pop",
    "whoosh", "swoosh", "swish", "thud", "thump", "clang", "clank", "clatter", "crash", "smash", "splash",
    "sizzle", "buzz", "hum", "whir", "click", "clack", "tick", "tock", "ring", "chime", "gong", "roar",
    "growl", "hiss", "screech", "shriek", "howl", "bark", "meow", "chirp", "gasp", "sigh", "cough",
    "sneeze", "ah", "oh", "uh", "um", "hm", "hmm", "eh", "huh", "wow", "hey", "oi", "tsk", "pfft",
    "haha", "hehe", "hahaha", "system", "notification", "alert", "status", "panel", "interface", "window",
    "menu", "prompt",
})

_PROMPT_ECHO_NOTE_RE = re.compile(r"\btwin\s+cluster\b", re.I)


def _clean_auto_note(note):
    s = str(note or "").strip()[:200]
    if s and _PROMPT_ECHO_NOTE_RE.search(s):
        return ""
    return s

_PHONETIC_FIRST_GROUPS = (
    frozenset("ckq"),
    frozenset("lr"),
    frozenset("fv"),
    frozenset("wv"),
    frozenset("jg"),
    frozenset("sz"),
    frozenset("pb"),
    frozenset("td"),
    frozenset("yi"),
)


def is_noop_term(source, target):
    """1.5.0: True when a term maps to itself (case/spacing ignored), e.g. Goblin -> Goblin."""
    s, t = _key(source), _key(target)
    return bool(s) and bool(t) and s == t


def is_group_or_faction_name(name):
    """1.5.0: True when a name clearly names a collective group, tribe, species, faction or place."""
    s = re.sub(r"['\u2019]s\b", "", str(name or "").strip())
    if not s:
        return False
    if _GROUP_OF_RE.match(s):
        return True
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", s)]
    if not toks:
        return False
    if toks[-1] in _GROUP_FACTION_HEADS:
        return True
    return False


def alias_problem(name, stats=None):
    """1.5.0: Why a candidate cannot be stored as a character alias, or '' when valid.
    Blocks standalone generic titles, honorifics, roles, species ('His Highness', 'Big Sis', 'Goblin', 'Elder')
    and collective groups/factions while allowing titled proper names ('Lady Elizabeth', 'Miss Lin')."""
    s = str(name or "").strip()
    if not s:
        return "empty"
    why = auto_name_problem(s, stats)
    if why:
        return why
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", s))]
    if toks and all(t in _GENERIC_ALIAS_WORDS or t in wordcheck.TITLE_WORDS for t in toks):
        return "generic title/role/species"
    return ""


def _edit_distance(a, b):
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    if la > lb:
        a, b, la, lb = b, a, lb, la
    prev = list(range(la + 1))
    for j in range(1, lb + 1):
        cur = [j] + [0] * la
        bj = b[j - 1]
        for i in range(1, la + 1):
            cost = 0 if a[i - 1] == bj else 1
            cur[i] = min(prev[i] + 1, cur[i - 1] + 1, prev[i - 1] + cost)
        prev = cur
    return prev[la]


def _same_phonetic_first(a, b):
    if not a or not b:
        return False
    if a[0] == b[0]:
        return True
    if (a.startswith("ph") and b.startswith("f")) or (b.startswith("ph") and a.startswith("f")):
        return True
    if (a.startswith("ch") and b.startswith("q")) or (b.startswith("ch") and a.startswith("q")):
        return True
    return any(a[0] in grp and b[0] in grp for grp in _PHONETIC_FIRST_GROUPS)


def _phonetic_key(s):
    """Lightweight transliteration-friendly consonant skeleton (ph->f, c/q->k, v->f, r->l, z->s, drop vowels)."""
    w = re.sub(r"[^a-z]", "", str(s or "").lower())
    if not w:
        return ""
    w = w.replace("ph", "f").replace("ck", "k").replace("ch", "k").replace("sh", "s").replace("th", "t")
    w = w.replace("qu", "k").replace("q", "k").replace("c", "k").replace("v", "f").replace("r", "l")
    w = w.replace("z", "s").replace("j", "g").replace("y", "i").replace("w", "u")
    out = [w[0]]
    for ch in w[1:]:
        if ch in "aeiouh":
            continue
        if ch != out[-1]:
            out.append(ch)
    return "".join(out)


def _core_name_tokens(name):
    """Proper-name tokens with titles/honorifics/diminutive markers stripped."""
    s = re.sub(r"['\u2019](?:s|er)\b", "", str(name or "").strip())
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", s)]
    core = [t for t in toks if t not in _GENERIC_ALIAS_WORDS and t not in wordcheck.TITLE_WORDS and t not in _DIMINUTIVE_WORDS]
    return core


def _notify_listen_cache_clear(slug=None):
    """1.5.6: Clear Listen tab's in-memory audio/auto-name caches when loaded (safe no-op in plain variant)."""
    mod = sys.modules.get("listen")
    fn = getattr(mod, "clear_caches", None) if mod is not None else None
    if callable(fn):
        try:
            fn(slug)
        except Exception:
            pass


def _glossary_name_context(gl):
    """1.5.6: Index canonical character names, shared surname/token counts, and protected multi-word names."""
    token_char_count = {}
    char_tokens_by_canon = {}
    multi_word_canons = []
    protect_names = []
    seen_protect = set()
    for c in ((gl or {}).get("characters") or []):
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        canon = str(c.get("target") or "").strip() or name
        if not canon:
            continue
        ck = _key(canon)
        toks = set(t.lower() for t in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", canon)))
        core_toks = set(_core_name_tokens(canon))
        if ck not in char_tokens_by_canon:
            char_tokens_by_canon[ck] = set()
            for t in (core_toks or toks):
                token_char_count[t] = token_char_count.get(t, 0) + 1
        char_tokens_by_canon[ck].update(toks)
        words_l = tuple(t.lower() for t in re.findall(r"[A-Za-z]+", canon))
        if len(words_l) >= 2:
            multi_word_canons.append((canon, ck, words_l))
        for nm in (canon, name):
            if nm and nm not in seen_protect:
                seen_protect.add(nm)
                protect_names.append(nm)
    for t in ((gl or {}).get("terms") or []):
        if not isinstance(t, dict):
            continue
        tgt = str(t.get("target") or "").strip()
        if tgt and tgt not in seen_protect and " " in tgt:
            seen_protect.add(tgt)
            protect_names.append(tgt)
    return {
        "token_char_count": token_char_count,
        "char_tokens_by_canon": char_tokens_by_canon,
        "multi_word_canons": multi_word_canons,
        "protect_names": protect_names,
    }


def _contains_word_seq(haystack, needle):
    if not needle or len(haystack) < len(needle):
        return False
    n = len(needle)
    for i in range(len(haystack) - n + 1):
        if haystack[i:i + n] == needle:
            return True
    return False


def is_spelling_twin(a, b):
    """1.5.6: True when two name strings look like spelling or transliteration twins of the same name
    (e.g. Felemon/Felomon, Stephen/Steven/Steve, Hercules/Heracles, Gegard/Gegado, Kain/Cain, Luen/Ruen,
    Gilbert/Gilberts, Joan/Jeanne, Glutton/Gluttony, Gobu Tian/Goblin Tian).
    Never merges a full multi-word name with a bare surname/title form (Murong Ju vs Miss Murong) or
    distinct characters that only share a surname (Murong Zong vs Murong Zheng/Sheng/Zongjian)."""
    la = name_letters(a)
    lb = name_letters(b)
    if not la or not lb:
        return False
    if la == lb:
        return True
    # Compare core (title-stripped) tokens when multi-word
    ca_toks = _core_name_tokens(a)
    cb_toks = _core_name_tokens(b)
    if ca_toks and cb_toks:
        # 1.5.6: A multi-word full name and a 1-core-token surname/title form (e.g. Murong Ju vs Miss Murong)
        # are never spelling twins — do NOT fall through to concatenating "murongju" vs "murong".
        if (len(ca_toks) >= 2) != (len(cb_toks) >= 2):
            return False
        # 1.5.2 / 1.5.6: Multi-word names sharing a clan/family token (e.g. Gobu Tian vs Gobu Shan / Gobu Jian,
        # Murong Zong vs Murong Zheng / Murong Sheng / Murong Zongjian). Return directly from this branch.
        if len(ca_toks) >= 2 and len(cb_toks) >= 2 and (set(ca_toks) & set(cb_toks)):
            ra = "".join(t for t in ca_toks if t not in cb_toks)
            rb = "".join(t for t in cb_toks if t not in ca_toks)
            if not ra and not rb:
                return True
            if not ra or not rb:
                return False
            # Genuine transliteration prefix twin (e.g. Gobu Tian / Goblin Tian -> ra='gobu', rb='goblin'),
            # but NOT distinct given names like zong vs zongjian (length diff > 2 or edit distance > 2).
            if len(ra) >= 4 and len(rb) >= 4 and ra[:3] == rb[:3] and abs(len(ra) - len(rb)) <= 2 and _edit_distance(ra, rb) <= 2:
                return True
            # 1.5.6: Short differing given names after a shared surname (<= 5 letters, e.g. zong/zheng/sheng,
            # ju/mei, tian/shan, ming/feng) are different people unless they are a 1-edit typo with same first letter.
            if min(len(ra), len(rb)) <= 5:
                return len(ra) >= 4 and len(rb) >= 4 and ra[0] == rb[0] and _edit_distance(ra, rb) == 1
            return is_spelling_twin(ra, rb)
        a_str = "".join(ca_toks)
        b_str = "".join(cb_toks)
    else:
        a_str, b_str = la, lb
    if not a_str or not b_str:
        return False
    if a_str == b_str:
        return True
    min_len = min(len(a_str), len(b_str))
    max_len = max(len(a_str), len(b_str))
    if min_len < 4:
        return False
    if not _same_phonetic_first(a_str, b_str):
        return False
    dist = _edit_distance(a_str, b_str)
    sim = 1.0 - (dist / float(max_len))
    # Direct edit-distance twin (Felemon/Felomon, Hercules/Heracles, Gilbert/Gilberts, Glutton/Gluttony, Steven/Steve)
    if min_len >= 5 and dist <= 2 and sim >= 0.72:
        return True
    # Strong shared prefix + close edit distance (Gegard/Gegado)
    pref = 0
    for x, y in zip(a_str, b_str):
        if x == y:
            pref += 1
        else:
            break
    if min_len >= 5 and pref >= 4 and dist <= 2:
        return True
    # Phonetic consonant-skeleton match (Kain/Cain, Luen/Ruen, Stephen/Steven, Joan/Jeanne)
    pa, pb = _phonetic_key(a_str), _phonetic_key(b_str)
    if len(pa) >= 2 and pa == pb and dist <= max(2, min_len - 1) and dist <= 3:
        return True
    return False


def can_verify_alias(alias_name, target_entry, gl_ctx=None):
    """1.5.6: Deterministic verification before attaching alias_name to target_entry automatically.
    Allows:
      - spelling/transliteration twin similarity (is_spelling_twin), OR
      - explicit shared core-name token / title-form / diminutive overlap (e.g. Ah Lin / Miss Lin -> Lin Tian).
    Blocks 1-2 letter fragments ('Mu'), bare/titled shared surnames when multiple characters share that surname
    ('Murong', 'girl Murong', 'Miss Murong'), aliases containing another full canonical name ('La Murong Lingran'),
    and unverified cross-name merges."""
    if not isinstance(target_entry, dict):
        return False
    s_alias = str(alias_name or "").strip()
    if not s_alias:
        return False
    alpha = re.sub(r"[^A-Za-z]", "", s_alias)
    if alpha and len(alpha) <= 2:
        return False
    refs = [target_entry.get("name"), target_entry.get("target")]
    refs = [str(r or "").strip() for r in refs if str(r or "").strip()]
    if not refs:
        return False
    a_words = tuple(t.lower() for t in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", s_alias)))
    a_core = _core_name_tokens(s_alias)
    # 1.5.6: Block aliases that wrap a full multi-word canonical name with extra words (e.g. "La Murong Lingran")
    # or contain another character's full multi-word canonical name.
    for ref in refs:
        r_words = tuple(t.lower() for t in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", ref)))
        if len(r_words) >= 2 and len(a_words) > len(r_words) and _contains_word_seq(a_words, r_words):
            return False
    if gl_ctx:
        ref_keys = {_key(r) for r in refs}
        tcc = gl_ctx.get("token_char_count") or {}
        if len(a_core) == 1 and tcc.get(a_core[0], 0) >= 2:
            return False
        for _, ck, mw_words in (gl_ctx.get("multi_word_canons") or ()):
            if ck not in ref_keys and _contains_word_seq(a_words, mw_words):
                return False
    for ref in refs:
        if is_spelling_twin(s_alias, ref):
            return True
        r_core = _core_name_tokens(ref)
        if not a_core or not r_core:
            continue
        # Shared proper-name token (e.g. "Miss Lin" / "Ah Lin" / "Lin'er" -> "Lin Tian")
        shared = [t for t in a_core if len(t) >= 2 and t in r_core]
        if shared:
            if len(a_core) == 1 or len(r_core) == 1 or len(shared) >= min(len(a_core), len(r_core)):
                return True
            # Multi-word overlap with remaining token being a strict twin (Gobu Tian / Goblin Tian)
            rem_a = "".join(t for t in a_core if t not in shared)
            rem_r = "".join(t for t in r_core if t not in shared)
            if rem_a and rem_r and is_spelling_twin(rem_a, rem_r):
                return True
        # Single core token twin against any single token of target (e.g. "Steve" -> "Stephen Miller")
        if len(a_core) == 1:
            for rt in r_core:
                if is_spelling_twin(a_core[0], rt):
                    return True
    return False


def auto_name_problem(name, stats=None):
    """Why an automatically found character name is not a real name, or "" when it looks like one.
    1.3.6: the auto-glossary used to accept anything the model listed as a character, so mum's book got 1,466 entries
    such as "Woman A", "Her Majesty", "Eternal Life" and "The Old Man". Those are not names: they confuse the polisher
    prompt and (before 1.3.6) changed how the reader spoke ordinary words. A name is rejected when it is
      - a label: a role followed by a letter or number ("Woman A", "Guest B", "Thug 2"),
      - a description starting with "The" ("The Old Man"),
      - made only of titles/roles and ordinary English words ("Her Majesty", "Third Brother", "golden monkey").
    A title with a real name stays: "Mrs. Gao", "Uncle Zhuang", "Sister-in-law Tian". stats = wordcheck.WordStats over
    the chapter text, so a word the chapter itself writes in lowercase counts as English even if it is not in the list."""
    n = re.sub(r"['\u2019]s\b", "", str(name or "").strip())
    toks = re.findall(r"[A-Za-z]+|\d+", n)
    if not toks:
        return ""          # names in other scripts: nothing to judge
    if toks[0].lower() == "the":
        return "starts with 'The'"
    if len(toks) >= 2 and _LABEL_TAIL.match(toks[-1]):
        return "label (role + letter/number)"
    if is_group_or_faction_name(n):
        return "group/faction/species"
    words_ = [t for t in toks if not t.isdigit()]
    if words_ and all(t.lower() in _SOUND_EFFECT_WORDS for t in words_):
        return "sound effect / system chime"
    # 1.5.3: human title/rank + single capitalized proper name (e.g. "General Brian", "Captain Jack")
    # stays valid when the name appears capitalized in the book (mid > 0 or start > 0) with low == 0,
    # even if it is in COMMON_EN, while pure roles ("Battle Roar Captain", "Wolf King", "High Priestess") stay blocked.
    if (len(words_) == 2 and words_[0].lower() in _HUMAN_TITLE_PREFIXES and words_[1][:1].isupper()
            and words_[1].lower() not in _GENERIC_ALIAS_WORDS
            and words_[1].lower() not in wordcheck.TITLE_WORDS
            and words_[1].lower() not in _SOUND_EFFECT_WORDS
            and words_[1].lower() not in _GROUP_FACTION_HEADS):
        if stats is not None:
            low, mid, start = stats.counts(words_[1])
            if low == 0 and (mid > 0 or start > 0):
                return ""
    if words_ and all(t.lower() in wordcheck.TITLE_WORDS or t.lower() in _GENERIC_ALIAS_WORDS or wordcheck.is_ordinary_word(t, stats) for t in words_):
        return "only titles / ordinary words"
    return ""


def merge_glossary(gl, found, chapter_num, text=None, stats=None):
    """Merge auto-extracted entries without overwriting user-edited ones. Returns the number of new entries
    plus the number of gender changes / suggestions stored (so a caller saves when it is above 0).
    text = the chapter text: new automatic character names are checked against it by auto_name_problem (1.3.6);
    stats = optional pre-built book-level wordcheck.WordStats (1.5.2);
    rejected names are not added (entries already in the glossary, and the user's own entries, are never touched)."""
    added = 0
    if stats is None and text:
        cand = []
        for c in (found or {}).get("characters", []) or []:
            if isinstance(c, dict):
                cand += re.findall(r"[A-Za-z]+", str(c.get("name") or ""))
        stats = wordcheck.WordStats(cand)
        stats.add(text)
    rejected = []
    by_name = {_key(c.get("name")): c for c in gl.setdefault("characters", [])}
    for c in gl["characters"]:            # 1.3.8: an alias kept by the review counts for its character, not as a new entry
        for a in (c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []:
            by_name.setdefault(_key(a), c)
    attached = []

    def _attach(e, a):
        """1.5.6: add a as an alias of e only when it passes all code guardrails: not a generic title/role/species,
        not a group/faction, no gender-title conflict, not already taken, not a 1-2 letter fragment or shared surname,
        does not contain another full canonical name, and verified as a spelling twin or shared-name/title form of e."""
        a = re.sub(r"\s+", " ", str(a or "")).strip()
        if not a or len(a) > 60 or _key(a) in by_name or title_conflict(a, e):
            return False
        if alias_problem(a, stats):
            return False
        if not can_verify_alias(a, e, gl_ctx=_glossary_name_context(gl)):
            return False
        al = alias_list(e.get("aliases") or [], e.get("name"))
        if len(al) >= MAX_ALIASES:
            return False
        al.append(a)
        e["aliases"] = al
        by_name[_key(a)] = e
        attached.append("%s -> %s" % (a, e.get("name")))
        return True

    fc = [c for c in (found or {}).get("characters", []) or [] if isinstance(c, dict)]
    fc.sort(key=lambda c: 1 if str(c.get("alias_of") or "").strip() else 0)   # full names first, then other names
    for c in fc:
        name = str(c.get("name") or "").strip()
        if not name or len(name) > 60:
            continue
        k = _key(name)
        als = c.get("aliases") if isinstance(c.get("aliases"), list) else []
        # 1.4.3: {"name": "Ah Lin", "alias_of": "Lin Lingran"}: another name of a known character, not a new character
        ao = str(c.get("alias_of") or "").strip()
        if ao and _key(ao) != k and k not in by_name:
            tgt = by_name.get(_key(ao))
            if tgt is not None and not is_relative_of(c.get("notes"), tgt.get("name")) and _attach(tgt, name):
                tgt["seen"] = int(tgt.get("seen", 1) or 1) + 1
                added += 1
                continue
        if k in by_name:
            e = by_name[k]
            e["seen"] = int(e.get("seen", 1) or 1) + 1
            if e.get("auto"):
                for f in ("gender", "pronouns", "notes"):
                    v = _clean_auto_note(c.get(f)) if f == "notes" else str(c.get(f) or "").strip()
                    if v and (not (e.get(f) or "").strip() or (e.get(f) or "").lower() == "unknown"):
                        e[f] = v[:200]
            added += _record_gender_change(e, c.get("gender_change"), chapter_num)
            for a in als:
                if not is_relative_of(c.get("notes"), a) and _attach(e, a):
                    added += 1
            continue
        why = auto_name_problem(name, stats)
        if why:
            rejected.append("%s (%s)" % (name, why))
            continue
        e = {"name": name, "gender": str(c.get("gender") or "").strip()[:20], "pronouns": str(c.get("pronouns") or "").strip()[:30],
             "notes": _clean_auto_note(c.get("notes")), "auto": True, "first_ch": chapter_num, "seen": 1}
        gl["characters"].append(e)
        by_name[k] = e
        added += 1
        for a in als:
            if not is_relative_of(c.get("notes"), a):
                _attach(e, a)
    by_src = {_key(t.get("source")): t for t in gl.setdefault("terms", [])}
    names = character_names(gl)          # 1.4.1: after the characters above, so this chapter's new names count too
    renamed = []
    for t in (found or {}).get("terms", []) or []:
        if not isinstance(t, dict):
            continue
        src = str(t.get("source") or "").strip()
        if not src or len(src) > 80:
            continue
        k = _key(src)
        if k in by_src:
            by_src[k]["seen"] = int(by_src[k].get("seen", 1) or 1) + 1
            continue
        tgt = str(t.get("target") or "").strip()[:120]
        if is_noop_term(src, tgt):
            continue
        e = {"source": src, "target": tgt, "notes": str(t.get("notes") or "").strip()[:200],
             "auto": True, "first_ch": chapter_num, "seen": 1}
        if term_renames_character(e, names):
            renamed.append("%s -> %s" % (src, e["target"]))   # a character name is not a term; not added
            continue
        gl["terms"].append(e)
        by_src[k] = e
        added += 1
    if rejected:
        try:
            print("auto-glossary ch %s: not added as characters: %s" % (chapter_num, "; ".join(rejected)), flush=True)
        except Exception:
            pass
    if attached:
        try:
            print("auto-glossary ch %s: other names kept as aliases: %s" % (chapter_num, "; ".join(attached)), flush=True)
        except Exception:
            pass
    if renamed:
        try:
            print("auto-glossary ch %s: terms not added (they would rename a character): %s" % (chapter_num, "; ".join(renamed)), flush=True)
        except Exception:
            pass
    return added


def _parse_json_obj(text):
    t = (text or "").strip()
    try:
        return json.loads(t)
    except ValueError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------- project store

def slugify(s):
    s = re.sub(r"[^\w\s-]", "", (s or "").lower(), flags=re.U)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return (s[:60].strip("-") or "book")


def pdir(slug):
    if not re.fullmatch(r"[\w-]+", slug or ""):
        raise ValueError("bad project id")
    return PROJECTS_DIR / slug


def src_path(slug, num):
    return pdir(slug) / "chapters" / "src" / ("%04d.txt" % int(num))


def pol_path(slug, num):
    return pdir(slug) / "chapters" / "polished" / ("%04d.txt" % int(num))


def load_project(slug):
    return read_json(pdir(slug) / "project.json")


def save_project(slug, proj):
    write_json(pdir(slug) / "project.json", proj)


def load_glossary(slug):
    gl = read_json(pdir(slug) / "glossary.json", None)
    if not isinstance(gl, dict):
        gl = empty_glossary()
    gl.setdefault("characters", [])
    gl["terms"] = [t for t in (gl.get("terms") or []) if isinstance(t, dict) and not is_noop_term(t.get("source"), t.get("target"))]
    return gl


def save_glossary(slug, gl, machine=False):
    """Write glossary.json. machine=True is for the auto-glossary worker; any other caller is the user, so an auto
    entry whose gender timeline was changed becomes the user's own entry (the model then only suggests changes)."""
    clean = empty_glossary()
    old_tl = {}
    if not machine:
        for oc in (read_json(pdir(slug) / "glossary.json", {}) or {}).get("characters", []) or []:
            if isinstance(oc, dict):
                old_tl[_key(oc.get("name"))] = clean_gender_changes(oc.get("gender_changes"))
    for c in gl.get("characters", []) or []:
        if isinstance(c, dict) and str(c.get("name") or "").strip():
            e = {k: c.get(k) for k in ("name", "gender", "pronouns", "target", "notes", "auto", "edited", "first_ch", "seen") if c.get(k) not in (None, "")}
            al = alias_list(c.get("aliases") or [], c.get("name"))
            if al:
                e["aliases"] = al        # 1.3.8: other names of this character; 1.4.3: shown and edited on the Glossary tab
            gc, gp, gd = clean_gender_changes(c.get("gender_changes")), _clean_pending(c.get("gender_pending")), _clean_dismissed(c.get("gender_dismissed"))
            if gc:
                e["gender_changes"] = gc
            if gp:
                e["gender_pending"] = gp
            if gd:
                e["gender_dismissed"] = gd
            if not machine and e.get("auto") and gc != old_tl.get(_key(c.get("name")), []):
                e["auto"] = False
            clean["characters"].append(e)
    for t in gl.get("terms", []) or []:
        if isinstance(t, dict) and str(t.get("source") or "").strip():
            if is_noop_term(t.get("source"), t.get("target")):
                continue
            clean["terms"].append({k: t.get(k) for k in ("source", "target", "notes", "auto", "first_ch", "seen") if t.get(k) not in (None, "")})
    write_json(pdir(slug) / "glossary.json", clean)
    return clean


def clear_glossary(slug):
    """Reset the glossary to empty so auto-glossary rebuilds it cleanly on the next run."""
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before clearing the glossary")
        return save_glossary(slug, empty_glossary())


# ---------------------------------------------------------------- 1.4.4: Restore backup (Glossary tab)
# Root cause of "if we click Apply on bad edits, do they stick?": every Apply, Merge into, Split out and Restore saved a
# backup to glossary_backups/, but there was no way back except copying files by hand. The Glossary tab now lists the
# backups and restores one in a click; the glossary as it is now is backed up first, so a restore can be undone too.
GLOSSARY_BACKUPS_LISTED = 200


def _backup_dir(slug):
    return pdir(slug) / "glossary_backups"


def list_glossary_backups(slug):
    """The backups in glossary_backups/, newest first: name, date (local time), size and number of characters/terms."""
    bdir = _backup_dir(slug)
    out = []
    with _LOCK:
        if not bdir.exists():
            return out
        files = [f for f in bdir.iterdir() if f.is_file() and f.suffix.lower() == ".json"]
        files.sort(key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
        for f in files[:GLOSSARY_BACKUPS_LISTED]:
            st = f.stat()
            n_chars, n_terms, ok = 0, 0, True
            try:
                d = json.loads(read_text(f, "{}") or "{}")
                n_chars = len([c for c in (d.get("characters") or []) if isinstance(c, dict)])
                n_terms = len([t for t in (d.get("terms") or []) if isinstance(t, dict)])
            except (ValueError, AttributeError, OSError):
                ok = False
            out.append({"name": f.name, "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                        "size": st.st_size, "characters": n_chars, "terms": n_terms, "ok": ok,
                        "before_restore": f.name.startswith("glossary-before-restore-")})
    return out


def restore_glossary_backup(slug, name):
    """Copy glossary_backups/<name> over glossary.json. The current glossary.json is backed up first
    (glossary-before-restore-<time>.json). Returns {"restored", "safety_backup", "characters", "terms"}."""
    name = str(name or "").strip()
    if not re.fullmatch(r"[\w.\-]+\.json", name) or name.startswith("."):
        raise ValueError("choose a backup from the list")
    bdir = _backup_dir(slug)
    src = bdir / name
    with _LOCK:
        if JOB.get("running") and JOB.get("slug") == slug:
            raise RuntimeError("a polish job is running on this book; stop it before restoring a backup")
        if not src.is_file():
            raise ValueError("backup not found: %s" % name)
        text = read_text(src, "")
        try:
            d = json.loads(text or "")
        except ValueError:
            raise ValueError("the backup %s is not a readable glossary" % name)
        if not isinstance(d, dict) or not isinstance(d.get("characters", []), list) or not isinstance(d.get("terms", []), list):
            raise ValueError("the backup %s is not a glossary" % name)
        bdir.mkdir(parents=True, exist_ok=True)
        safety = bdir / ("glossary-before-restore-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
        write_text(safety, read_text(pdir(slug) / "glossary.json", "{}"))
        write_text(pdir(slug) / "glossary.json", text)
        gl = load_glossary(slug)
    return {"restored": name, "safety_backup": safety.name, "characters": len(gl.get("characters", [])),
            "terms": len(gl.get("terms", [])), "glossary": gl}


def default_settings():
    d = dict(load_prompts().get("defaults", {}))
    d.setdefault("ollama_url", "http://127.0.0.1:11434")
    d.setdefault("mode", "full_mtl")
    d.setdefault("name_style", "keep_names")
    d.setdefault("chunk_words", 1400)
    return d


def list_projects():
    out = []
    with _LOCK:
        if not PROJECTS_DIR.exists():
            return out
        for d in sorted(PROJECTS_DIR.iterdir()):
            if d.is_dir() and (d / "project.json").exists():
                p = read_json(d / "project.json", {}) or {}
                chs = p.get("chapters", [])
                out.append({"slug": d.name, "title": p.get("title", d.name), "chapters": len(chs),
                            "done": sum(1 for c in chs if c.get("status") == "done"), "created": p.get("created", "")})
    return out


def create_project(epub_path, original_name=""):
    prompts = load_prompts()
    book = epub_io.read_epub(str(epub_path), prompts.get("clutter_patterns"))
    if not book["chapters"]:
        raise ValueError("no chapters found in this EPUB")
    title = book["title"] or Path(original_name or str(epub_path)).stem
    base = slugify(title)
    slug, n = base, 2
    with _LOCK:
        while pdir(slug).exists():
            slug = "%s-%d" % (base, n)
            n += 1
        d = pdir(slug)
        (d / "chapters" / "src").mkdir(parents=True, exist_ok=True)
        (d / "chapters" / "polished").mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(str(epub_path), str(d / "source.epub"))
    except OSError:
        pass
    chapters = []
    for i, ch in enumerate(book["chapters"], 1):
        write_text(src_path(slug, i), ch["text"])
        chapters.append({"num": i, "title": ch["title"] or ("Chapter %d" % i), "words": ch["words"], "status": "pending"})
    proj = {"slug": slug, "title": title, "author": book.get("author", ""), "language": book.get("language", "en"),
            "source_file": original_name or Path(str(epub_path)).name, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "synopsis": book.get("synopsis", ""), "synopsis_polished": "", "settings": default_settings(), "chapters": chapters}
    save_project(slug, proj)
    save_glossary(slug, empty_glossary())
    return slug


def delete_project(slug):
    with _LOCK:
        if JOB.get("slug") == slug and JOB.get("running"):
            raise RuntimeError("a job is running on this project; stop it first")
        for d in (pdir(slug), EXPORTS_DIR / slug):
            if d.exists():
                shutil.rmtree(str(d), ignore_errors=True)


def update_settings(slug, new):
    allowed = {"model": str, "mode": str, "name_style": str, "custom_instructions": str, "auto_glossary": bool,
               "polish_titles": bool, "polish_synopsis": bool, "chunk_words": int, "temperature": float, "num_ctx": int,
               "timeout_sec": int, "ollama_url": str, "listen_original": bool, "polish_input": str}   # 1.5.3: source or polished (Pass 2)
    prompts = load_prompts()
    with _LOCK:
        proj = load_project(slug)
        if not proj:
            raise KeyError(slug)
        s = proj.setdefault("settings", default_settings())
        for k, typ in allowed.items():
            if k in new and new[k] is not None:
                try:
                    s[k] = bool(new[k]) if typ is bool else typ(new[k])
                except (TypeError, ValueError):
                    pass
        if s.get("mode") not in prompts.get("modes", {}):
            s["mode"] = next(iter(prompts.get("modes", {"full_mtl": 1})))
        if s.get("polish_input") not in ("source", "polished"):
            s["polish_input"] = "source"
        if s.get("name_style") not in prompts.get("name_styles", {}):
            s["name_style"] = next(iter(prompts.get("name_styles", {"keep_names": 1})))
        s["chunk_words"] = max(300, min(int(s.get("chunk_words", 1400)), 6000))
        try:
            t = float(s.get("temperature", 0.4))
        except (TypeError, ValueError):
            t = 0.4
        if not math.isfinite(t):
            t = 0.4
        s["temperature"] = round(max(0.0, min(t, 1.5)), 3)
        save_project(slug, proj)
        return s


def set_chapter(slug, num, **fields):
    with _LOCK:
        proj = load_project(slug)
        for c in proj.get("chapters", []):
            if int(c["num"]) == int(num):
                c.update(fields)
                for k in [k for k, v in fields.items() if v is None]:
                    c.pop(k, None)
                break
        save_project(slug, proj)


def save_manual_edit(slug, num, text, title=None):
    write_text(pol_path(slug, num), clean_model_text(text, {}))
    f = {"status": "done", "edited": True, "error": None, "condensed": None}   # 1.4.6: a manual edit is reviewed
    if title is not None and title.strip():
        f["polished_title"] = epub_io.bare_title(title.strip())
    set_chapter(slug, num, **f)


def chapter_view(slug, num):
    proj = load_project(slug)
    ch = next((c for c in proj.get("chapters", []) if int(c["num"]) == int(num)), None)
    if not ch:
        raise KeyError(num)
    return {"chapter": ch, "original": read_text(src_path(slug, num)), "polished": read_text(pol_path(slug, num))}


# ---------------------------------------------------------------- prompt building

def _ctx(settings, gl, prompts, chapter=None, rule=True, text=None):
    modes, names = prompts.get("modes", {}), prompts.get("name_styles", {})
    mode = modes.get(settings.get("mode")) or next(iter(modes.values()), {"instructions": ""})
    ns = names.get(settings.get("name_style")) or next(iter(names.values()), {"instructions": ""})
    gsum = glossary_summary(gl, settings, chapter, prompts, rule, text=text)
    return {"mode_instructions": mode.get("instructions", ""), "name_instructions": ns.get("instructions", ""),
            "glossary": gsum or "(empty)", "glossary_raw": gsum}


def _gblock(section, c):
    return fill(section.get("glossary_block", "\nGLOSSARY:\n{glossary}\n"), c) if c["glossary_raw"] else ""


# 1.4.6: a finished reply that is shorter than min_length_ratio is accepted as "condensed" when the model only
# tightened wordy text: it must have ended normally (done_reason "stop"), be at least this share of the source, and
# end with a finished sentence like the source. Shorter replies, empty replies and cut-off replies still fail.
CONDENSED_MIN_RATIO = 0.35
_SENT_END = ".!?…。！？"
_CLOSERS = "\"'”’»」』)）]"
_CONDENSED_BAD_STARTS = ("i'm sorry", "i am sorry", "sorry,", "i cannot", "i can't", "i can not", "as an ai",
                         "summary", "here is a summary", "here's a summary", "here is the summary",
                         "in summary", "chapter summary")


def _ends_sentence(text):
    t = (text or "").rstrip()
    while t and t[-1] in _CLOSERS:
        t = t[:-1].rstrip()
    return bool(t) and t[-1] in _SENT_END


def condensed_ok(src, out):
    """1.4.6: True when a short finished reply still reads as the whole passage: it ends with a finished sentence
    (when the source does), and it does not start like a refusal or a summary."""
    t = (out or "").strip()
    if not t:
        return False
    if _ends_sentence(src) and not _ends_sentence(t):
        return False
    if t[-1] in ",;:—–-":
        return False
    head = t[:200].lower().lstrip('#* ' + chr(34) + chr(0x201c))
    return not head.startswith(_CONDENSED_BAD_STARTS)


def polish_passage(settings, prompts, gl, book_title, chapter_title, text, part, parts, prev_tail, chapter_num=None,
                   condensed_out=None):
    sec = prompts.get("polish", {})
    c = _ctx(settings, gl, prompts, chapter_num, text=text)
    custom = (settings.get("custom_instructions") or "").strip()
    c["glossary_block"] = _gblock(sec, c)
    c["custom_block"] = fill(sec.get("custom_block", ""), {"custom": custom}) if custom else ""
    system = fill(sec.get("system", ""), c)
    vals = {"book_title": book_title, "chapter_title": chapter_title, "text": text,
            "part_info": fill(sec.get("part_info", ""), {"part": part, "parts": parts}) if parts > 1 else "",
            "context_block": fill(sec.get("context_block", ""), {"prev_tail": prev_tail}) if prev_tail else ""}
    user = fill(sec.get("user", "{text}"), vals)
    src_w = max(1, words(text))
    lo, hi = float(settings.get("min_length_ratio", 0.6)), float(settings.get("max_length_ratio", 2.2))
    tries = max(1, int(settings.get("max_retries", 3)))
    last_err = "empty reply"
    base_temp = float(settings.get("temperature", 0.4))
    default_temp = float((prompts.get("defaults") or {}).get("temperature", 0.4))
    mode_cfg = (prompts.get("modes") or {}).get(settings.get("mode"))
    if abs(base_temp - default_temp) < 1e-9 and isinstance(mode_cfg, dict) and mode_cfg.get("temperature") is not None:
        try:
            base_temp = float(mode_cfg["temperature"])
        except (TypeError, ValueError):
            pass
    where = "chapter %s%s" % (chapter_num if chapter_num is not None else "?",
                             (" part %d/%d" % (part, parts)) if parts > 1 else "")
    # 1.5.0: track best_short (longest finished reply >= floor passing condensed_ok) and best_attempt independently
    # of timeouts or errors on other tries, so a timeout on try 1 never discards a valid condensed reply on try 2.
    best_short = None
    best_short_rejected = None
    best_attempt = None  # (ow, ratio, reason, verdict, err_msg)
    floor = min(lo, CONDENSED_MIN_RATIO)
    for attempt in range(tries):
        temp = base_temp + 0.1 * attempt
        try:
            out, reason = ollama_chat(settings, system, user, temperature=min(temp, 1.0))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = "ollama: %s" % e
            if best_attempt is None:
                best_attempt = (0, 0.0, "error", "ollama error", last_err)
            log_event("polish attempt %d/%d %s: ollama error: %s" % (attempt + 1, tries, where, e))
            time.sleep(2 + 3 * attempt)
            continue
        out = clean_model_text(out, prompts)
        ow = words(out)
        ratio = ow / float(src_w)
        verdict = "ok"
        if not out:
            last_err = "empty reply"
            verdict = "empty"
        elif reason == "length":
            last_err = "reply cut off (context too small?)"
            verdict = "cut off"
        elif src_w >= 40 and ow < src_w * lo:
            last_err = "reply too short (%d of %d words)" % (ow, src_w)
            verdict = "too short"
            if reason == "stop" and ratio >= floor:
                if condensed_ok(text, out):
                    if best_short is None or ow > best_short[1]:
                        best_short = (out, ow, ratio)
                elif best_short_rejected is None or ow > best_short_rejected[1]:
                    best_short_rejected = (out, ow, ratio)
        elif src_w >= 40 and ow > src_w * hi:
            last_err = "reply too long (%d of %d words)" % (ow, src_w)
            verdict = "too long"
        if best_attempt is None or ow > best_attempt[0]:
            best_attempt = (ow, ratio, reason or "?", verdict, last_err)
        log_event("polish attempt %d/%d %s: %d of %d words, ratio %.2f, done_reason %s, %s"
                  % (attempt + 1, tries, where, ow, src_w, ratio, reason or "?", verdict))
        if verdict == "ok":
            return out
    if best_short is not None:
        log_event("accepted condensed reply (%s: %d of %d words, ratio %.2f, below %.2f but at least %.2f)"
                  % (where, best_short[1], src_w, best_short[2], lo, floor))
        if condensed_out is not None:
            condensed_out.append({"words": best_short[1], "source_words": src_w, "ratio": round(best_short[2], 2)})
        return best_short[0]
    if best_short_rejected is not None:
        log_event("condensed reply not accepted (%s: %d of %d words, ratio %.2f): ending looks cut off or it is a "
                  "refusal or summary" % (where, best_short_rejected[1], src_w, best_short_rejected[2]))
    if best_attempt is not None and best_attempt[0] > 0 and best_attempt[4] != last_err:
        raise RuntimeError("%s (best attempt: %d of %d words, ratio %.2f, done_reason %s, %s)"
                           % (last_err, best_attempt[0], src_w, best_attempt[1], best_attempt[2], best_attempt[3]))
    raise RuntimeError(last_err)


def strip_book_title(title, book_title):
    """Remove a leading book title (case-insensitive) plus any separators after it."""
    t = (title or "").strip()
    b = (book_title or "").strip()
    if not t or not b:
        return t
    pat = r"^\s*" + r"\s+".join(re.escape(w) for w in b.split()) + r"(?=$|[\s:\uFF1A\-\u2013\u2014|,;.])[\s:\uFF1A\-\u2013\u2014|,;.]*"
    for _ in range(3):
        nt = re.sub(pat, "", t, count=1, flags=re.I)
        if nt == t:
            break
        t = nt.strip()
    return t.strip(" :-\u2013\u2014")


def _title_excerpt(text):
    """1.5.0: compact excerpt of polished chapter text for generating a chapter title."""
    t = (text or "").replace(epub_io.SCENE_BREAK, "\n\n").strip()
    if len(t) <= 4000:
        return t
    mid = len(t) // 2
    return t[:1800].rstrip() + "\n[...]\n" + t[max(0, mid - 450):mid + 450].strip() + "\n[...]\n" + t[-900:].lstrip()


def _recent_polished_titles(proj, num, limit=12):
    """1.5.0: up to limit recent polished chapter titles before chapter num (for anti-repetition)."""
    out = []
    for c in proj.get("chapters", []) or []:
        cnum = int(c.get("num") or 0)
        if cnum >= int(num):
            continue
        t = epub_io.bare_title(c.get("polished_title") or "")
        if t:
            out.append(t)
    return out[-limit:]


def _clean_generated_title(out, book_title="", recent_titles=None):
    line = ""
    for ln in (out or "").splitlines():
        s = ln.strip().strip("\"'\u201c\u201d\u2018\u2019*# ")
        if s:
            line = s
            break
    if not line:
        return ""
    line = strip_book_title(epub_io.bare_title(line), book_title)
    line = epub_io.bare_title(strip_book_title(line, book_title))
    line = line.strip().strip("\"'\u201c\u201d\u2018\u2019*# ").rstrip(".!?;:-\u2013\u2014 ")
    if not line or len(line) > 100:
        return ""
    if book_title and _key(line) == _key(book_title):
        return ""
    if recent_titles and any(_key(line) == _key(rt) for rt in recent_titles):
        return ""
    return line


def polish_title(settings, prompts, gl, raw_title, book_title="", chapter_num=None, polished_text="", recent_titles=None,
                 force_from_text=False):
    raw = strip_book_title(raw_title, book_title)
    bare = "" if force_from_text else strip_book_title(epub_io.bare_title(raw), book_title)
    c = _ctx(settings, gl, prompts, chapter_num, text=polished_text or raw_title)
    c["glossary_block"] = _gblock(prompts.get("polish", {}), c)
    if bare:
        sec = prompts.get("title", {})
        try:
            out, _r = ollama_chat(settings, fill(sec.get("system", ""), c),
                                  fill(sec.get("user", "{title}"), {"title": bare, "book_title": book_title or ""}), temperature=0.2)
        except Exception:
            return bare
        out = (out.strip().split("\n") or [""])[0].strip().strip("\"'\u201c\u201d*# ")
        out = strip_book_title(epub_io.bare_title(out), book_title)
        out = epub_io.bare_title(strip_book_title(out, book_title))
        return out if 0 < len(out) <= 150 else bare
    # 1.5.0: number-only chapter (e.g. "Chapter 41") -> generate a short title from the polished chapter content
    if not (polished_text or "").strip():
        return ""
    sec = prompts.get("title_from_text", {})
    if not sec:
        return ""
    rec = [str(r).strip() for r in (recent_titles or []) if str(r).strip()][-12:]
    rec_block = "\n".join("- " + r for r in rec) if rec else "(none yet)"
    try:
        out, _r = ollama_chat(
            settings,
            fill(sec.get("system", ""), c),
            fill(sec.get("user", "{text}"), {
                "book_title": book_title or "",
                "chapter_num": str(chapter_num or ""),
                "recent_titles": rec_block,
                "text": _title_excerpt(polished_text),
            }),
            temperature=0.35,
        )
    except Exception:
        return ""
    return _clean_generated_title(out, book_title, rec)


GLOSSARY_ALIAS_RULE = (
    "Other names (1.4.3): when the chapter calls a character by a nickname, short name, pet name, courtesy name or a "
    "title form (\"Ah Lin\", \"Lin'er\", \"Miss Lin\", \"Brother Wu\", \"Ninth Brother\") and it is clear WHO is meant, do "
    "not list that name as a separate character. Put it in that character's \"aliases\" list instead: {\"name\": \"<full "
    "name, spelled as in the known glossary>\", \"gender\": \"...\", \"pronouns\": \"...\", \"notes\": \"...\", \"aliases\": "
    "[\"Ah Lin\"]}. If only the other name is written in this chapter, give {\"name\": \"Ah Lin\", \"alias_of\": \"<full name "
    "from the known glossary>\"}. Only do this when it is certainly the same person: a relative, master, servant, "
    "companion or someone else with the same surname is a different character, and \"Mr. X\" and \"Mrs. X\" are two "
    "people. Write aliases exactly as the text writes them.")


def extract_glossary(settings, prompts, gl, chapter_title, text, chapter_num=None):
    sec = prompts.get("glossary", {})
    n = int(settings.get("glossary_source_chars", 9000))
    c = _ctx(settings, gl, prompts, chapter_num, rule=False, text=text[:n])
    vals = {"glossary": c["glossary"], "chapter_title": chapter_title, "text": text[:n], "name_instructions": c["name_instructions"]}
    system = fill(sec.get("system", ""), vals)
    ar = sec.get("alias_rule") if isinstance(sec.get("alias_rule"), str) and sec.get("alias_rule").strip() else GLOSSARY_ALIAS_RULE
    if "alias_of" not in system:
        system = system + "\n" + ar          # 1.4.3: other names go into aliases / alias_of, not new characters
    extra = _gt_text(prompts, "extract_rule").strip()
    if extra:
        system = system + "\n" + extra
    for attempt in range(2):
        try:
            out, _r = ollama_chat(settings, system, fill(sec.get("user", "{text}"), vals), fmt="json", temperature=0.1)
        except Exception:
            continue
        obj = _parse_json_obj(out)
        if isinstance(obj, dict):
            return obj
    return None


# ---------------------------------------------------------------- background worker

JOB = {"running": False, "slug": None, "state": "idle", "current_ch": None, "current_part": "", "done_in_run": 0,
       "total_in_run": 0, "errors_in_run": 0, "avg_sec_per_ch": None, "eta_sec": None, "last_error": "", "message": "",
       "started": None, "finished": None, "range": None}
_STOP = threading.Event()
BUSY_CHECKS = []   # other background jobs (glossary review) register a function returning "why not" or ""
_THREAD = None


def job_status(slug=None):
    with _LOCK:
        s = dict(JOB)
    if slug and s.get("slug") != slug:
        s = {"running": False, "slug": slug, "state": "idle", "other_running": JOB.get("running"), "other_slug": JOB.get("slug")}
    return s


def _set(**kw):
    with _LOCK:
        JOB.update(kw)


def start_job(slug, start_ch=None, end_ch=None, force=False, only=None):
    global _THREAD
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a job is already running (%s); stop it first" % JOB.get("slug"))
        for check in BUSY_CHECKS:
            msg = check()
            if msg:
                raise RuntimeError(msg)
        proj = load_project(slug)
        if not proj:
            raise KeyError(slug)
        if not (proj.get("settings") or {}).get("model"):
            raise ValueError("choose an Ollama model first")
        nums = [int(c["num"]) for c in proj["chapters"]]
        last = nums[-1] if nums else 0
        a = max(1, int(start_ch or 1))
        b = min(int(end_ch or last), last)
        if a > b:
            raise ValueError("empty chapter range")
        if only is not None:
            # 1.3.10: retry failed chapters: polish exactly these chapters and nothing between them
            want = {int(n) for n in only}
            todo = [c["num"] for c in proj["chapters"] if int(c["num"]) in want]
            if not todo:
                raise ValueError("no chapters to retry")
            a, b = min(todo), max(todo)
            force = True
        else:
            todo = [c["num"] for c in proj["chapters"] if a <= int(c["num"]) <= b and (force or c.get("status") != "done")]
        _STOP.clear()
        JOB.update({"running": True, "slug": slug, "state": "running", "current_ch": None, "current_part": "", "done_in_run": 0,
                    "total_in_run": len(todo), "errors_in_run": 0, "avg_sec_per_ch": None, "eta_sec": None, "last_error": "",
                    "message": "starting", "started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": None, "range": [a, b],
                    "force": bool(force)})
        log_event("polish start %s: %d chapters" % (slug, len(todo)))
        _THREAD = threading.Thread(target=_worker, args=(slug, todo), name="polisher-worker", daemon=True)
        _THREAD.start()
        return job_status(slug)


def log_event(msg):
    """1.3.9: real events go to polisher.log (the per-request web log is turned off)."""
    try:
        print("[polisher] %s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)
    except Exception:
        pass


def reset_working_chapters(reason=""):
    """1.3.9: a chapter left "working" (the app was quit while it was being polished) goes back to "pending"."""
    n = 0
    try:
        dirs = sorted(d for d in PROJECTS_DIR.iterdir() if (d / "project.json").exists())
    except OSError:
        return 0
    for d in dirs:
        with _LOCK:
            try:
                p = read_json(d / "project.json")
            except Exception:
                continue
            changed = False
            for c in (p or {}).get("chapters", []) or []:
                if isinstance(c, dict) and c.get("status") == "working":
                    c["status"] = "pending"
                    changed = True
                    n += 1
            if changed:
                write_json(d / "project.json", p)
    if n:
        log_event("%d chapter(s) left 'working' set back to 'pending'%s" % (n, (" (%s)" % reason) if reason else ""))
    return n


def retry_failed(slug, nums=None):
    """1.3.10: polish failed chapters again: the given chapter numbers (only those that are failed), or all failed ones.
    Only those chapters are polished; chapters between them are not touched."""
    proj = load_project(slug)
    if not proj:
        raise KeyError(slug)
    failed = [int(c["num"]) for c in proj.get("chapters", []) if c.get("status") == "error"]
    if nums:
        want = {int(n) for n in nums}
        failed = [n for n in failed if n in want]
    if not failed:
        raise ValueError("no failed chapters to retry")
    log_event("retry failed chapters of %s: %s" % (slug, ", ".join(str(n) for n in failed[:50])))
    return start_job(slug, only=failed)


def stop_job():
    log_event("polish stop requested")
    _STOP.set()
    with _LOCK:
        if JOB.get("running"):
            JOB["state"] = "stopping"
            JOB["message"] = "stopping after the current chapter"
    return job_status()


def _polish_chapter(slug, num, settings, prompts, book_title):
    proj = load_project(slug)
    ch = next(c for c in proj["chapters"] if int(c["num"]) == int(num))
    raw_src = read_text(src_path(slug, num))
    use_pol = settings.get("polish_input") == "polished" and pol_path(slug, num).is_file()
    base_pol = read_text(pol_path(slug, num)) if use_pol else ""
    src = base_pol if base_pol.strip() else raw_src
    gl = load_glossary(slug)
    raw_title = ch.get("title") or ""
    if settings.get("auto_glossary"):
        _set(current_part="glossary")
        found = extract_glossary(settings, prompts, gl, raw_title, src, num)
        if found:
            with _LOCK:
                gl2 = load_glossary(slug)  # re-read so a user edit made meanwhile wins
                if merge_glossary(gl2, found, num, src):
                    save_glossary(slug, gl2, machine=True)
                gl = gl2
    pre_rx, pre_lut = _get_prenorm_engine(slug, gl)
    chunks = chunk_text(src, settings.get("chunk_words", 1400))
    out_parts, prev_tail, condensed = [], _prev_chapter_tail(slug, proj, num), []
    for i, chunk in enumerate(chunks, 1):
        _set(current_part=("part %d/%d" % (i, len(chunks))) if len(chunks) > 1 else "text")
        if chunk.strip() == epub_io.SCENE_BREAK:
            out_parts.append(chunk)
            continue
        chunk_in = pre_rx.sub(lambda m: pre_lut[m.group(0)]["target"], chunk) if pre_rx is not None else chunk
        pol = polish_passage(settings, prompts, gl, book_title, epub_io.bare_title(raw_title) or raw_title, chunk_in, i, len(chunks), prev_tail, num, condensed)
        out_parts.append(pol)
        tail = [p for p in split_paragraphs(pol) if p != epub_io.SCENE_BREAK][-2:]
        prev_tail = "\n\n".join(tail)[-800:]
    text = split_dialogue_speakers(clean_model_text("\n\n".join(out_parts), {}))
    ptitle = ""
    if settings.get("polish_titles"):
        _set(current_part="title")
        ptitle = polish_title(settings, prompts, gl, raw_title, book_title, num,
                              polished_text=text, recent_titles=_recent_polished_titles(proj, num, 12))
    write_text(pol_path(slug, num), text)
    return text, ptitle, condensed


def _worker(slug, todo):
    prompts = load_prompts()
    times = []
    try:
        proj = load_project(slug)
        settings = dict(default_settings())
        settings.update(proj.get("settings") or {})
        book_title = proj.get("title", "")
        if (settings.get("polish_synopsis") and (proj.get("synopsis") or "").strip()
                and not (proj.get("synopsis_polished") or "").strip() and not _STOP.is_set()):
            _set(message="polishing synopsis", current_part="synopsis")
            try:
                sec = prompts.get("synopsis", {})
                c = _ctx(settings, load_glossary(slug), prompts)
                c["glossary_block"] = _gblock(prompts.get("polish", {}), c)
                out, _r = ollama_chat(settings, fill(sec.get("system", ""), c),
                                      fill(sec.get("user", "{text}"), {"book_title": book_title, "text": proj["synopsis"]}))
                out = clean_model_text(out, prompts)
                if out:
                    with _LOCK:
                        p2 = load_project(slug)
                        p2["synopsis_polished"] = out
                        save_project(slug, p2)
            except Exception as e:
                _set(last_error="synopsis: %s" % e)
        for idx, num in enumerate(todo):
            if _STOP.is_set():
                break
            t0 = time.time()
            _set(current_ch=num, message="polishing chapter %d" % num)
            set_chapter(slug, num, status="working", error=None, condensed=None)
            try:
                text, ptitle, condensed = _polish_chapter(slug, num, settings, prompts, book_title)
                dt = time.time() - t0
                fields = {"status": "done", "error": None, "sec": round(dt, 1), "polished_words": words(text),
                          "polished_at": time.strftime("%Y-%m-%d %H:%M:%S"), "edited": None,
                          "condensed": condensed or None}   # 1.4.6: accepted short (condensed) replies, for review
                if ptitle:
                    fields["polished_title"] = ptitle
                set_chapter(slug, num, **fields)
                times.append(dt)
            except Exception as e:
                set_chapter(slug, num, status="error", error=str(e)[:300])
                log_event("chapter %d of %s failed: %s" % (num, slug, str(e)[:300]))
                with _LOCK:
                    JOB["errors_in_run"] = JOB.get("errors_in_run", 0) + 1
                    JOB["last_error"] = "chapter %d: %s" % (num, str(e)[:300])
                if "ollama" in str(e).lower() and JOB.get("errors_in_run", 0) >= 3 and not times:
                    _set(message="Ollama keeps failing; stopped")
                    break
            with _LOCK:
                JOB["done_in_run"] = idx + 1
                recent = times[-20:]
                avg = (sum(recent) / len(recent)) if recent else None
                JOB["avg_sec_per_ch"] = round(avg, 1) if avg else None
                JOB["eta_sec"] = int(avg * (len(todo) - idx - 1)) if avg else None
        _set(state="stopped" if _STOP.is_set() else "done", message="stopped" if _STOP.is_set() else "finished")
        log_event("polish %s (%s): %d chapters this run, %d errors" % ("stopped" if _STOP.is_set() else "finished", slug,
                                                                       len(times), JOB.get("errors_in_run", 0)))
    except Exception as e:
        _set(state="error", last_error=str(e)[:300], message="job failed")
        log_event("polish job failed (%s): %s" % (slug, str(e)[:300]))
    finally:
        try:
            with _LOCK:
                p = load_project(slug)
                changed = False
                for c in p.get("chapters", []):
                    if c.get("status") == "working":
                        c["status"] = "pending"
                        changed = True
                if changed:
                    save_project(slug, p)
        except Exception:
            pass
        _set(running=False, current_ch=None, current_part="", eta_sec=None, finished=time.strftime("%Y-%m-%d %H:%M:%S"))


# ---------------------------------------------------------------- export

def export_book(slug, start_ch=None, end_ch=None, per_volume=0, fill_missing=False, include_synopsis=True):
    proj = load_project(slug)
    if not proj:
        raise KeyError(slug)
    nums = [int(c["num"]) for c in proj["chapters"]]
    a = int(start_ch or 1)
    b = int(end_ch or (nums[-1] if nums else 0))
    chapters = []
    for c in proj["chapters"]:
        n = int(c["num"])
        if not (a <= n <= b):
            continue
        if c.get("status") == "done":
            text = read_text(pol_path(slug, n))
            title = c.get("polished_title") or c.get("title") or ""
        elif fill_missing:
            text = read_text(src_path(slug, n))
            title = c.get("title") or ""
        else:
            continue
        if text.strip():
            chapters.append({"num": n, "title": title, "text": text})
    if not chapters:
        raise ValueError("no polished chapters in this range yet")
    out_dir = EXPORTS_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    synopsis = (proj.get("synopsis_polished") or proj.get("synopsis") or "") if include_synopsis else ""
    base = re.sub(r"[^\w\- ]+", "", proj.get("title") or slug).strip()[:80] or slug
    files = []
    per = int(per_volume or 0)
    if per > 0 and len(chapters) > per:
        for v, first, last, part in epub_io.split_volumes(chapters, per):
            vt = "%s - Volume %d (Ch %d\u2013%d)" % (proj.get("title") or slug, v, first, last)
            fn = "%s - Volume %02d (Ch %d-%d).epub" % (base, v, first, last)
            epub_io.write_epub(str(out_dir / fn), vt, part, author=proj.get("author", ""), language=proj.get("language", "en"),
                               synopsis=synopsis if v == 1 else None)
            files.append(fn)
    else:
        first, last = chapters[0]["num"], chapters[-1]["num"]
        fn = "%s (Ch %d-%d).epub" % (base, first, last)
        epub_io.write_epub(str(out_dir / fn), proj.get("title") or slug, chapters, author=proj.get("author", ""),
                           language=proj.get("language", "en"), synopsis=synopsis)
        files.append(fn)
    return {"files": files, "chapters": len(chapters)}


def list_exports(slug):
    d = EXPORTS_DIR / slug
    if not d.exists():
        return []
    out = []
    for f in d.iterdir():
        if f.suffix.lower() == ".epub":
            st = f.stat()
            out.append({"name": f.name, "size": st.st_size, "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
    return sorted(out, key=lambda x: x["name"])


# ---------------------------------------------------------------- 1.5.0: Whole-book "Scan Novel" pass
SCAN_JOB = {"running": False, "slug": None, "stage": "idle", "stage_label": "", "progress": "", "error": ""}
_SCAN_STOP = threading.Event()
_SCAN_THREAD = None
_SCAN_VALID_MODES = ("full_mtl", "light_polish", "tts_clean", "none")
_SCAN_NAME_RE = re.compile(r"\b[A-Z][a-zA-Z'\u2019-]{1,24}(?:\s+(?:of\s+)?[A-Z][a-zA-Z'\u2019-]{1,24}){0,2}\b")


def _scan_busy():
    with _LOCK:
        return "a novel scan is running" if SCAN_JOB.get("running") else ""


BUSY_CHECKS.append(_scan_busy)


def _scan_path(slug):
    return pdir(slug) / "scan.json"


def scan_result(slug):
    d = read_json(_scan_path(slug), None)
    return d if isinstance(d, dict) else None


def scan_status(slug=None):
    with _LOCK:
        j = dict(SCAN_JOB)
    if slug and j.get("running") and j.get("slug") != slug:
        j["other_running"] = True
        j["other_slug"] = j.get("slug")
        j["running"] = False
    if slug:
        j["result"] = scan_result(slug)
    return j


def _scan_set(**kw):
    with _LOCK:
        SCAN_JOB.update(kw)


def _excerpt_words(text, max_words=750):
    t = (text or "").replace(epub_io.SCENE_BREAK, "\n\n").strip()
    ws = t.split()
    if len(ws) <= max_words:
        return t
    return " ".join(ws[:max_words])


def _is_mid_sentence(text, start):
    i = start - 1
    while i >= 0 and text[i] in " \t":
        i -= 1
    if i < 0:
        return False
    ch = text[i]
    if ch in "\n\r.!?:;\u201c\u201d\"\u2018'\u2026\u3002\uff01\uff1f":
        return False
    return True


def scan_book_candidates(slug):
    """Step A (deterministic code pass): scan every source chapter for proper-name candidates,
    frequencies, twin clusters, and early/middle/late excerpts for quality assessment."""
    proj = load_project(slug)
    chs = proj.get("chapters", []) or []
    total_ch = len(chs)
    if not total_ch:
        return {"candidates": [], "clusters": [], "excerpts": [], "total_chapters": 0}

    # First pass: collect raw capitalized candidates + build whole-book WordStats
    raw_counts = {}      # key -> {"display": best_str, "count": int, "mid": int, "first_ch": int, "chs": set, "ctx": str}
    all_words = set()
    ch_texts = {}
    for ch in chs:
        num = int(ch.get("num") or 0)
        txt = read_text(src_path(slug, num))
        ch_texts[num] = txt
        for m in _SCAN_NAME_RE.finditer(txt):
            cand = re.sub(r"\s+", " ", m.group(0)).strip()
            k = _key(cand)
            if not k or len(cand) > 50:
                continue
            mid = _is_mid_sentence(txt, m.start())
            rec = raw_counts.get(k)
            if rec is None:
                s0 = max(0, m.start() - 55)
                s1 = min(len(txt), m.end() + 65)
                ctx = re.sub(r"\s+", " ", txt[s0:s1]).strip()
                raw_counts[k] = {"display": cand, "count": 1, "mid": 1 if mid else 0, "first_ch": num, "chs": {num}, "ctx": ctx}
                for w in re.findall(r"[A-Za-z]+", cand):
                    all_words.add(w)
            else:
                rec["count"] += 1
                if mid:
                    rec["mid"] += 1
                rec["chs"].add(num)
                if num < rec["first_ch"]:
                    rec["first_ch"] = num

    stats = wordcheck.WordStats(list(all_words))
    for num, txt in ch_texts.items():
        stats.add(txt)

    min_mid = 1 if total_ch <= 5 else 2
    min_cnt = 2 if total_ch <= 5 else 3
    filtered = []
    for k, rec in raw_counts.items():
        name = rec["display"]
        if rec["count"] < min_cnt and rec["mid"] < min_mid:
            continue
        if rec["mid"] < min_mid and len(rec["chs"]) < 2:
            continue
        if auto_name_problem(name, stats):
            continue
        filtered.append({
            "name": name,
            "count": rec["count"],
            "mid": rec["mid"],
            "chapters": len(rec["chs"]),
            "first_ch": rec["first_ch"],
            "ctx": rec["ctx"][:140],
        })
    filtered.sort(key=lambda x: (-x["chapters"], -x["count"], x["first_ch"]))
    top = filtered[:120]

    # Cluster spelling/transliteration twins among top candidates
    used = set()
    clusters = []
    for i, item in enumerate(top):
        if i in used:
            continue
        used.add(i)
        grp = [item]
        for j in range(i + 1, len(top)):
            if j in used:
                continue
            other = top[j]
            if not title_conflict(item["name"], {"name": other["name"]}) and is_spelling_twin(item["name"], other["name"]):
                grp.append(other)
                used.add(j)
        clusters.append(grp)

    # Pick early (~10%), middle (~50%), and late (~85%) excerpts
    idxs = sorted({
        max(0, min(total_ch - 1, int(round((total_ch - 1) * 0.10)))),
        max(0, min(total_ch - 1, int(round((total_ch - 1) * 0.50)))),
        max(0, min(total_ch - 1, int(round((total_ch - 1) * 0.85)))),
    })
    excerpts = []
    for idx in idxs:
        num = int(chs[idx].get("num") or (idx + 1))
        excerpts.append({"chapter": num, "text": _excerpt_words(ch_texts.get(num, ""), 750)})
    while len(excerpts) < 3 and excerpts:
        excerpts.append(excerpts[-1])

    return {"candidates": top, "clusters": clusters, "excerpts": excerpts, "total_chapters": total_ch, "stats": stats}


def start_scan(slug):
    global _SCAN_THREAD
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before scanning")
        for chk in BUSY_CHECKS:
            try:
                why = chk()
            except Exception:
                why = ""
            if why:
                raise RuntimeError(why)
        load_project(slug)
        _SCAN_STOP.clear()
        SCAN_JOB.update({
            "running": True,
            "slug": slug,
            "stage": "code_scan",
            "stage_label": "Scanning chapters for names & spelling twins...",
            "progress": "Step 1/3: code scan",
            "error": "",
        })
        _SCAN_THREAD = threading.Thread(target=_scan_worker, args=(slug,), daemon=True)
        _SCAN_THREAD.start()
    return scan_status(slug)


def stop_scan():
    with _LOCK:
        if SCAN_JOB.get("running"):
            _SCAN_STOP.set()
            SCAN_JOB["stage_label"] = "Stopping scan..."
    return scan_status()


def _scan_mode_label(prompts, mode):
    if mode == "none":
        return "No polish needed (Listen-ready)"
    m = (prompts.get("modes") or {}).get(mode)
    return m.get("label", mode) if isinstance(m, dict) else mode


def _scan_worker(slug):
    prompts = load_prompts()
    try:
        proj = load_project(slug)
        settings = dict(default_settings())
        settings.update(proj.get("settings") or {})
        book_title = proj.get("title", "")

        # Step A: Deterministic code pass
        _scan_set(stage="code_scan", stage_label="Scanning all chapters for names & spelling twins...", progress="Step 1/3: code scan")
        data = scan_book_candidates(slug)
        if _SCAN_STOP.is_set():
            _scan_set(running=False, stage="stopped", stage_label="Scan stopped", progress="")
            return

        # Step B1: Text-quality & preset recommender (1 Ollama call)
        _scan_set(stage="quality_check", stage_label="Checking prose & translation quality...", progress="Step 2/3: quality check")
        quality_res = {
            "recommended_mode": "full_mtl",
            "recommended_label": _scan_mode_label(prompts, "full_mtl"),
            "quality": "rough_mtl",
            "reason": "Default recommendation (quality check skipped).",
            "issues": [],
        }
        qsec = prompts.get("scan_quality", {})
        ex = data.get("excerpts") or []
        if qsec and ex:
            vals = {
                "book_title": book_title,
                "early_ch": str(ex[0]["chapter"]),
                "early_text": ex[0]["text"],
                "mid_ch": str(ex[1]["chapter"]) if len(ex) > 1 else str(ex[0]["chapter"]),
                "mid_text": ex[1]["text"] if len(ex) > 1 else ex[0]["text"],
                "late_ch": str(ex[2]["chapter"]) if len(ex) > 2 else str(ex[-1]["chapter"]),
                "late_text": ex[2]["text"] if len(ex) > 2 else ex[-1]["text"],
            }
            try:
                raw_q, _r = ollama_chat(settings, qsec.get("system", ""), fill(qsec.get("user", ""), vals), fmt="json", temperature=0.1)
                parsed_q = _parse_json_obj(raw_q) or {}
                rec_mode = str(parsed_q.get("recommended_mode") or "").strip().lower()
                if rec_mode not in _SCAN_VALID_MODES:
                    rec_mode = "full_mtl"
                issues = [str(x).strip()[:60] for x in (parsed_q.get("issues") or []) if str(x).strip()][:5]
                reason = str(parsed_q.get("reason") or "").strip()[:300] or ("Recommended preset: " + _scan_mode_label(prompts, rec_mode))
                quality_res = {
                    "recommended_mode": rec_mode,
                    "recommended_label": _scan_mode_label(prompts, rec_mode),
                    "quality": str(parsed_q.get("quality") or "").strip()[:40],
                    "reason": reason,
                    "issues": issues,
                }
            except Exception as e:
                log_event("scan quality check (%s) warning: %s" % (slug, e))
                quality_res["reason"] = "Quality check could not reach Ollama (%s)." % str(e)[:120]

        if _SCAN_STOP.is_set():
            _scan_set(running=False, stage="stopped", stage_label="Scan stopped", progress="")
            return

        # Step B2: Bounded glossary & twin confirmation (up to 3 batches of ~35 clusters)
        clusters = data.get("clusters") or []
        gsec = prompts.get("scan_glossary", {})
        c_ctx = _ctx(settings, empty_glossary(), prompts)
        batch_size = 35
        batches = [clusters[i:i + batch_size] for i in range(0, min(len(clusters), batch_size * 3), batch_size)]
        chars_added = 0
        aliases_added = 0
        terms_added = 0
        twin_clusters_found = sum(1 for grp in clusters if len(grp) > 1)

        with _LOCK:
            gl_before = load_glossary(slug)
            before_chars = len(gl_before.get("characters", []))
            before_aliases = sum(len(c.get("aliases") or []) for c in gl_before.get("characters", []))
            before_terms = len(gl_before.get("terms", []))

        for bi, batch in enumerate(batches, 1):
            if _SCAN_STOP.is_set():
                _scan_set(running=False, stage="stopped", stage_label="Scan stopped", progress="")
                return
            _scan_set(
                stage="glossary_scan",
                stage_label="Confirming characters & spelling twins (%d/%d)..." % (bi, len(batches)),
                progress="Step 3/3: glossary batch %d/%d" % (bi, len(batches)),
            )
            lines = []
            for grp in batch:
                lead = grp[0]
                if len(grp) > 1:
                    variants = ", ".join("%s (%dx, ch%d)" % (x["name"], x["count"], x["first_ch"]) for x in grp)
                    lines.append("- TWIN CLUSTER: %s | context: %s" % (variants, lead["ctx"]))
                else:
                    lines.append("- %s (%dx across %d ch, first ch%d) | context: %s"
                                 % (lead["name"], lead["count"], lead["chapters"], lead["first_ch"], lead["ctx"]))
            if not lines or not gsec:
                continue
            try:
                raw_g, _r = ollama_chat(
                    settings,
                    gsec.get("system", ""),
                    fill(gsec.get("user", ""), {
                        "book_title": book_title,
                        "name_instructions": c_ctx.get("name_instructions", ""),
                        "candidates": "\n".join(lines),
                    }),
                    fmt="json",
                    temperature=0.1,
                )
                found = _parse_json_obj(raw_g)
                if isinstance(found, dict):
                    # Map first_ch from code scan so characters keep their true first chapter
                    first_map = {_key(x["name"]): x["first_ch"] for grp in batch for x in grp}
                    with _LOCK:
                        gl2 = load_glossary(slug)
                        if merge_glossary(gl2, found, 1, None, stats=data.get("stats")):
                            for ce in gl2.get("characters", []):
                                if ce.get("auto") and ce.get("first_ch") == 1:
                                    fc = first_map.get(_key(ce.get("name")))
                                    if fc:
                                        ce["first_ch"] = fc
                            save_glossary(slug, gl2, machine=True)
            except Exception as e:
                log_event("scan glossary batch %d (%s) warning: %s" % (bi, slug, e))

        _scan_set(stage="cleaning", stage_label="Cleaning existing glossary entries & spelling twins...", progress="Step 3/3: cleaning glossary")
        cleaned = clean_glossary(slug)
        with _LOCK:
            gl_after = load_glossary(slug)
            after_chars = len(gl_after.get("characters", []))
            after_aliases = sum(len(c.get("aliases") or []) for c in gl_after.get("characters", []))
            after_terms = len(gl_after.get("terms", []))
            chars_added = max(0, after_chars - before_chars)
            aliases_added = max(0, after_aliases - before_aliases)
            terms_added = max(0, after_terms - before_terms)

        res = {
            "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total_chapters": data.get("total_chapters", 0),
            "candidates_checked": len(data.get("candidates") or []),
            "twin_clusters_found": twin_clusters_found,
            "recommended_mode": quality_res["recommended_mode"],
            "recommended_label": quality_res["recommended_label"],
            "quality": quality_res["quality"],
            "reason": quality_res["reason"],
            "issues": quality_res["issues"],
            "characters_added": chars_added,
            "aliases_merged": aliases_added,
            "terms_added": terms_added,
            "total_characters": after_chars,
            "total_terms": after_terms,
            "cleaned": {
                "removed_characters": cleaned.get("removed_characters", 0),
                "removed_aliases": cleaned.get("removed_aliases", 0),
                "merged_twins": cleaned.get("merged_twins", 0),
                "removed_terms": cleaned.get("removed_terms", 0),
            },
        }
        write_json(_scan_path(slug), res)
        log_event("scan finished (%s): recommended=%s, +%d chars, +%d twin aliases, +%d terms"
                  % (slug, res["recommended_mode"], chars_added, aliases_added, terms_added))
        _scan_set(running=False, stage="done", stage_label="Scan complete", progress="", error="")
    except Exception as e:
        log_event("scan failed (%s): %s" % (slug, str(e)[:300]))
        _scan_set(running=False, stage="error", stage_label="Scan failed", progress="", error=str(e)[:300])


# ---------------------------------------------------------------- 1.5.1: Clean Glossary + Apply Glossary to Chapters
def _is_user_edited(entry):
    """True when a glossary entry was created or edited by the user (protected from automatic cleaning)."""
    if not isinstance(entry, dict):
        return False
    return bool(entry.get("edited")) or not bool(entry.get("auto"))


def _are_mergeable_twins(a, b):
    """1.5.1: True when two automatic character rows are spelling/transliteration twins (or title + twin like
    'Count Felomon' and 'Felemon') that can be safely merged into one canonical character."""
    na = str(a.get("name") or "").strip()
    nb = str(b.get("name") or "").strip()
    if not na or not nb:
        return False
    if title_conflict(na, b) or title_conflict(nb, a):
        return False
    ga = _norm_gender(a.get("gender"))
    gb = _norm_gender(b.get("gender"))
    if ga in ("male", "female") and gb in ("male", "female") and ga != gb:
        return False
    if is_spelling_twin(na, nb):
        return True
    # Title + single-name twin: e.g. "Count Felomon" and "Felomon" / "Felemon", or "Lady Joan" and "Jeanne"
    ca = _core_name_tokens(na)
    cb = _core_name_tokens(nb)
    if len(ca) == 1 and len(cb) == 1 and len(ca[0]) >= 4 and len(cb[0]) >= 4:
        if ca[0] == cb[0] or is_spelling_twin(ca[0], cb[0]):
            return True
    return False


def _canonical_rank(c):
    """Higher tuple wins as canonical name when merging two automatic spelling-twin rows."""
    name = str(c.get("name") or "").strip()
    toks = [t.lower() for t in re.findall(r"[A-Za-z]+", name)]
    has_title = 1 if (len(toks) >= 2 and (toks[0] in _GENERIC_ALIAS_WORDS or toks[0] in wordcheck.TITLE_WORDS)) else 0
    seen = int(c.get("seen") or 1)
    first_ch = int(c.get("first_ch") or 999999)
    has_gender = 1 if _norm_gender(c.get("gender")) in ("male", "female", "nonbinary") else 0
    has_notes = 1 if _clean_auto_note(c.get("notes")) else 0
    # Prefer untitled canonical name over titled variant, then higher seen, earlier chapter, better metadata
    return (1 - has_title, seen, has_gender + has_notes, -first_ch, -len(name))


def book_word_stats(slug, gl=None):
    """1.5.2: Build book-level wordcheck.WordStats over all source chapters for every word in the glossary
    so real Western/mythological names written capitalized mid-sentence (Lucifer, Edward, Zeus, Stephen, Hercules,
    Cain, Klein, Douglas, Allen, Hamlet...) are proven proper names and never dropped as common English."""
    proj = load_project(slug)
    cand = set()
    if isinstance(gl, dict):
        for c in gl.get("characters", []) or []:
            if not isinstance(c, dict):
                continue
            for field in (c.get("name"), c.get("target")):
                for w in re.findall(r"[A-Za-z]+", str(field or "")):
                    cand.add(w)
            for a in (c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []:
                for w in re.findall(r"[A-Za-z]+", str(a or "")):
                    cand.add(w)
    if not cand:
        return None
    stats = wordcheck.WordStats(list(cand))
    for ch in proj.get("chapters", []) or []:
        p = src_path(slug, int(ch.get("num") or 0))
        if p.is_file():
            stats.add(read_text(p))
    return stats


def restore_latest_glossary_backup(slug):
    """1.5.2: Restore the newest backup from glossary_backups/ in one click."""
    baks = list_glossary_backups(slug)
    if not baks:
        raise FileNotFoundError("no glossary backups found")
    return restore_glossary_backup(slug, baks[0]["name"])


def clean_glossary(slug):
    """1.5.2: Clean existing glossary entries without touching user-edited rows, using whole-book WordStats:
      1. Remove non-edited character entries that fail auto_name_problem(name, stats) (groups/tribes, sound effects, titles).
      2. Strip non-edited character aliases failing alias_problem(a, stats) or can_verify_alias.
      3. Merge already-split non-edited spelling-twin character rows into one canonical character.
      4. Prune self-mapping no-op terms.
    Always saves a glossary backup first if changes are made."""
    with _LOCK:
        raw_gl = read_json(pdir(slug) / "glossary.json", None)
        if not isinstance(raw_gl, dict):
            raw_gl = empty_glossary()
        raw_terms = [t for t in (raw_gl.get("terms") or []) if isinstance(t, dict)]
        gl = load_glossary(slug)
        stats = book_word_stats(slug, gl)
        removed_terms = sum(1 for t in raw_terms if is_noop_term(t.get("source"), t.get("target")))

        removed_characters = 0
        removed_aliases = 0
        merged_twins = 0
        details = []
        warnings = []
        gl_ctx = _glossary_name_context(gl)

        # Step 1 & 2: filter invalid non-edited characters and clean their aliases + prompt-echo notes.
        # User-edited rows (auto: false) are NEVER silently deleted; unsafe aliases on them are surfaced in warnings.
        kept = []
        for c in gl.get("characters", []) or []:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            if not name:
                continue
            if _is_user_edited(c):
                canon = str(c.get("target") or "").strip() or name
                for a in alias_list(c.get("aliases") or [], name):
                    why_u = _unsafe_replace_reason(a, canon, gl_ctx=gl_ctx, stats=stats, is_term=False)
                    if why_u:
                        warnings.append({"kind": "alias", "source": a, "target": canon, "reason": why_u})
                kept.append(c)
                continue
            why = auto_name_problem(name, stats)
            if why:
                removed_characters += 1
                details.append("Removed character '%s' (%s)" % (name, why))
                continue
            if c.get("notes"):
                cn = _clean_auto_note(c.get("notes"))
                if cn != c.get("notes"):
                    c["notes"] = cn
            als = alias_list(c.get("aliases") or [], name)
            if als:
                good_als = []
                for a in als:
                    if alias_problem(a, stats) or title_conflict(a, c) or not can_verify_alias(a, c, gl_ctx=gl_ctx):
                        removed_aliases += 1
                        details.append("Removed alias '%s' from '%s'" % (a, name))
                    else:
                        good_als.append(a)
                c["aliases"] = good_als
            kept.append(c)

        # Flag unsafe glossary terms for review without deleting them
        for t in gl.get("terms", []) or []:
            if not isinstance(t, dict):
                continue
            tsrc = str(t.get("source") or "").strip()
            ttgt = str(t.get("target") or "").strip()
            if not tsrc or not ttgt or _key(tsrc) == _key(ttgt):
                continue
            why_t = _unsafe_replace_reason(tsrc, ttgt, gl_ctx=gl_ctx, stats=stats, is_term=True)
            if why_t:
                warnings.append({"kind": "term", "source": tsrc, "target": ttgt, "reason": why_t})

        # Step 3: merge already-split non-edited spelling-twin rows
        merged_into = {}  # index -> canonical index
        for i in range(len(kept)):
            if i in merged_into or _is_user_edited(kept[i]):
                continue
            for j in range(i + 1, len(kept)):
                if j in merged_into or _is_user_edited(kept[j]):
                    continue
                if _are_mergeable_twins(kept[i], kept[j]):
                    # Pick higher-ranked canonical entry
                    if _canonical_rank(kept[j]) > _canonical_rank(kept[i]):
                        canon_idx, src_idx = j, i
                    else:
                        canon_idx, src_idx = i, j
                    canon, src_c = kept[canon_idx], kept[src_idx]
                    src_name = str(src_c.get("name") or "").strip()
                    canon_name = str(canon.get("name") or "").strip()
                    cand_als = list(canon.get("aliases") or [])
                    if src_name and not alias_problem(src_name, stats) and not title_conflict(src_name, canon) and can_verify_alias(src_name, canon, gl_ctx=gl_ctx):
                        cand_als.append(src_name)
                    for a in (src_c.get("aliases") or []):
                        if not alias_problem(a, stats) and not title_conflict(a, canon) and can_verify_alias(a, canon, gl_ctx=gl_ctx):
                            cand_als.append(a)
                    canon["aliases"] = alias_list(cand_als, canon_name)
                    canon["seen"] = int(canon.get("seen") or 1) + int(src_c.get("seen") or 1)
                    if src_c.get("first_ch") and (not canon.get("first_ch") or int(src_c["first_ch"]) < int(canon["first_ch"])):
                        canon["first_ch"] = src_c["first_ch"]
                    for f in ("gender", "pronouns", "notes"):
                        sv = _clean_auto_note(src_c.get(f)) if f == "notes" else str(src_c.get(f) or "").strip()
                        if sv and (not (canon.get(f) or "").strip() or (canon.get(f) or "").lower() == "unknown"):
                            canon[f] = sv[:200]
                    merged_into[src_idx] = canon_idx
                    merged_twins += 1
                    details.append("Merged twin '%s' -> '%s'" % (src_name, canon_name))
                    if src_idx == i:
                        break

        final_chars = [c for idx, c in enumerate(kept) if idx not in merged_into]
        gl["characters"] = final_chars

        changed = bool(removed_characters or removed_aliases or merged_twins or removed_terms)
        bk = ""
        if changed:
            bk = backup_glossary(slug)
            save_glossary(slug, gl, machine=True)
            _notify_listen_cache_clear(slug)
            log_event("clean_glossary (%s): -%d chars, -%d aliases, %d twin merges, -%d no-op terms, %d warnings (backup %s)"
                      % (slug, removed_characters, removed_aliases, merged_twins, removed_terms, len(warnings), bk))
        return {
            "removed_characters": removed_characters,
            "removed_aliases": removed_aliases,
            "merged_twins": merged_twins,
            "removed_terms": removed_terms,
            "total_characters": len(gl["characters"]),
            "total_terms": len(gl["terms"]),
            "details": details[:100],
            "warnings": warnings[:100],
            "warning_count": len(warnings),
            "backup": bk,
        }


def _undo_apply_path(slug):
    return pdir(slug) / "glossary_apply_undo.json"


def can_undo_glossary_apply(slug):
    return _undo_apply_path(slug).is_file()


def _unsafe_replace_reason(source, target="", gl_ctx=None, stats=None, is_term=False):
    """1.5.6: Why a source -> target rule is unsafe for deterministic whole-book replacement, or '' when safe.
    Applies to BOTH character aliases/renames and glossary terms:
      - Blocks 1-2 letter fragments ('Mu').
      - Blocks single-token generic/title/ordinary words, single-token self-prefixes ('Murong' -> 'Murong Lingran',
        'Gobu' -> 'Gobu Yue', 'Church' -> 'Holy Church'), and single tokens shared with another character's name
        ('Xiao' -> 'Murong Lingran' when 'Mrs. Xiao' / 'Xiao Shi' exist).
      - Blocks title + shared-surname forms ('Sister Murong', 'Miss Murong') when multiple characters share that surname."""
    s = str(source or "").strip()
    t = str(target or "").strip()
    if not s or len(s) <= 2:
        return "1-2 letter fragment"
    alpha = re.sub(r"[^A-Za-z]", "", s)
    if alpha and len(alpha) <= 2:
        return "1-2 letter fragment"
    if not is_term and alias_problem(s, stats):
        return alias_problem(s, stats)
    src_toks = [w.lower() for w in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", s))]
    tgt_toks = [w.lower() for w in re.findall(r"[A-Za-z]+", re.sub(r"['\u2019]s\b", "", t))]
    tcc = (gl_ctx or {}).get("token_char_count") or {}
    ctbc = (gl_ctx or {}).get("char_tokens_by_canon") or {}
    tgt_key = _key(t)
    if len(src_toks) == 1:
        w = src_toks[0]
        if w in _GENERIC_ALIAS_WORDS or w in wordcheck.TITLE_WORDS or w in _SOUND_EFFECT_WORDS or wordcheck.is_ordinary_word(w, stats):
            return "generic or ordinary single word"
        if tgt_toks and w in tgt_toks:
            return "single token inside its own target"
        if tcc.get(w, 0) >= 2:
            return "shared surname/token across multiple characters"
        if any(w in toks for ck, toks in ctbc.items() if ck != tgt_key):
            return "shared token with another character"
    # Multi-word source that is only title/generic words + a single shared character surname (e.g. "Sister Murong")
    src_core = _core_name_tokens(s)
    if len(src_core) == 1 and tcc.get(src_core[0], 0) >= 2:
        non_core = [w for w in src_toks if w != src_core[0]]
        if not non_core or all(w in _GENERIC_ALIAS_WORDS or w in wordcheck.TITLE_WORDS or w in _DIMINUTIVE_WORDS for w in non_core):
            return "title + shared surname across multiple characters"
    return ""


def _is_safe_replace_alias(alias, stats=None, target="", gl_ctx=None):
    """1.5.6: True when an alias is safe for deterministic whole-book replacement."""
    return not _unsafe_replace_reason(alias, target=target, gl_ctx=gl_ctx, stats=stats, is_term=False)


def build_glossary_replace_rules(gl, stats=None):
    """1.5.6: Build deterministic longest-first whole-word replacement rules from glossary terms and safe character
    aliases/targets. Enforces the same safety guardrails on BOTH terms and aliases (no 1-2 letter fragments, no
    single-token self-prefixes, no generic words, and no shared character surnames)."""
    by_src = {}  # lower_src -> {"source": ..., "target": ..., "kind": ...}
    gl_ctx = _glossary_name_context(gl)

    # 1. Terms (explicit source -> target where source != target, with full safety checks)
    for t in (gl or {}).get("terms", []) or []:
        if not isinstance(t, dict):
            continue
        src = str(t.get("source") or "").strip()
        tgt = str(t.get("target") or "").strip()
        if not src or not tgt or _key(src) == _key(tgt):
            continue
        if _unsafe_replace_reason(src, tgt, gl_ctx=gl_ctx, stats=stats, is_term=True):
            continue
        by_src.setdefault(_key(src), {"source": src, "target": tgt, "kind": "term"})

    # 2. Characters (target override + safe aliases -> canonical name/target)
    for c in (gl or {}).get("characters", []) or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        canon = str(c.get("target") or "").strip() or name
        if _key(name) != _key(canon) and _is_safe_replace_alias(name, stats, target=canon, gl_ctx=gl_ctx):
            by_src.setdefault(_key(name), {"source": name, "target": canon, "kind": "character"})
        for a in alias_list(c.get("aliases") or [], name):
            if _key(a) == _key(canon):
                continue
            if not _is_safe_replace_alias(a, stats, target=canon, gl_ctx=gl_ctx):
                continue
            by_src.setdefault(_key(a), {"source": a, "target": canon, "kind": "alias"})

    rules = list(by_src.values())
    rules.sort(key=lambda r: (-len(r["source"]), r["source"].lower()))
    for idx, r in enumerate(rules):
        r["id"] = "r%d" % idx
    return rules


def _compile_replace_engine(rules, protect=None):
    """1.5.6: Compile a strictly idempotent, single-pass longest-first whole-word regex + lookup map.
    Includes every rule's target and every protected canonical name/term containing any rule source as a
    longest-first no-op match so replacements never nest inside themselves or inflate Quality Check hits."""
    ordered = sorted(rules, key=lambda r: (-len(r["source"]), r["source"].lower()))
    if not ordered:
        return None, {}
    lut = {}
    all_tokens = []
    seen = set()
    sources = [r["source"] for r in ordered]
    for r in ordered:
        s = r["source"]
        if s not in seen:
            seen.add(s)
            lut[s] = r
            all_tokens.append(s)
    # Add every rule target and any protected canonical name/term that contains any rule source as a no-op
    candidates = [r["target"] for r in ordered if r.get("target")]
    if protect:
        candidates.extend(protect)
    for p in candidates:
        p = str(p or "").strip()
        if not p or p in seen:
            continue
        if any(s in p for s in sources):
            seen.add(p)
            lut[p] = {"source": p, "target": p, "noop": True}
            all_tokens.append(p)
    all_tokens.sort(key=lambda s: (-len(s), s.lower()))
    pat = r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(s) for s in all_tokens) + r")(?![A-Za-z0-9_])"
    rx = re.compile(pat)
    return rx, lut


def preview_glossary_apply(slug):
    """1.5.6: Dry-run scan of all polished chapters, polished titles, and polished synopsis (never touches raw sources)."""
    proj = load_project(slug)
    gl = load_glossary(slug)
    rules = build_glossary_replace_rules(gl, stats=book_word_stats(slug, gl))
    if not rules:
        return {"rules": [], "total_hits": 0, "total_chapters": 0, "can_undo": can_undo_glossary_apply(slug)}

    rx, lut = _compile_replace_engine(rules, protect=_glossary_name_context(gl)["protect_names"])
    hits_by_src = {r["source"]: 0 for r in rules}
    chs_by_src = {r["source"]: set() for r in rules}
    all_chs = set()

    for ch in proj.get("chapters", []) or []:
        num = int(ch.get("num") or 0)
        p = pol_path(slug, num)
        txt = read_text(p) if p.is_file() else ""
        pt = str(ch.get("polished_title") or "")
        if not txt and not pt:
            continue
        for blob in (txt, pt):
            if not blob:
                continue
            for m in rx.finditer(blob):
                s = m.group(0)
                if s in hits_by_src:
                    hits_by_src[s] += 1
                    chs_by_src[s].add(num)
                    all_chs.add(num)

    syn = str(proj.get("synopsis_polished") or "")
    if syn:
        for m in rx.finditer(syn):
            s = m.group(0)
            if s in hits_by_src:
                hits_by_src[s] += 1

    active = []
    total_hits = 0
    for r in rules:
        h = hits_by_src[r["source"]]
        if h > 0:
            total_hits += h
            active.append({
                "id": r["id"],
                "source": r["source"],
                "target": r["target"],
                "kind": r["kind"],
                "hits": h,
                "chapters": len(chs_by_src[r["source"]]),
            })
    return {
        "rules": active,
        "total_hits": total_hits,
        "total_chapters": len(all_chs),
        "can_undo": can_undo_glossary_apply(slug),
    }


def _text_hash(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


def apply_glossary_to_chapters(slug, selected_rules):
    """1.5.6: Apply selected whole-word replacement rules to polished chapters, polished titles, and polished synopsis.
    Saves a lightweight Undo backup (glossary_apply_undo.json) with post-apply hashes before writing, refreshes
    chapter word counts, and clears Listen caches. Never modifies raw source chapters."""
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before applying glossary replacements")
        if SCAN_JOB.get("running"):
            raise RuntimeError("a novel scan is running; wait for it to finish first")
        clean_rules = []
        seen_src = set()
        for r in (selected_rules or []):
            if not isinstance(r, dict):
                continue
            s = str(r.get("source") or "").strip()
            t = str(r.get("target") or "").strip()
            if not s or not t or _key(s) == _key(t) or s in seen_src:
                continue
            seen_src.add(s)
            clean_rules.append({"source": s, "target": t})
        if not clean_rules:
            return {"replaced": 0, "chapters_updated": 0, "titles_updated": 0, "synopsis_updated": False,
                    "can_undo": can_undo_glossary_apply(slug)}

        gl = load_glossary(slug)
        rx, lut = _compile_replace_engine(clean_rules, protect=_glossary_name_context(gl)["protect_names"])
        proj = load_project(slug)
        undo_chapters = {}
        replaced = 0
        chapters_updated = 0
        titles_updated = 0
        synopsis_updated = False
        proj_changed = False

        def _sub(text):
            cnt = [0]
            def _rep(m):
                entry = lut.get(m.group(0))
                if not entry or entry.get("noop"):
                    return m.group(0)
                cnt[0] += 1
                return entry["target"]
            out = rx.sub(_rep, text)
            return out, cnt[0]

        for ch in proj.get("chapters", []) or []:
            num = int(ch.get("num") or 0)
            p = pol_path(slug, num)
            old_txt = read_text(p) if p.is_file() else ""
            old_pt = str(ch.get("polished_title") or "")
            if not old_txt and not old_pt:
                continue
            new_txt, c_txt = _sub(old_txt) if old_txt else (old_txt, 0)
            new_pt, c_pt = _sub(old_pt) if old_pt else (old_pt, 0)
            if c_txt > 0 or c_pt > 0:
                undo_chapters[str(num)] = {
                    "text": old_txt if c_txt > 0 else None,
                    "title": old_pt if c_pt > 0 else None,
                    "applied_hash": _text_hash(new_txt) if c_txt > 0 else None,
                    "applied_title": new_pt if c_pt > 0 else None,
                }
                if c_txt > 0:
                    write_text(p, new_txt)
                    ch["polished_words"] = words(new_txt)
                    chapters_updated += 1
                    replaced += c_txt
                    proj_changed = True
                if c_pt > 0:
                    ch["polished_title"] = new_pt
                    titles_updated += 1
                    replaced += c_pt
                    proj_changed = True

        old_syn = str(proj.get("synopsis_polished") or "")
        undo_syn = None
        if old_syn:
            new_syn, c_syn = _sub(old_syn)
            if c_syn > 0:
                undo_syn = old_syn
                proj["synopsis_polished"] = new_syn
                synopsis_updated = True
                replaced += c_syn
                proj_changed = True

        if replaced > 0:
            undo_payload = {
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "created_ts": time.time(),
                "rules": clean_rules,
                "chapters": undo_chapters,
                "synopsis_polished": undo_syn,
            }
            write_json(_undo_apply_path(slug), undo_payload)
            if proj_changed:
                save_project(slug, proj)
            _notify_listen_cache_clear(slug)
            log_event("apply_glossary (%s): %d replacements across %d chapters, %d titles, synopsis=%s"
                      % (slug, replaced, chapters_updated, titles_updated, synopsis_updated))

        return {
            "replaced": replaced,
            "chapters_updated": chapters_updated,
            "titles_updated": titles_updated,
            "synopsis_updated": synopsis_updated,
            "can_undo": can_undo_glossary_apply(slug),
        }


def undo_glossary_apply(slug, force_all=False):
    """1.5.6: Restore pre-apply polished chapters, titles, and synopsis from glossary_apply_undo.json.
    By default (force_all=False), preserves chapters that were edited or re-polished AFTER the Apply run and
    reports them in skipped_modified. Always refreshes chapter word counts and clears Listen caches."""
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before undoing")
        up = _undo_apply_path(slug)
        if not up.is_file():
            raise FileNotFoundError("no glossary apply backup to undo")
        data = read_json(up, {}) or {}
        proj = load_project(slug)
        by_num = {str(int(c.get("num") or 0)): c for c in (proj.get("chapters") or [])}
        created_ts = float(data.get("created_ts") or 0.0)
        if not created_ts and data.get("created_at"):
            try:
                created_ts = time.mktime(time.strptime(str(data["created_at"]), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                created_ts = 0.0

        restored_chapters = 0
        skipped_modified = []
        remaining_chapters = {}
        proj_changed = False
        for k, snap in (data.get("chapters") or {}).items():
            if not isinstance(snap, dict):
                continue
            num = int(k)
            p = pol_path(slug, num)
            ch_rec = by_num.get(k)
            post_modified = False
            if not force_all:
                if snap.get("text") is not None and p.is_file():
                    if snap.get("applied_hash"):
                        if _text_hash(read_text(p)) != snap["applied_hash"]:
                            post_modified = True
                    elif created_ts > 0:
                        try:
                            if p.stat().st_mtime > created_ts + 2.0:
                                post_modified = True
                        except OSError:
                            pass
                if not post_modified and snap.get("title") is not None and ch_rec is not None:
                    if snap.get("applied_title") is not None and str(ch_rec.get("polished_title") or "") != str(snap["applied_title"]):
                        post_modified = True
            if post_modified:
                skipped_modified.append(num)
                remaining_chapters[k] = snap
                continue
            if snap.get("text") is not None:
                write_text(p, snap["text"])
                restored_chapters += 1
                if ch_rec is not None:
                    ch_rec["polished_words"] = words(snap["text"])
                    proj_changed = True
            if snap.get("title") is not None and ch_rec is not None:
                ch_rec["polished_title"] = snap["title"]
                proj_changed = True
        restored_synopsis = False
        if data.get("synopsis_polished") is not None:
            proj["synopsis_polished"] = data["synopsis_polished"]
            restored_synopsis = True
            proj_changed = True
        if proj_changed:
            save_project(slug, proj)
        if remaining_chapters and not force_all:
            data["chapters"] = remaining_chapters
            data["synopsis_polished"] = None
            write_json(up, data)
            still_can_undo = True
        else:
            try:
                up.unlink()
            except OSError:
                pass
            still_can_undo = False
        _notify_listen_cache_clear(slug)
        skipped_modified.sort()
        log_event("undo_glossary_apply (%s): restored %d chapters, skipped_modified=%d, synopsis=%s, force_all=%s"
                  % (slug, restored_chapters, len(skipped_modified), restored_synopsis, force_all))
        return {
            "restored_chapters": restored_chapters,
            "skipped_modified": skipped_modified,
            "restored_synopsis": restored_synopsis,
            "can_undo": still_can_undo,
        }


# ---------------------------------------------------------------- 1.5.3: Post-Polish Quality Check + Pass 2
QC_JOB = {"running": False, "slug": None, "stage": "idle", "stage_label": "", "progress": "", "error": ""}
_QC_STOP = threading.Event()
_QC_THREAD = None

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PREAMBLE_RE = re.compile(
    r"^\s*(?:here\s+is\s+the\s+(?:polished|rewritten|revised|edited)|sure[,!]\s+here(?:'s|\s+is)|"
    r"i\s+have\s+(?:polished|rewritten|revised|edited)|certainly[,!]\s+here|"
    r"note\s*:|translator(?:'s)?\s+note\s*:|tl\s*note\s*:)",
    re.I | re.M,
)
_CLUTTER_RE = re.compile(
    r"(?:read\s+latest\s+chapters?\s+at|novelfull|boxnovel|lightnovelpub|webnovel\.com|freewebnovel|"
    r"if\s+you\s+find\s+any\s+errors\s*\(\s*broken\s+links)",
    re.I,
)


def _qc_busy():
    with _LOCK:
        return "a quality check is running" if QC_JOB.get("running") else ""


BUSY_CHECKS.append(_qc_busy)


def _qc_path(slug):
    return pdir(slug) / "quality_check.json"


def quality_check_result(slug):
    d = read_json(_qc_path(slug), None)
    return d if isinstance(d, dict) else None


def quality_check_status(slug=None):
    with _LOCK:
        j = dict(QC_JOB)
    if slug and j.get("running") and j.get("slug") != slug:
        j["other_running"] = True
        j["other_slug"] = j.get("slug")
        j["running"] = False
    if slug:
        j["result"] = quality_check_result(slug)
    return j


def _qc_set(**kw):
    with _LOCK:
        QC_JOB.update(kw)


def audit_polished_novel(slug):
    """Step A (deterministic whole-book code audit): inspect every chapter for completion, condensed/ratio outliers,
    leftover CJK, LLM preambles, site clutter, duplicate adjacent paragraphs, duplicate titles, and glossary hits."""
    proj = load_project(slug)
    chs = proj.get("chapters", []) or []
    total = len(chs)
    done_chs = []
    pending_cnt = 0
    error_chs = []
    condensed_chs = []
    low_ratio_chs = []
    high_ratio_chs = []
    cjk_chs = []
    preamble_chs = []
    clutter_chs = []
    dup_para_chs = []
    title_counts = {}
    worst_ratio = None  # (ratio, num)

    for ch in chs:
        num = int(ch.get("num") or 0)
        st = ch.get("status") or "pending"
        if st == "error":
            error_chs.append(num)
            continue
        if st != "done":
            pending_cnt += 1
            continue
        done_chs.append(num)
        if ch.get("condensed"):
            condensed_chs.append(num)
        p = pol_path(slug, num)
        pol = read_text(p) if p.is_file() else ""
        src = read_text(src_path(slug, num)) if src_path(slug, num).is_file() else ""
        sw = max(1, words(src))
        pw = words(pol)
        if sw >= 40:
            ratio = pw / float(sw)
            if ratio < 0.60:
                low_ratio_chs.append({"num": num, "ratio": round(ratio, 2)})
            elif ratio > 1.45:
                high_ratio_chs.append({"num": num, "ratio": round(ratio, 2)})
            if worst_ratio is None or ratio < worst_ratio[0]:
                worst_ratio = (ratio, num)
        if _CJK_RE.search(pol):
            cjk_chs.append(num)
        if _PREAMBLE_RE.search(pol[:600]):
            preamble_chs.append(num)
        if _CLUTTER_RE.search(pol):
            clutter_chs.append(num)
        paras = [x.strip() for x in split_paragraphs(pol) if len(x.strip()) >= 40 and x.strip() != epub_io.SCENE_BREAK]
        for a, b in zip(paras, paras[1:]):
            if a == b:
                dup_para_chs.append(num)
                break
        pt = epub_io.bare_title(ch.get("polished_title") or "")
        if pt:
            k = _key(pt)
            rec = title_counts.setdefault(k, {"title": pt, "chapters": []})
            rec["chapters"].append(num)

    dup_titles = sorted(
        [{"title": v["title"], "count": len(v["chapters"]), "chapters": v["chapters"][:10]}
         for v in title_counts.values() if len(v["chapters"]) >= 2],
        key=lambda x: (-x["count"], x["title"]),
    )
    dup_title_chapters = sum(x["count"] for x in dup_titles)

    # Reuse preview_glossary_apply to count ununified glossary twins/terms in polished text
    gl_prev = preview_glossary_apply(slug) if done_chs else {"total_hits": 0, "total_chapters": 0, "rules": []}

    flagged = set(error_chs) | set(condensed_chs) | set(cjk_chs) | set(preamble_chs) | set(clutter_chs)
    flagged |= {x["num"] for x in low_ratio_chs} | {x["num"] for x in high_ratio_chs}
    flagged_list = sorted(flagged)

    return {
        "total_chapters": total,
        "done_chapters": len(done_chs),
        "pending_chapters": pending_cnt,
        "error_chapters": error_chs,
        "condensed_chapters": condensed_chs,
        "low_ratio_chapters": low_ratio_chs,
        "high_ratio_chapters": high_ratio_chs,
        "cjk_chapters": cjk_chs,
        "preamble_chapters": preamble_chs,
        "clutter_chapters": clutter_chs,
        "duplicate_para_chapters": dup_para_chs,
        "duplicate_titles": dup_titles[:15],
        "duplicate_title_chapters": dup_title_chapters,
        "glossary_hits": int(gl_prev.get("total_hits") or 0),
        "glossary_hit_chapters": int(gl_prev.get("total_chapters") or 0),
        "flagged_chapters": flagged_list,
        "done_nums": done_chs,
        "worst_ratio_chapter": worst_ratio[1] if worst_ratio else None,
    }


def start_quality_check(slug):
    global _QC_THREAD
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before running Quality Check")
        for chk in BUSY_CHECKS:
            try:
                why = chk()
            except Exception:
                why = ""
            if why:
                raise RuntimeError(why)
        proj = load_project(slug)
        if not any(c.get("status") == "done" for c in (proj.get("chapters") or [])):
            raise RuntimeError("no polished chapters yet; polish at least one chapter first")
        _QC_STOP.clear()
        QC_JOB.update({
            "running": True,
            "slug": slug,
            "stage": "code_audit",
            "stage_label": "Auditing polished chapters, ratios, titles, and glossary consistency...",
            "progress": "Step 1/2: code audit",
            "error": "",
        })
        _QC_THREAD = threading.Thread(target=_quality_check_worker, args=(slug,), daemon=True)
        _QC_THREAD.start()
    return quality_check_status(slug)


def stop_quality_check():
    with _LOCK:
        if QC_JOB.get("running"):
            _QC_STOP.set()
            QC_JOB["stage_label"] = "Stopping quality check..."
    return quality_check_status()


def _quality_check_worker(slug):
    prompts = load_prompts()
    try:
        proj = load_project(slug)
        settings = dict(default_settings())
        settings.update(proj.get("settings") or {})
        book_title = proj.get("title", "")

        _qc_set(stage="code_audit", stage_label="Auditing polished chapters, ratios, titles, and glossary...", progress="Step 1/2: code audit")
        audit = audit_polished_novel(slug)
        if _QC_STOP.is_set():
            _qc_set(running=False, stage="stopped", stage_label="Quality check stopped", progress="")
            return

        # Step B: Bounded 1-call model prose check on 3-4 polished excerpts
        _qc_set(stage="prose_check", stage_label="Reviewing polished prose quality with model...", progress="Step 2/2: prose review")
        done_nums = audit.get("done_nums") or []
        sample_nums = []
        if done_nums:
            n = len(done_nums)
            for frac in (0.10, 0.50, 0.85):
                idx = max(0, min(n - 1, int(round((n - 1) * frac))))
                cn = done_nums[idx]
                if cn not in sample_nums:
                    sample_nums.append(cn)
            worst = audit.get("worst_ratio_chapter")
            if worst and worst not in sample_nums and (worst in audit.get("condensed_chapters", []) or any(x["num"] == worst for x in audit.get("low_ratio_chapters", []))):
                sample_nums.append(worst)

        excerpt_blocks = []
        for cn in sample_nums[:4]:
            txt = read_text(pol_path(slug, cn))
            excerpt_blocks.append("--- Chapter %d ---\n%s" % (cn, _excerpt_words(txt, 620)))

        audit_summary = (
            "done=%d/%d, errors=%d, condensed=%d, low_ratio=%d, high_ratio=%d, cjk=%d, preambles=%d, "
            "dup_titles=%d chapters, ununified_glossary_hits=%d across %d chapters"
            % (audit["done_chapters"], audit["total_chapters"], len(audit["error_chapters"]),
               len(audit["condensed_chapters"]), len(audit["low_ratio_chapters"]), len(audit["high_ratio_chapters"]),
               len(audit["cjk_chapters"]), len(audit["preamble_chapters"]), audit["duplicate_title_chapters"],
               audit["glossary_hits"], audit["glossary_hit_chapters"])
        )

        verdict = "ready"
        score = 8
        summary = "Polished prose looks clean and readable."
        issues = []
        rec_action = "none"
        rec_mode = ""
        rec_reason = ""

        qsec = prompts.get("polish_quality_check", {})
        if qsec and excerpt_blocks:
            try:
                raw_q, _r = ollama_chat(
                    settings,
                    qsec.get("system", ""),
                    fill(qsec.get("user", ""), {
                        "book_title": book_title,
                        "audit_summary": audit_summary,
                        "excerpts": "\n\n".join(excerpt_blocks),
                    }),
                    fmt="json",
                    temperature=0.1,
                )
                pq = _parse_json_obj(raw_q) or {}
                v = str(pq.get("verdict") or "").strip().lower()
                if v in ("ready", "targeted_fix", "second_pass"):
                    verdict = v
                try:
                    sc = int(pq.get("score"))
                    if 1 <= sc <= 10:
                        score = sc
                except (TypeError, ValueError):
                    pass
                if str(pq.get("summary") or "").strip():
                    summary = str(pq.get("summary")).strip()[:360]
                issues = [str(x).strip()[:80] for x in (pq.get("issues") or []) if str(x).strip()][:6]
                ra = str(pq.get("recommended_action") or "").strip().lower()
                if ra in ("none", "apply_glossary", "repolish_flagged", "second_pass_from_source", "second_pass_over_polished"):
                    rec_action = ra
                rm = str(pq.get("recommended_mode") or "").strip().lower()
                if rm in ("full_mtl", "light_polish", "tts_clean"):
                    rec_mode = rm
                rec_reason = str(pq.get("recommended_reason") or "").strip()[:260]
            except Exception as e:
                log_event("quality_check prose review (%s) warning: %s" % (slug, e))
                summary = "Code audit completed (model prose review skipped: %s)." % str(e)[:120]

        # Combine code audit with model verdict so flagged chapters / glossary hits are never hidden
        flagged_n = len(audit["flagged_chapters"])
        gl_hits = audit["glossary_hits"]
        if verdict == "ready" and (flagged_n > 0 or gl_hits > 0):
            verdict = "targeted_fix"
            if flagged_n > 0 and rec_action == "none":
                rec_action = "repolish_flagged"
                rec_reason = rec_reason or ("Re-polish the %d flagged chapter(s) to fix errors, condensed passages, or artifacts." % flagged_n)
            elif gl_hits > 0 and rec_action == "none":
                rec_action = "apply_glossary"
                rec_reason = rec_reason or ("Run Apply to Chapters in Glossary to fix %d name/term inconsistencies instantly." % gl_hits)

        audit_out = {k: v for k, v in audit.items() if k != "done_nums"}
        res = {
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "verdict": verdict,
            "score": score,
            "summary": summary,
            "issues": issues,
            "recommended_action": rec_action,
            "recommended_mode": rec_mode,
            "recommended_mode_label": _scan_mode_label(prompts, rec_mode) if rec_mode else "",
            "recommended_reason": rec_reason,
            "sampled_chapters": sample_nums[:4],
            "audit": audit_out,
        }
        write_json(_qc_path(slug), res)
        log_event("quality_check finished (%s): verdict=%s, score=%s, flagged=%d, glossary_hits=%d"
                  % (slug, verdict, score, flagged_n, gl_hits))
        _qc_set(running=False, stage="done", stage_label="Quality check complete", progress="", error="")
    except Exception as e:
        log_event("quality_check failed (%s): %s" % (slug, str(e)[:300]))
        _qc_set(running=False, stage="error", stage_label="Quality check failed", progress="", error=str(e)[:300])


def requeue_flagged_chapters(slug):
    """1.5.3: Reset ONLY flagged chapters (errors, condensed, ratio outliers, CJK, preambles, clutter) back to pending."""
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it first")
        qc = quality_check_result(slug)
        flagged = list((qc or {}).get("audit", {}).get("flagged_chapters") or [])
        if not flagged:
            flagged = audit_polished_novel(slug).get("flagged_chapters") or []
        flagged_set = {int(n) for n in flagged}
        if not flagged_set:
            return {"requeued": 0, "chapters": []}
        proj = load_project(slug)
        requeued = []
        for c in proj.get("chapters", []) or []:
            num = int(c.get("num") or 0)
            if num in flagged_set:
                c["status"] = "pending"
                c.pop("error", None)
                c.pop("condensed", None)
                requeued.append(num)
        save_project(slug, proj)
        log_event("requeue_flagged (%s): reset %d chapter(s) to pending" % (slug, len(requeued)))
        return {"requeued": len(requeued), "chapters": requeued}


def prepare_pass2(slug, mode=None, input_source="polished"):
    """1.5.3: Prepare a second polishing pass over already-polished text (or from source):
    updates mode and polish_input, resets done/error chapters to pending WITHOUT deleting existing polished text."""
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it first")
        if input_source not in ("polished", "source"):
            input_source = "polished"
        upd = {"polish_input": input_source}
        if mode:
            upd["mode"] = mode
        settings = update_settings(slug, upd)
        proj = load_project(slug)
        reset_cnt = 0
        for c in proj.get("chapters", []) or []:
            if c.get("status") in ("done", "error"):
                c["status"] = "pending"
                c.pop("error", None)
                c.pop("condensed", None)
                reset_cnt += 1
        save_project(slug, proj)
        log_event("prepare_pass2 (%s): mode=%s, input=%s, reset=%d chapters"
                  % (slug, settings.get("mode"), input_source, reset_cnt))
        return {"reset_chapters": reset_cnt, "mode": settings.get("mode"), "polish_input": input_source, "settings": settings}


# ---------------------------------------------------------------- 1.5.4: Pre-norm cache, continuity tail, dialogue split & Regenerate Titles
_PRENORM_CACHE = {}  # slug -> (mtime, rx, lut)


def _get_prenorm_engine(slug, gl):
    """1.5.4: Cached safe longest-first whole-word replacement engine for pre-normalizing chunks in memory
    before Ollama sees them (never touches raw source files on disk)."""
    gp = pdir(slug) / "glossary.json"
    try:
        mt = gp.stat().st_mtime if gp.is_file() else 0.0
    except OSError:
        mt = 0.0
    cached = _PRENORM_CACHE.get(slug)
    if cached and cached[0] == mt:
        return cached[1], cached[2]
    rules = build_glossary_replace_rules(gl, stats=book_word_stats(slug, gl))
    rx, lut = _compile_replace_engine(rules, protect=_glossary_name_context(gl)["protect_names"])
    _PRENORM_CACHE[slug] = (mt, rx, lut)
    return rx, lut


def _prev_chapter_tail(slug, proj, num, max_chars=420):
    """1.5.4: Extract the last 2-3 sentences from Chapter num-1's polished text for cross-chapter continuity."""
    if int(num) <= 1:
        return ""
    prev_num = int(num) - 1
    prev_ch = next((c for c in (proj.get("chapters") or []) if int(c.get("num") or 0) == prev_num), None)
    if not prev_ch or prev_ch.get("status") != "done":
        return ""
    p = pol_path(slug, prev_num)
    if not p.is_file():
        return ""
    txt = read_text(p).strip()
    if not txt:
        return ""
    paras = [x.strip() for x in split_paragraphs(txt) if x.strip() and x.strip() != epub_io.SCENE_BREAK]
    if not paras:
        return ""
    tail = "\n\n".join(paras[-2:])
    if len(tail) > max_chars:
        cut = tail[-max_chars:]
        # Trim to start of a sentence if possible
        m = re.search(r"(?:[.!?…][\"'\u201d\u2019]?)\s+", cut)
        if m and m.end() < len(cut) - 60:
            cut = cut[m.end():]
        tail = cut.strip()
    if not tail:
        return ""
    return "[End of previous chapter — continuity context only, do NOT repeat]\n" + tail


_DIALOGUE_SPLIT_RE = re.compile(r'([.!?…]["\u201d])[ \t]+(["\u201c][A-Za-z])')


def split_dialogue_speakers(text):
    """1.5.4: Conservative one-speaker-per-paragraph post-pass. Splits only clear back-to-back distinct-speaker
    quotes on the same line (e.g. '"Wait!" "No, run!"') with no dialogue tag in between, while leaving
    '"Wait," he said. "Don\'t go!"' untouched on one paragraph."""
    if not text:
        return text
    out = []
    for para in split_paragraphs(text):
        if para == epub_io.SCENE_BREAK:
            out.append(para)
            continue
        out.append(_DIALOGUE_SPLIT_RE.sub(r"\1\n\n\2", para))
    return "\n\n".join(out)


REGEN_TITLES_JOB = {"running": False, "slug": None, "done": 0, "total": 0, "updated": 0, "scope": "duplicates",
                    "state": "idle", "message": "", "error": ""}
_REGEN_STOP = threading.Event()
_REGEN_THREAD = None


def _regen_busy():
    with _LOCK:
        return "title regeneration is running" if REGEN_TITLES_JOB.get("running") else ""


BUSY_CHECKS.append(_regen_busy)


def regen_titles_status(slug=None):
    with _LOCK:
        j = dict(REGEN_TITLES_JOB)
    if slug and j.get("running") and j.get("slug") != slug:
        j["other_running"] = True
        j["other_slug"] = j.get("slug")
        j["running"] = False
    return j


def _regen_set(**kw):
    with _LOCK:
        REGEN_TITLES_JOB.update(kw)


def _target_regen_chapters(proj, scope="duplicates"):
    done_chs = [c for c in (proj.get("chapters") or []) if c.get("status") == "done"]
    if scope == "all":
        return [int(c["num"]) for c in done_chs]
    counts = {}
    for c in done_chs:
        t = epub_io.bare_title(c.get("polished_title") or "")
        if t:
            k = _key(t)
            counts[k] = counts.get(k, 0) + 1
    out = []
    for c in done_chs:
        t = epub_io.bare_title(c.get("polished_title") or "")
        if not t or counts.get(_key(t), 0) >= 2:
            out.append(int(c["num"]))
    return out


def start_regen_titles(slug, scope="duplicates"):
    global _REGEN_THREAD
    if scope not in ("duplicates", "all"):
        scope = "duplicates"
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before regenerating titles")
        for chk in BUSY_CHECKS:
            try:
                why = chk()
            except Exception:
                why = ""
            if why:
                raise RuntimeError(why)
        proj = load_project(slug)
        todo = _target_regen_chapters(proj, scope)
        if not todo:
            raise RuntimeError("no matching polished chapters need title regeneration")
        _REGEN_STOP.clear()
        REGEN_TITLES_JOB.update({
            "running": True,
            "slug": slug,
            "done": 0,
            "total": len(todo),
            "updated": 0,
            "scope": scope,
            "state": "running",
            "message": "Regenerating titles: 0 / %d" % len(todo),
            "error": "",
        })
        _REGEN_THREAD = threading.Thread(target=_regen_titles_worker, args=(slug, todo, scope), daemon=True)
        _REGEN_THREAD.start()
    return regen_titles_status(slug)


def stop_regen_titles():
    with _LOCK:
        if REGEN_TITLES_JOB.get("running"):
            _REGEN_STOP.set()
            REGEN_TITLES_JOB["message"] = "Stopping title regeneration..."
    return regen_titles_status()


def _regen_titles_worker(slug, todo, scope):
    prompts = load_prompts()
    updated = 0
    try:
        proj = load_project(slug)
        settings = dict(default_settings())
        settings.update(proj.get("settings") or {})
        book_title = proj.get("title", "")
        gl = load_glossary(slug)
        by_num = {int(c["num"]): c for c in (proj.get("chapters") or [])}
        # Track rolling last 12 generated/kept titles in chapter order
        recent = []
        for idx, num in enumerate(todo, 1):
            if _REGEN_STOP.is_set():
                break
            _regen_set(done=idx - 1, message="Regenerating titles: %d / %d (Chapter %d)" % (idx, len(todo), num))
            p = pol_path(slug, num)
            pol_text = read_text(p) if p.is_file() else ""
            if not pol_text.strip():
                continue
            raw_title = (by_num.get(num) or {}).get("title") or ""
            # Seed recent with earlier polished titles from project + newly generated ones
            proj_cur = load_project(slug)
            rec_list = _recent_polished_titles(proj_cur, num, 12)
            for rt in recent[-12:]:
                if rt not in rec_list:
                    rec_list.append(rt)
            rec_list = rec_list[-12:]
            ptitle = polish_title(
                settings, prompts, gl, raw_title, book_title, num,
                polished_text=pol_text, recent_titles=rec_list, force_from_text=True,
            )
            if ptitle:
                set_chapter(slug, num, polished_title=ptitle)
                recent.append(ptitle)
                updated += 1
            _regen_set(done=idx, updated=updated)
        st = "stopped" if _REGEN_STOP.is_set() else "done"
        _regen_set(running=False, state=st, updated=updated,
                   message=("Stopped (%d/%d titles updated)" if st == "stopped" else "Finished: %d title(s) regenerated") % ((updated, len(todo)) if st == "stopped" else (updated,)))
        log_event("regen_titles %s (%s, scope=%s): %d/%d updated" % (st, slug, scope, updated, len(todo)))
    except Exception as e:
        log_event("regen_titles failed (%s): %s" % (slug, str(e)[:300]))
        _regen_set(running=False, state="error", error=str(e)[:300], message="Title regeneration failed")


# ---------------------------------------------------------------- 1.5.5: 1-Click "Fix & Check Novel" pipeline
ONE_CLICK_FIX_JOB = {
    "running": False, "slug": None, "step": 0, "total_steps": 5,
    "stage": "idle", "message": "", "state": "idle", "error": "",
}
_OCF_STOP = threading.Event()
_OCF_THREAD = None


def _ocf_busy():
    with _LOCK:
        return "Fix & Check Novel is running" if ONE_CLICK_FIX_JOB.get("running") else ""


BUSY_CHECKS.append(_ocf_busy)


def _ocf_path(slug):
    return pdir(slug) / "one_click_fix.json"


def one_click_fix_result(slug):
    d = read_json(_ocf_path(slug), None)
    return d if isinstance(d, dict) else None


def one_click_fix_status(slug=None):
    with _LOCK:
        j = dict(ONE_CLICK_FIX_JOB)
    if slug and j.get("running") and j.get("slug") != slug:
        j["other_running"] = True
        j["other_slug"] = j.get("slug")
        j["running"] = False
    if slug:
        j["result"] = one_click_fix_result(slug)
    return j


def _ocf_set(**kw):
    with _LOCK:
        ONE_CLICK_FIX_JOB.update(kw)


def start_one_click_fix(slug):
    global _OCF_THREAD
    with _LOCK:
        if JOB.get("running"):
            raise RuntimeError("a polish job is running; stop it before running Fix & Check Novel")
        for chk in BUSY_CHECKS:
            try:
                why = chk()
            except Exception:
                why = ""
            if why:
                raise RuntimeError(why)
        proj = load_project(slug)
        if not any(c.get("status") == "done" for c in (proj.get("chapters") or [])):
            raise RuntimeError("no polished chapters yet; polish at least one chapter first")
        _OCF_STOP.clear()
        ONE_CLICK_FIX_JOB.update({
            "running": True,
            "slug": slug,
            "step": 1,
            "total_steps": 5,
            "stage": "clean_glossary",
            "message": "Step 1/5: Cleaning glossary...",
            "state": "running",
            "error": "",
        })
        _OCF_THREAD = threading.Thread(target=_one_click_fix_worker, args=(slug,), daemon=True)
        _OCF_THREAD.start()
    return one_click_fix_status(slug)


def stop_one_click_fix():
    with _LOCK:
        if ONE_CLICK_FIX_JOB.get("running"):
            _OCF_STOP.set()
            ONE_CLICK_FIX_JOB["message"] = "Stopping Fix & Check Novel..."
    return one_click_fix_status()


def _run_qc_core(slug, settings, prompts, book_title):
    """Run whole-book code audit + 1-call model prose review and save quality_check.json. Returns result dict."""
    audit = audit_polished_novel(slug)
    done_nums = audit.get("done_nums") or []
    sample_nums = []
    if done_nums:
        n = len(done_nums)
        for frac in (0.10, 0.50, 0.85):
            idx = max(0, min(n - 1, int(round((n - 1) * frac))))
            cn = done_nums[idx]
            if cn not in sample_nums:
                sample_nums.append(cn)
        worst = audit.get("worst_ratio_chapter")
        if worst and worst not in sample_nums and (
            worst in audit.get("condensed_chapters", [])
            or any(x["num"] == worst for x in audit.get("low_ratio_chapters", []))
        ):
            sample_nums.append(worst)

    excerpt_blocks = []
    for cn in sample_nums[:4]:
        txt = read_text(pol_path(slug, cn))
        excerpt_blocks.append("--- Chapter %d ---\n%s" % (cn, _excerpt_words(txt, 620)))

    audit_summary = (
        "done=%d/%d, errors=%d, condensed=%d, low_ratio=%d, high_ratio=%d, cjk=%d, preambles=%d, "
        "dup_titles=%d chapters, ununified_glossary_hits=%d across %d chapters"
        % (audit["done_chapters"], audit["total_chapters"], len(audit["error_chapters"]),
           len(audit["condensed_chapters"]), len(audit["low_ratio_chapters"]), len(audit["high_ratio_chapters"]),
           len(audit["cjk_chapters"]), len(audit["preamble_chapters"]), audit["duplicate_title_chapters"],
           audit["glossary_hits"], audit["glossary_hit_chapters"])
    )

    verdict, score, summary, issues = "ready", 8, "Polished prose looks clean and readable.", []
    rec_action, rec_mode, rec_reason = "none", "", ""
    qsec = prompts.get("polish_quality_check", {})
    if qsec and excerpt_blocks:
        try:
            raw_q, _r = ollama_chat(
                settings,
                qsec.get("system", ""),
                fill(qsec.get("user", ""), {
                    "book_title": book_title,
                    "audit_summary": audit_summary,
                    "excerpts": "\n\n".join(excerpt_blocks),
                }),
                fmt="json",
                temperature=0.1,
            )
            pq = _parse_json_obj(raw_q) or {}
            v = str(pq.get("verdict") or "").strip().lower()
            if v in ("ready", "targeted_fix", "second_pass"):
                verdict = v
            try:
                sc = int(pq.get("score"))
                if 1 <= sc <= 10:
                    score = sc
            except (TypeError, ValueError):
                pass
            if str(pq.get("summary") or "").strip():
                summary = str(pq.get("summary")).strip()[:360]
            issues = [str(x).strip()[:80] for x in (pq.get("issues") or []) if str(x).strip()][:6]
            ra = str(pq.get("recommended_action") or "").strip().lower()
            if ra in ("none", "apply_glossary", "repolish_flagged", "second_pass_from_source", "second_pass_over_polished"):
                rec_action = ra
            rm = str(pq.get("recommended_mode") or "").strip().lower()
            if rm in ("full_mtl", "light_polish", "tts_clean"):
                rec_mode = rm
            rec_reason = str(pq.get("recommended_reason") or "").strip()[:260]
        except Exception as e:
            log_event("one_click_fix quality review (%s) warning: %s" % (slug, e))
            summary = "Code audit completed (model prose review skipped: %s)." % str(e)[:120]

    flagged_n = len(audit["flagged_chapters"])
    gl_hits = audit["glossary_hits"]
    if verdict == "ready" and (flagged_n > 0 or gl_hits > 0):
        verdict = "targeted_fix"
        if flagged_n > 0 and rec_action == "none":
            rec_action = "repolish_flagged"
            rec_reason = rec_reason or ("Re-polish the %d flagged chapter(s)." % flagged_n)
        elif gl_hits > 0 and rec_action == "none":
            rec_action = "apply_glossary"
            rec_reason = rec_reason or ("Apply glossary to fix %d remaining name/term hits." % gl_hits)

    audit_out = {k: v for k, v in audit.items() if k != "done_nums"}
    res = {
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "verdict": verdict,
        "score": score,
        "summary": summary,
        "issues": issues,
        "recommended_action": rec_action,
        "recommended_mode": rec_mode,
        "recommended_mode_label": _scan_mode_label(prompts, rec_mode) if rec_mode else "",
        "recommended_reason": rec_reason,
        "sampled_chapters": sample_nums[:4],
        "audit": audit_out,
    }
    write_json(_qc_path(slug), res)
    return res


def _one_click_fix_worker(slug):
    prompts = load_prompts()
    try:
        proj = load_project(slug)
        settings = dict(default_settings())
        settings.update(proj.get("settings") or {})
        book_title = proj.get("title", "")

        # Step 1/5: Clean Glossary
        _ocf_set(step=1, stage="clean_glossary", message="Step 1/5: Cleaning glossary...")
        clean_res = clean_glossary(slug)
        if _OCF_STOP.is_set():
            _ocf_set(running=False, state="stopped", message="Stopped after Step 1/5 (Clean Glossary).")
            return

        # Step 2/5: Apply Glossary to Chapters
        _ocf_set(step=2, stage="apply_glossary", message="Step 2/5: Applying glossary fixes to polished chapters...")
        prev = preview_glossary_apply(slug)
        rules = prev.get("rules") or []
        apply_res = {"replaced": 0, "chapters_updated": 0, "titles_updated": 0, "synopsis_updated": False}
        if rules and int(prev.get("total_hits") or 0) > 0:
            apply_res = apply_glossary_to_chapters(slug, rules)
        if _OCF_STOP.is_set():
            _ocf_set(running=False, state="stopped", message="Stopped after Step 2/5 (Apply Glossary).")
            return

        # Step 3/5: Regenerate Duplicate / Bad Chapter Titles
        proj = load_project(slug)
        bad_titles = _target_regen_chapters(proj, "duplicates")
        titles_fixed = 0
        if bad_titles:
            gl = load_glossary(slug)
            by_num = {int(c["num"]): c for c in (proj.get("chapters") or [])}
            recent = []
            for idx, num in enumerate(bad_titles, 1):
                if _OCF_STOP.is_set():
                    _ocf_set(running=False, state="stopped", message="Stopped during Step 3/5 (%d titles fixed)." % titles_fixed)
                    return
                _ocf_set(step=3, stage="regen_titles",
                         message="Step 3/5: Fixing duplicate/missing titles (%d / %d)..." % (idx, len(bad_titles)))
                p = pol_path(slug, num)
                pol_text = read_text(p) if p.is_file() else ""
                if not pol_text.strip():
                    continue
                raw_title = (by_num.get(num) or {}).get("title") or ""
                proj_cur = load_project(slug)
                rec_list = _recent_polished_titles(proj_cur, num, 12)
                for rt in recent[-12:]:
                    if rt not in rec_list:
                        rec_list.append(rt)
                rec_list = rec_list[-12:]
                ptitle = polish_title(
                    settings, prompts, gl, raw_title, book_title, num,
                    polished_text=pol_text, recent_titles=rec_list, force_from_text=True,
                )
                if ptitle:
                    set_chapter(slug, num, polished_title=ptitle)
                    recent.append(ptitle)
                    titles_fixed += 1
        else:
            _ocf_set(step=3, stage="regen_titles", message="Step 3/5: Chapter titles look good (0 duplicates).")

        if _OCF_STOP.is_set():
            _ocf_set(running=False, state="stopped", message="Stopped after Step 3/5 (Titles).")
            return

        # Step 4/5: Quality Check
        _ocf_set(step=4, stage="quality_check", message="Step 4/5: Running Quality Check on polished chapters...")
        qc_res = _run_qc_core(slug, settings, prompts, book_title)
        if _OCF_STOP.is_set():
            _ocf_set(running=False, state="stopped", message="Stopped after Step 4/5 (Quality Check).")
            return

        # Step 5/5: Improve Weak / Flagged Chapters
        flagged = list((qc_res.get("audit") or {}).get("flagged_chapters") or [])
        improved = 0
        improve_errors = 0
        if flagged:
            requeue_flagged_chapters(slug)
            for idx, num in enumerate(flagged, 1):
                if _OCF_STOP.is_set():
                    _ocf_set(running=False, state="stopped",
                             message="Stopped during Step 5/5 (%d / %d weak chapters improved)." % (improved, len(flagged)))
                    return
                _ocf_set(step=5, stage="improve_flagged",
                         message="Step 5/5: Improving weak chapter %d (%d / %d)..." % (num, idx, len(flagged)))
                set_chapter(slug, num, status="working", error="")
                try:
                    t0 = time.time()
                    pol_text, ptitle, condensed = _polish_chapter(slug, num, settings, prompts, book_title)
                    dt = round(time.time() - t0, 1)
                    fields = {"status": "done", "error": "", "words_polished": words(pol_text),
                              "time_sec": dt, "edited": False, "condensed": condensed or None}
                    if ptitle:
                        fields["polished_title"] = ptitle
                    set_chapter(slug, num, **fields)
                    improved += 1
                except Exception as e:
                    set_chapter(slug, num, status="error", error=str(e)[:300])
                    log_event("one_click_fix chapter %d (%s) failed: %s" % (num, slug, str(e)[:300]))
                    improve_errors += 1

            # Refresh audit in quality_check.json to reflect improved chapters
            final_audit = audit_polished_novel(slug)
            qc_res["audit"] = {k: v for k, v in final_audit.items() if k != "done_nums"}
            if qc_res.get("verdict") == "targeted_fix" and not final_audit["flagged_chapters"] and not final_audit["glossary_hits"]:
                qc_res["verdict"] = "ready"
                qc_res["recommended_action"] = "none"
                qc_res["recommended_reason"] = ""
            write_json(_qc_path(slug), qc_res)

        # Build warm plain-English completion summary
        cleaned_total = (int(clean_res.get("removed_characters") or 0) + int(clean_res.get("removed_aliases") or 0)
                         + int(clean_res.get("merged_twins") or 0) + int(clean_res.get("removed_terms") or 0))
        parts = []
        if cleaned_total:
            parts.append("cleaned %d glossary item%s" % (cleaned_total, "" if cleaned_total == 1 else "s"))
        if apply_res.get("replaced"):
            parts.append("applied %d name/term fix%s across %d chapter%s" % (
                apply_res["replaced"], "" if apply_res["replaced"] == 1 else "es",
                apply_res.get("chapters_updated") or 0, "" if (apply_res.get("chapters_updated") or 0) == 1 else "s"))
        if titles_fixed:
            parts.append("fixed %d duplicate/missing title%s" % (titles_fixed, "" if titles_fixed == 1 else "s"))
        if improved:
            parts.append("improved %d weak chapter%s" % (improved, "" if improved == 1 else "s"))
        v = qc_res.get("verdict") or "ready"
        v_label = "Ready to Read" if v == "ready" else ("Second Pass Recommended" if v == "second_pass" else "Targeted Fixes Suggested")
        score_txt = (" (%s/10)" % qc_res["score"]) if qc_res.get("score") else ""
        action_txt = (", ".join(parts) + ". ") if parts else "everything was already clean! "
        summary_text = "All done! " + action_txt[0].upper() + action_txt[1:] + ("Quality Check: %s%s." % (v_label, score_txt))
        if improve_errors:
            summary_text += " (%d chapter(s) still failed and can be retried.)" % improve_errors

        res = {
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "clean": {
                "removed_characters": int(clean_res.get("removed_characters") or 0),
                "removed_aliases": int(clean_res.get("removed_aliases") or 0),
                "merged_twins": int(clean_res.get("merged_twins") or 0),
                "removed_terms": int(clean_res.get("removed_terms") or 0),
                "total": cleaned_total,
            },
            "apply": {
                "replaced": int(apply_res.get("replaced") or 0),
                "chapters_updated": int(apply_res.get("chapters_updated") or 0),
            },
            "titles": {"checked": len(bad_titles), "fixed": titles_fixed},
            "improved": {"flagged": len(flagged), "improved": improved, "errors": improve_errors},
            "quality_check": {
                "verdict": v,
                "verdict_label": v_label,
                "score": qc_res.get("score"),
                "summary": qc_res.get("summary") or "",
                "recommended_action": qc_res.get("recommended_action") or "none",
                "recommended_mode": qc_res.get("recommended_mode") or "",
            },
            "summary_text": summary_text,
        }
        write_json(_ocf_path(slug), res)
        log_event("one_click_fix finished (%s): %s" % (slug, summary_text))
        _ocf_set(running=False, step=5, stage="done", state="done", message=summary_text, error="")
    except Exception as e:
        log_event("one_click_fix failed (%s): %s" % (slug, str(e)[:300]))
        _ocf_set(running=False, stage="error", state="error", error=str(e)[:300], message="Fix & Check Novel failed")
    finally:
        # Reset any chapter left working if interrupted
        try:
            with _LOCK:
                p = load_project(slug)
                changed = False
                for c in (p or {}).get("chapters", []) or []:
                    if c.get("status") == "working":
                        c["status"] = "pending"
                        changed = True
                if changed:
                    save_project(slug, p)
        except Exception:
            pass
