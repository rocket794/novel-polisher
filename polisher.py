"""polisher.py - Ollama client, per-book resumable project store, background polish worker and glossary (stdlib only)."""
import json
import math
import os
import re
import shutil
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


def glossary_summary(gl, settings, chapter=None, prompts=None, rule=True):
    """Glossary lines for a prompt. chapter = the chapter being polished: characters whose gender changes get the
    pronouns valid for THAT chapter (an early chapter keeps the old gender). chapter=None gives the latest state."""
    maxc = int(settings.get("glossary_inject_max_characters", 60))
    maxt = int(settings.get("glossary_inject_max_terms", 60))
    order = lambda c: (0 if not c.get("auto") else 1, -int(c.get("seen", 1) or 1))
    corder = lambda c: (0 if c.get("gender_changes") else 1,) + order(c)
    chars = sorted(gl.get("characters", []), key=corder)[:maxc]
    names = character_names(gl)       # 1.4.1: automatic terms that rename a character are left out of the prompt
    terms = sorted([t for t in gl.get("terms", []) if not term_renames_character(t, names)], key=order)[:maxt]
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
    words_ = [t for t in toks if not t.isdigit()]
    if words_ and all(t.lower() in wordcheck.TITLE_WORDS or wordcheck.is_ordinary_word(t, stats) for t in words_):
        return "only titles / ordinary words"
    return ""


def merge_glossary(gl, found, chapter_num, text=None):
    """Merge auto-extracted entries without overwriting user-edited ones. Returns the number of new entries
    plus the number of gender changes / suggestions stored (so a caller saves when it is above 0).
    text = the chapter text: new automatic character names are checked against it by auto_name_problem (1.3.6);
    rejected names are not added (entries already in the glossary, and the user's own entries, are never touched)."""
    added = 0
    stats = None
    if text:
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
        """1.4.3: add a as an alias of e when no entry has that name or alias yet. True when added."""
        a = re.sub(r"\s+", " ", str(a or "")).strip()
        if not a or len(a) > 60 or _key(a) in by_name or title_conflict(a, e):
            return False
        why_a = auto_name_problem(a)
        if why_a and not why_a.startswith("only titles"):
            return False          # a label or "The ..." description is not another name (a title form is fine)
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
                    v = str(c.get(f) or "").strip()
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
             "notes": str(c.get("notes") or "").strip()[:200], "auto": True, "first_ch": chapter_num, "seen": 1}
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
        e = {"source": src, "target": str(t.get("target") or "").strip()[:120], "notes": str(t.get("notes") or "").strip()[:200],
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
    gl.setdefault("terms", [])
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
            e = {k: c.get(k) for k in ("name", "gender", "pronouns", "target", "notes", "auto", "first_ch", "seen") if c.get(k) not in (None, "")}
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
               "timeout_sec": int, "ollama_url": str, "listen_original": bool}   # 1.4.0: Listen/audiobook read the original text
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

def _ctx(settings, gl, prompts, chapter=None, rule=True):
    modes, names = prompts.get("modes", {}), prompts.get("name_styles", {})
    mode = modes.get(settings.get("mode")) or next(iter(modes.values()), {"instructions": ""})
    ns = names.get(settings.get("name_style")) or next(iter(names.values()), {"instructions": ""})
    gsum = glossary_summary(gl, settings, chapter, prompts, rule)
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
    c = _ctx(settings, gl, prompts, chapter_num)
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
    best = None          # 1.4.6: longest finished (done_reason "stop"), non-empty reply rejected only as too short
    only_short = True    # 1.4.6: every failed attempt was a finished reply that was only too short
    floor = min(lo, CONDENSED_MIN_RATIO)
    for attempt in range(tries):
        temp = base_temp + 0.1 * attempt
        try:
            out, reason = ollama_chat(settings, system, user, temperature=min(temp, 1.0))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_err = "ollama: %s" % e
            only_short = False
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
            only_short = False
        elif reason == "length":
            last_err = "reply cut off (context too small?)"
            verdict = "cut off"
            only_short = False
        elif src_w >= 40 and ow < src_w * lo:
            last_err = "reply too short (%d of %d words)" % (ow, src_w)
            verdict = "too short"
            if reason == "stop" and (best is None or ow > best[1]):
                best = (out, ow, ratio)
        elif src_w >= 40 and ow > src_w * hi:
            last_err = "reply too long (%d of %d words)" % (ow, src_w)
            verdict = "too long"
            only_short = False
        log_event("polish attempt %d/%d %s: %d of %d words, ratio %.2f, done_reason %s, %s"
                  % (attempt + 1, tries, where, ow, src_w, ratio, reason or "?", verdict))
        if verdict == "ok":
            return out
    if only_short and best is not None and best[2] >= floor:
        if condensed_ok(text, best[0]):
            log_event("accepted condensed reply (%s: %d of %d words, ratio %.2f, below %.2f but at least %.2f)"
                      % (where, best[1], src_w, best[2], lo, floor))
            if condensed_out is not None:
                condensed_out.append({"words": best[1], "source_words": src_w, "ratio": round(best[2], 2)})
            return best[0]
        log_event("condensed reply not accepted (%s: %d of %d words, ratio %.2f): ending looks cut off or it is a "
                  "refusal or summary" % (where, best[1], src_w, best[2]))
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


def polish_title(settings, prompts, gl, raw_title, book_title="", chapter_num=None):
    raw = strip_book_title(raw_title, book_title)
    bare = strip_book_title(epub_io.bare_title(raw), book_title)
    if not bare:
        bare = epub_io.bare_title(raw) or raw
    if not bare:
        return ""
    sec = prompts.get("title", {})
    c = _ctx(settings, gl, prompts, chapter_num)
    c["glossary_block"] = _gblock(prompts.get("polish", {}), c)
    try:
        out, _r = ollama_chat(settings, fill(sec.get("system", ""), c),
                              fill(sec.get("user", "{title}"), {"title": bare, "book_title": book_title or ""}), temperature=0.2)
    except Exception:
        return bare
    out = (out.strip().split("\n") or [""])[0].strip().strip("\"'\u201c\u201d*# ")
    out = strip_book_title(epub_io.bare_title(out), book_title)
    out = epub_io.bare_title(strip_book_title(out, book_title))
    return out if 0 < len(out) <= 150 else bare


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
    c = _ctx(settings, gl, prompts, chapter_num, rule=False)
    n = int(settings.get("glossary_source_chars", 9000))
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
    src = read_text(src_path(slug, num))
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
    chunks = chunk_text(src, settings.get("chunk_words", 1400))
    out_parts, prev_tail, condensed = [], "", []
    for i, chunk in enumerate(chunks, 1):
        _set(current_part=("part %d/%d" % (i, len(chunks))) if len(chunks) > 1 else "text")
        if chunk.strip() == epub_io.SCENE_BREAK:
            out_parts.append(chunk)
            continue
        pol = polish_passage(settings, prompts, gl, book_title, epub_io.bare_title(raw_title) or raw_title, chunk, i, len(chunks), prev_tail, num, condensed)
        out_parts.append(pol)
        tail = [p for p in split_paragraphs(pol) if p != epub_io.SCENE_BREAK][-2:]
        prev_tail = "\n\n".join(tail)[-800:]
    text = clean_model_text("\n\n".join(out_parts), {})
    ptitle = ""
    if settings.get("polish_titles"):
        _set(current_part="title")
        ptitle = polish_title(settings, prompts, gl, raw_title, book_title, num)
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
