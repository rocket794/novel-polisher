"""Review glossary (1.3.6): a model checks every automatic character entry of a book's glossary, one entry per call,
and proposes keep / rename / remove / fix_gender with a one-line reason. Nothing changes until the user ticks proposals
and presses Apply; glossary.json is backed up first.

Runs as a background thread like the polish job (only one of the two at a time). Results are saved after every few
entries in projects/<slug>/glossary_review.json, so Stop, a restart of the app or a crash loses almost nothing and Start
resumes where it stopped. An entry is reviewed again only when its name, gender, pronouns or notes changed since.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path
import time
import urllib.error

import polisher as P

# 1.3.9: the review has its own limits, separate from the polish job's timeout_sec (900 s). On mum's PC one entry
# ("Helian Rongjiu") ran until that 900 s timeout, and Stop had to wait for the running call.
REVIEW_TIMEOUT = 240          # seconds for one entry (whole answer)
REVIEW_NUM_PREDICT = 3000     # max tokens (thinking + answer) per entry, so a runaway think cannot run to the timeout
# 1.4.2: two passes. Root cause of the 6+ hour review on mum's PC: every entry was one call to qwen3:8b WITH thinking
# (about 14 s each), while about two thirds of the answers were a plain "keep". Pass 1 now asks without thinking (gpt-oss:
# think "low") with a small token cap; a readable "keep" is accepted. Only a change (rename / remove / fix_gender), an
# unreadable or cut-off answer, or a timeout goes to pass 2, which is the 1.4.1 call with thinking on.
REVIEW_FAST_NUM_PREDICT = 700  # max tokens for the fast pass (the answer is one short JSON object)
REVIEW_FAST_TIMEOUT = 90       # seconds for the fast pass; on a timeout the entry goes to the thinking pass
# 1.4.3: the ETA is the average of the last ETA_WINDOW entries times the entries left, shown once ETA_MIN_DONE are done.
# Root cause of "43 min" turning into "almost 4 hours" on mum's PC: elapsed / done over the whole run, and the first
# entries were quick program decisions.
ETA_WINDOW = 30
ETA_MIN_DONE = 5


def rolling_eta(recent, done, left):
    """Seconds left from the recent per-entry times, or None while fewer than ETA_MIN_DONE entries are done."""
    if done < ETA_MIN_DONE or not recent:
        return None
    return int(sum(recent) / len(recent) * max(0, left))


def _log(msg):
    try:
        print("[review] %s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)
    except Exception:
        pass


class ReviewCancelled(Exception):
    pass


class ReviewTimeout(Exception):
    pass


class OllamaDown(Exception):
    pass


_REQ = {"resp": None, "cancelled": False}

REVIEW_DEFAULTS = {
    "system": (
        "You check ONE entry of a character glossary that was built automatically while a translated (mostly Chinese) "
        "web novel was being polished. The glossary may only contain NAMED characters: people, or animals and beings with "
        "a personal name. The automatic extraction often added things that are not names.\n"
        "Choose exactly one action:\n"
        "- keep: a real personal name, or a title/kinship word together with a personal name (\"Mrs. Gao\", "
        "\"Uncle Zhuang\", \"Sister-in-law Tian\", \"Lin Lingran\"), and the gender is right or unknown.\n"
        "- rename: ONLY when this entry is the same name written wrongly: a clear typo, or a split, spacing or hyphen "
        "error in the same name (\"Ou Yangfeng\" -> \"Ouyang Feng\"). Give the corrected name in new_name, as the novel "
        "writes it.\n"
        "- remove: NOT a named character: a label (\"Woman A\", \"Guest B\", \"Thug 2\"), a title or role on its own "
        "(\"Her Majesty\", \"Teacher\", \"Third Brother\", \"the old man\"), a description (\"golden monkey\"), a group, "
        "place, building, sect, item, skill, plant or time period, or a word that is ordinary English (\"Life\", "
        "\"House\", \"Water\").\n"
        "- fix_gender: a real named character whose gender or pronouns are wrong according to the notes and the text. "
        "Give gender (male, female, nonbinary or unknown) and pronouns (he/him, she/her, they/them).\n"
        "- alias: this entry is another name (nickname, pet name, short name or title form) of ONE character who already "
        "has an entry, and the notes or the text clearly say so (\"alias of X\", \"nickname of X\", \"short for X\", "
        "\"also called ...\"). Give that character's name in new_name, exactly as the glossary or the notes write it. "
        "The entry then becomes an alias of that character; its wording in the book does not change.\n"
        "Name rules (1.4.1, alias 1.4.3):\n"
        "- Aliases, nicknames, pet names, short names and title forms are names in their own right: never RENAME one to "
        "the character's full name (\"Ah Lin\", \"Lin'er\", \"Miss Zhao\", \"Brother Wu\", \"Mrs. Gao\", \"Steward Li\" "
        "stay as written; the novel uses that form, and the polisher needs it). When it is clearly another name of one "
        "known character, choose alias instead; when you are not sure who it means, choose keep.\n"
        "- Never rename an entry to a different person just because the notes or the text mention that person "
        "(a relative, companion, master, servant, someone the character supports, follows or meets). Names that share "
        "a surname or a syllable are usually different people (\"Zhao Le\" is not \"Zhao Lezheng\", \"Lin Ding\" is not "
        "\"Lin Lingran\"), and \"Mr. X\" and \"Mrs. X\" are two people.\n"
        "- Never move, drop or add a title (\"Steward Li\" stays \"Steward Li\", not \"Li Steward\" or \"Li\").\n"
        "- If you are not sure it is the same name written wrongly, choose keep.\n"
        "Gender rules (for fix_gender, or a gender given with rename):\n"
        "- Translation slips: these novels are machine-translated, and a single \"Sister X\", \"Miss X\", \"her\" or "
        "\"Brother X\", \"his\" next to a name is often a translation mistake. One word is never enough; suggest a "
        "change only when the text clearly and repeatedly shows the other gender in different chapters.\n"
        "- Quoted speech: words inside quotes are often said BY this character TO someone else (\"Girl, ...\" spoken by "
        "X is about the listener, not about X). Never use words inside quotes as evidence for X's own gender.\n"
        "- Nearby pronouns: a he/she close to the name often belongs to another person in the same sentence (the one X "
        "talks to, looks at or helps). Only count pronouns that clearly refer to X.\n"
        "- The program's pronoun count over several chapters is given with the entry. If it does not clearly support the "
        "new gender, choose keep. The program drops gender suggestions that its count does not support.\n"
        "- If the entry has gender_changes (a gender timeline), never suggest fix_gender.\n"
        "Think it through carefully, using the name, the notes, the pronoun count and the text excerpts. When it is a real "
        "name and you are not sure, choose keep. Answer with ONLY a JSON object: "
        "{\"action\": \"keep|rename|remove|fix_gender|alias\", \"new_name\": \"\", \"gender\": \"\", \"pronouns\": \"\", "
        "\"reason\": \"one short line\"}"
    ),
    # 1.4.3: added to the system text for the quick pass only. Root cause of 43% of the entries going to the slow pass on
    # mum's PC: without thinking, qwen3:8b flagged real names for "remove" (32 of 49 were "keep" after thinking) and
    # "fix_gender" (15 of 19).
    "fast_rule": (
        "QUICK CHECK: answer at once. Choose keep unless the entry is CLEARLY wrong. A real personal name is always "
        "keep, never remove, also when it is unusual, foreign-sounding, one word, a nickname, or a title with a name. "
        "Choose remove only for an obvious label, title alone, description, group, place, item or ordinary English word. "
        "Choose fix_gender only when the program's count above clearly shows the other gender. When in doubt, keep."
    ),
    "user": (
        "Book: {book_title}\n\nGlossary entry:\n{entry}\n\n{evidence}\n\n"
        "Text where this name appears (chapter {chapter}, where it first appeared, then up to two other chapters):\n"
        "<<<\n{snippet}\n>>>"
    ),
}

ACTIONS = ("keep", "rename", "remove", "fix_gender")
SAVE_EVERY = 5

REVIEW = {"running": False, "slug": None, "state": "idle", "model": "", "think": None, "done": 0, "total": 0,
          "current": "", "message": "", "last_error": "", "started": None, "finished": None, "eta_sec": None,
          "run_code_kept": 0, "run_code_removed": 0, "run_fast": 0, "run_thinking": 0}
_STOP = threading.Event()
_THREAD = None


def _busy_check():
    if REVIEW.get("running"):
        return "a glossary review is running (%s); stop it first" % REVIEW.get("slug")
    return ""


P.BUSY_CHECKS.append(_busy_check)


def _text(prompts, key):
    sec = (prompts or {}).get("glossary_review")
    v = sec.get(key) if isinstance(sec, dict) else None
    return v if isinstance(v, str) and v.strip() else REVIEW_DEFAULTS[key]


def state_path(slug):
    return P.pdir(slug) / "glossary_review.json"


def load_state(slug):
    st = P.read_json(state_path(slug), None)
    if not isinstance(st, dict):
        st = {}
    st.setdefault("reviewed", {})
    st.setdefault("applied", [])
    return st


def _snap(c):
    return {f: str(c.get(f) or "") for f in ("name", "gender", "pronouns", "notes")}


def _entry_text(c):
    lines = ["name: %s" % c.get("name", "")]
    if c.get("target"):
        lines.append("written in the polished text as: %s" % c["target"])
    for f in ("gender", "pronouns", "notes", "first_ch", "seen"):
        if c.get(f) not in (None, ""):
            lines.append("%s: %s" % (f, c[f]))
    if c.get("aliases"):
        lines.append("also called: " + ", ".join(str(a) for a in c["aliases"][:6]))
    gcs = c.get("gender_changes") or []
    if gcs:
        lines.append("gender_changes: " + "; ".join(
            "from chapter %s: %s (%s)" % (g.get("from_chapter"), g.get("gender"), g.get("pronouns")) for g in gcs if isinstance(g, dict)))
    return "\n".join(lines)


def snippet(slug, chapter, name, width=900):
    """About width characters of the chapter around the first place the name is written: the original chapter first,
    then the polished one. Falls back to the longest word of the name."""
    import re
    if not chapter:
        return "(no chapter recorded)"
    texts = [P.read_text(P.src_path(slug, chapter)), P.read_text(P.pol_path(slug, chapter))]
    needles = [name] + sorted(re.findall(r"[A-Za-z]{3,}", name or ""), key=len, reverse=True)
    for needle in needles:
        if not needle:
            continue
        rx = re.compile(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(needle), re.I)
        for t in texts:
            m = rx.search(t or "")
            if m:
                a = max(0, m.start() - width // 3)
                b = min(len(t), m.start() + width * 2 // 3)
                while a > 0 and not t[a - 1].isspace():
                    a -= 1
                while b < len(t) and not t[b].isspace():
                    b += 1
                return ("..." if a else "") + t[a:b].strip() + ("..." if b < len(t) else "")
    t = next((x for x in texts if x), "")
    return ("(the name is not written in chapter %s; its start:)\n" % chapter + t[:width // 2]) if t else "(chapter text not found)"


# ---------------------------------------------------------------- 1.3.8: gender suggestions are checked by code
# The model saw one excerpt and was easily fooled: a translation slip ("Sister Shito" for a boy), a word said BY the
# character TO someone else ("Girl, ..."), or a pronoun that belongs to another person in the same sentence. Now the
# program counts male and female signs for every mention of the name across the book, and a gender suggestion is only
# shown when that count clearly supports it. Otherwise it is dropped (kept in the review file as "dropped_gender").
import re as _re
import wordcheck as _W

_M_TITLE = r"brother(?:-in-law)?|mr\.?|mister|uncle|grandpa|grandfather|young\s+master|sir|lord|father|dad|daddy|prince|king|emperor|husband"
_F_TITLE = r"sister(?:-in-law)?|mrs\.?|miss|ms\.?|madam|madame|aunt|auntie|aunty|grandma|grandmother|granny|lady|young\s+lady|mother|mom|mum|princess|queen|empress|wife"
_MT_BEFORE = _re.compile(r"(?<![A-Za-z])(?:%s)[\s\-]+$" % _M_TITLE, _re.I)
_FT_BEFORE = _re.compile(r"(?<![A-Za-z])(?:%s)[\s\-]+$" % _F_TITLE, _re.I)
_MT_START = _re.compile(r"(?:%s)[\s\-]+[A-Z]" % _M_TITLE, _re.I)
_FT_START = _re.compile(r"(?:%s)[\s\-]+[A-Z]" % _F_TITLE, _re.I)
_MP = _re.compile(r"\b(?:he|himself)\b", _re.I)
_FP = _re.compile(r"\b(?:she|herself)\b", _re.I)
_PEOPLE = _re.compile(r"\b(?:man|men|woman|women|girl|girls|boy|boys|lady|ladies|mother|father|mom|dad|wife|husband|sister|"
                      r"brother|aunt|auntie|uncle|child|children|kid|kids|daughter|son|grandma|grandpa|granny|grandmother|"
                      r"grandfather|someone|somebody|everyone|people|person|guy|youth|maid|servant|elder|teacher|master|"
                      r"doctor|officer|nurse|baby)\b", _re.I)
_SENT_END = _re.compile(r"[.!?]")
_CAP = _re.compile(r"\b[A-Z][a-z]+\b")
_FUNC = set("he she his him her hers they them their it its we us our you your i me my this that these those the a an and "
            "but then when after before while as so if or with without at in on of to for from by not no yes just only "
            "even also still however suddenly seeing hearing although though because since until once now".split())
_TXT = {"slug": None, "t": {}, "n": 0}
EV_MAX_MENTIONS = 160
EV_MAX_VOTES = 40


def _chapter_count(slug):
    if _TXT["slug"] != slug:
        _TXT.update(slug=slug, t={}, n=len((P.load_project(slug) or {}).get("chapters", []) or []))
    return _TXT["n"]


def _chapter_text(slug, n):
    _chapter_count(slug)
    t = _TXT["t"].get(n)
    if t is None:
        t = P.read_text(P.src_path(slug, n)) or P.read_text(P.pol_path(slug, n)) or ""
        _TXT["t"][n] = t
    return t


def _mask_quotes(t):
    """The text with everything inside quotes (and the quote marks) replaced by spaces, same length."""
    out, inq = list(t), False
    for i, ch in enumerate(t):
        if ch == "\u201c":
            inq = True
        elif ch == "\u201d":
            inq = False
        elif ch == '"':
            inq = not inq
        elif not inq:
            continue
        out[i] = " "
    return "".join(out)


def _name_variants(c):
    out = []
    for n in [c.get("name"), c.get("target")] + list(c.get("aliases") or []):
        n = str(n or "").strip()
        if len(n) >= 2 and P._key(n) not in [P._key(x) for x in out]:
            out.append(n)
    return out


def _excerpt(t, m, width=240):
    a = max(0, m.start() - width // 3)
    b = min(len(t), m.end() + width * 2 // 3)
    while a > 0 and not t[a - 1].isspace():
        a -= 1
    while b < len(t) and not t[b].isspace():
        b += 1
    return ("..." if a else "") + t[a:b].strip() + ("..." if b < len(t) else "")


def _vote(para, nq, m, own):
    """male / female / None for one mention of the name."""
    g = m.group(0)
    if _MT_START.match(g):
        return "male"
    if _FT_START.match(g):
        return "female"
    pre = para[max(0, m.start() - 30):m.start()]
    if _MT_BEFORE.search(pre):
        return "male"
    if _FT_BEFORE.search(pre):
        return "female"
    if nq[m.start()] == " ":
        return None                      # the name is inside quoted speech: nearby pronouns belong to the speaker
    stop = _SENT_END.search(nq, m.end())
    w = nq[m.end():stop.start() if stop else len(nq)]
    cut = len(w)
    pm = _PEOPLE.search(w)
    if pm:
        cut = pm.start()                 # "... glared at the woman, she ..." : the pronoun is the woman's
    for tm in _CAP.finditer(w, 0, cut):
        tok = tm.group(0)
        low = tok.lower()
        if tok in own or low in _FUNC or low in _W.COMMON_EN or low in _W.TITLE_WORDS:
            continue
        cut = tm.start()                 # another named person: pronouns after it may be theirs
        break
    w = w[:cut]
    mm, ff = len(_MP.findall(w)), len(_FP.findall(w))
    return "male" if mm > ff else ("female" if ff > mm else None)


def gender_evidence(slug, c, _unused=None):
    """Counts male and female signs for the mentions of the entry's name (name, target and aliases) across the book,
    starting at its first chapter: a title right before the name (Brother/Mr./Uncle... or Sister/Mrs./Miss/Aunt...),
    or he/himself vs she/herself after the name in the same sentence. Words inside quotes and pronouns after another
    person's name are not counted. One vote per mention. Also picks excerpts from other chapters for the model."""
    names = _name_variants(c)
    ev = {"male": 0, "female": 0, "mentions": 0, "chapters": 0, "ex": {"male": [], "female": []}, "snips": []}
    if not names or not slug:
        return ev
    try:
        total = _chapter_count(slug)
    except Exception:
        return ev
    rx = _re.compile(r"(?<![A-Za-z])(?:%s)(?![A-Za-z])" % "|".join(_re.escape(n) for n in sorted(names, key=len, reverse=True)))
    own = set(tok for n in names for tok in _re.findall(r"[A-Za-z]+", n))
    try:
        first = max(1, int(c.get("first_ch") or 1))
    except (TypeError, ValueError):
        first = 1
    chs, cands = set(), []
    for n in list(range(first, total + 1)) + list(range(1, min(first, total + 1))):
        t = _chapter_text(slug, n)
        if not t or not rx.search(t):
            continue
        for para in t.split("\n"):
            if not rx.search(para):
                continue
            nq = _mask_quotes(para)
            for m in rx.finditer(para):
                ev["mentions"] += 1
                v = _vote(para, nq, m, own)
                if v:
                    ev[v] += 1
                    chs.add(n)
                    if len(ev["ex"][v]) < 3 and n not in [e[0] for e in ev["ex"][v]]:
                        ev["ex"][v].append((n, _excerpt(para, m)))
                if n != first and (not cands or (n - cands[-1][0] >= 3 and len(cands) < 12)) and len(para) > 40:
                    cands.append((n, _excerpt(para, m, 450)))
        if ev["mentions"] >= EV_MAX_MENTIONS or ev["male"] + ev["female"] >= EV_MAX_VOTES:
            break
    ev["chapters"] = len(chs)
    if cands:
        pick = [cands[len(cands) // 2], cands[-1]] if len(cands) > 1 else cands[:1]
        ev["snips"] = sorted(set(pick), key=lambda x: x[0])
    return ev


def evidence_text(ev, c):
    if c.get("gender_changes"):
        return "Program note: this entry has a gender timeline (gender_changes), so its gender is not reviewed."
    return ("Program check of the gender over the whole book (one vote per mention; words inside quotes and pronouns "
            "that come after another person's name are not counted): male signs %d (he/himself after the name, "
            "Brother/Mr./Uncle/... before it), female signs %d (she/herself, Sister/Mrs./Miss/Aunt/...), from %d "
            "mentions; stored gender: %s." % (ev.get("male", 0), ev.get("female", 0), ev.get("mentions", 0),
                                               c.get("gender") or "unknown"))


def _ev_small(ev, gender=None):
    out = {"m": ev.get("male", 0), "f": ev.get("female", 0), "mentions": ev.get("mentions", 0), "chapters": ev.get("chapters", 0)}
    if gender in ("male", "female"):
        other = "female" if gender == "male" else "male"
        ex = [{"ch": n, "g": gender, "q": q} for n, q in ev["ex"][gender][:2]]
        ex += [{"ch": n, "g": other, "q": q} for n, q in ev["ex"][other][:1]]
        out["examples"] = ex
    return out


def _gate_why(g, c, ev):
    """None when the count clearly supports gender g, otherwise why the suggestion is dropped."""
    if c.get("gender_changes"):
        return "the entry has a gender timeline"
    if g not in ("male", "female"):
        return "the text check can only confirm male or female"
    other = "female" if g == "male" else "male"
    s_new, s_old = ev.get(g, 0), ev.get(other, 0)
    if s_new < 3:
        return "the text has only %d %s sign(s) for this name" % (s_new, g)
    if s_new < 4 * s_old:
        return "the text has %d %s and %d %s signs, not a clear majority" % (s_new, g, s_old, other)
    return None


def gate_gender(res, c, ev):
    g = res.get("gender") or ""
    if res.get("action") not in ("fix_gender", "rename") or not g:
        res["ev"] = _ev_small(ev)
        return res
    why = _gate_why(g, c, ev)
    if why is None:
        res["gender_check"] = "supported"
        res["ev"] = _ev_small(ev, g)
        return res
    res["dropped_gender"] = {"gender": g, "pronouns": res.get("pronouns") or "", "why": why}
    res["gender"], res["pronouns"] = "", ""
    if res.get("action") == "fix_gender":
        res["action"] = "keep"
    res["gender_check"] = "dropped"
    res["ev"] = _ev_small(ev)
    return res


def _regate_old(slug, st, by):
    """Gender suggestions saved by 1.3.6/1.3.7 (not checked yet) are checked once now. Returns True if any changed."""
    changed = False
    for k, r in st.get("reviewed", {}).items():
        c = by.get(k)
        if not c or r.get("gender_check") or not r.get("gender") or r.get("action") not in ("fix_gender", "rename"):
            continue
        if r.get("snapshot") != _snap(c):
            continue
        try:
            gate_gender(r, c, gender_evidence(slug, c))
        except Exception as e:
            r["gender_check"] = "error: %s" % e
        changed = True
    return changed


def _normalize(obj, c):
    if not isinstance(obj, dict):
        return None
    act = str(obj.get("action") or "").strip().lower().replace("-", "_").replace(" ", "_")
    act = {"delete": "remove", "fix": "fix_gender", "gender": "fix_gender", "fixgender": "fix_gender"}.get(act, act)
    # 1.4.3: "alias" (another name of an existing character) is a rename that check_rename turns into "add as alias of X"
    as_alias = act in ("alias", "alias_of", "add_alias", "add_as_alias", "merge", "merge_alias", "aliases")
    if as_alias:
        act = "rename"
    if act not in ACTIONS:
        return None
    new_name = str(obj.get("new_name") or "").strip()[:60]
    gender = P._norm_gender(obj.get("gender")) if str(obj.get("gender") or "").strip() else ""
    pron = P._norm_pron(obj.get("pronouns"), gender) if gender else ""
    if act == "rename" and (not new_name or P._key(new_name) == P._key(c.get("name"))):
        act = "keep" if not gender or gender == P._norm_gender(c.get("gender")) else "fix_gender"
    if act == "fix_gender" and (not gender or (gender == P._norm_gender(c.get("gender")) and pron == str(c.get("pronouns") or "").strip().lower())):
        act = "keep"
    out = {"action": act, "new_name": new_name if act == "rename" else "", "gender": gender if act in ("rename", "fix_gender") else "",
           "pronouns": pron if act in ("rename", "fix_gender") else "", "reason": str(obj.get("reason") or "").strip()[:240]}
    if as_alias and act == "rename":
        out["as_alias"] = True
        out["gender"], out["pronouns"] = "", ""      # an alias takes the character's gender
    return out


# ---------------------------------------------------------------- 1.4.1: rename check by the program
# Root cause of the 1.4.0 "name makeover" on mum's PC: the model renamed aliases, nicknames and title forms to the full
# name in the notes ("alias of X"), and renamed people to a relative or companion named in the notes; apply() then merged
# every such rename into the existing entry and deleted the old one. The program now decides what a rename is:
#   spacing  - the same letters apart from spaces, hyphens, apostrophes and case: a normal rename
#   merge    - the new name is another existing character (name or alias): shown as "merge with X?", never ticked by "Tick all"
#   rename   - a new spelling that no entry has yet: a normal rename
# and turns it into keep when the notes say the entry is a relative of the new name, or when only the word order changed
# (a title moved: "Steward Li" -> "Li Steward").

_REL_WORD = P._REL_WORD       # 1.4.3: shared with the extraction merge (polisher.py)


def letters(s):
    """Only the letters and digits of a name, lower case ("He Lian-rongjiu" == "helianrongjiu")."""
    return re.sub(r"[\W_]+", "", str(s or "").lower())


_name_rx = P._name_rx
is_relative_of = P.is_relative_of


def name_index(chars):
    """Lookup for rename checks: name key, alias key and letters-only name -> entry."""
    idx = {}
    for c in chars or []:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            continue
        idx.setdefault(("n", P._key(c.get("name"))), c)
        idx.setdefault(("l", letters(c.get("name"))), c)
        for a in (c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []:
            if str(a or "").strip():
                idx.setdefault(("a", P._key(a)), c)
                idx.setdefault(("l", letters(a)), c)
    return idx


def find_other(idx, new_name, c):
    """The existing entry (not c) that new_name already names, by name, alias or letters-only spelling, or None."""
    for kind, k in (("n", P._key(new_name)), ("a", P._key(new_name)), ("l", letters(new_name))):
        o = idx.get((kind, k))
        if o is not None and o is not c:
            return o
    return None


def check_rename(r, c, idx):
    """Classify (or overrule) a rename suggestion; returns a new dict, r itself is not changed. Other actions pass."""
    if not isinstance(r, dict) or r.get("action") != "rename" or not isinstance(c, dict):
        return r
    out = {k: v for k, v in r.items() if k not in ("kind", "merge_with")}
    old, new = str(c.get("name") or ""), str(r.get("new_name") or "")
    why = ""
    if letters(new) == letters(old):
        out["kind"] = "spacing"
        return out
    if sorted(letters(w) for w in P._key(old).split()) == sorted(letters(w) for w in P._key(new).split()):
        why = "only the word order would change (a title moved)"
    elif is_relative_of(c.get("notes"), new):
        why = "the notes say this is a relative of %s, a different person" % new
    if why:
        g = r.get("gender") or ""
        gender_change = bool(g) and g != P._norm_gender(c.get("gender"))
        out.update({"action": "fix_gender" if gender_change else "keep", "new_name": "",
                    "model_new_name": new, "guard": why,
                    "reason": ("Kept by the program: %s. (The model suggested renaming to %s: %s)" % (why, new, r.get("reason") or ""))[:400]})
        if not gender_change:
            out["gender"], out["pronouns"] = "", ""
        return out
    other = find_other(idx, new, c)
    # 1.4.3: "Mr. X" is never another name of a woman (or "Mrs. X" of a man); an alias needs an existing character
    if other is not None and P.title_conflict(old, other):
        why = P.title_conflict(old, other)
    elif other is None and r.get("as_alias"):
        why = "no character called %s is in the glossary" % new
    if why:
        out.update({"action": "keep", "new_name": "", "gender": "", "pronouns": "", "model_new_name": new, "guard": why,
                    "reason": ("Kept by the program: %s. (The model suggested %s %s: %s)" % (
                        why, "adding it as an alias of" if r.get("as_alias") else "merging it into", new, r.get("reason") or ""))[:400]})
        return out
    if other is not None:
        # 1.4.3: a clear alias (the model chose "alias", or the notes say "alias of / nickname of / short for X") is
        # "add as alias of X"; any other rename to an existing character stays an uncertain "merge with X?"
        names = [other.get("name"), other.get("target"), new] + list(other.get("aliases") or [])
        clear = bool(r.get("as_alias")) or P.says_alias_of(c.get("notes"), [x for x in names if x])
        out["kind"] = "alias" if clear else "merge"
        out["merge_with"] = other.get("name") or new
        out["gender"], out["pronouns"] = ("", "") if clear else (out.get("gender", ""), out.get("pronouns", ""))
    else:
        out["kind"] = "rename"
    return out


def review_chat(settings, system, user, model, think, num_predict=REVIEW_NUM_PREDICT, timeout=None):
    """One review call, streamed, so Stop can close it and the total time is limited to timeout (REVIEW_TIMEOUT)."""
    limit = int(timeout or REVIEW_TIMEOUT)
    url = (settings.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
    options = {"temperature": 0.2, "num_ctx": int(settings.get("num_ctx", 16384))}
    if num_predict:
        options["num_predict"] = int(num_predict)
    body = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": True, "format": "json", "options": options}
    if settings.get("keep_alive"):
        body["keep_alive"] = settings["keep_alive"]
    if think is not None:
        body["think"] = think
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
    t0 = time.time()
    content, done_reason = "", ""
    try:
        r = urllib.request.urlopen(req, timeout=limit)
    except urllib.error.HTTPError as e:
        raise RuntimeError("Ollama answered HTTP %s: %s" % (e.code, e.read()[:200].decode("utf-8", "replace")))
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, __import__("socket").timeout)):
            raise ReviewTimeout("timed out after %d s" % limit)
        raise OllamaDown("cannot reach Ollama (%s)" % e.reason)
    _REQ["resp"] = r
    try:
        for raw in r:
            if _STOP.is_set() or _REQ["cancelled"]:
                raise ReviewCancelled()
            if time.time() - t0 > limit:
                raise ReviewTimeout("timed out after %d s" % limit)
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if msg.get("error"):
                raise RuntimeError("Ollama error: %s" % msg["error"])
            content += ((msg.get("message") or {}).get("content") or "")
            if msg.get("done"):
                done_reason = msg.get("done_reason") or ""
    except ReviewCancelled:
        raise
    except ReviewTimeout:
        raise
    except Exception as e:
        if _STOP.is_set() or _REQ["cancelled"]:
            raise ReviewCancelled()
        if isinstance(e, (TimeoutError, __import__("socket").timeout)) or "timed out" in str(e):
            raise ReviewTimeout("timed out after %d s" % limit)
        raise
    finally:
        _REQ["resp"] = None
        try:
            r.close()
        except Exception:
            pass
    import re
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S | re.I)
    return content.strip(), done_reason


def code_decision(c):
    """1.3.9: obvious non-names are decided by code, without a model call: the same check that keeps labels and titles
    out of the auto glossary (polisher.auto_name_problem). Only a "remove" proposal, which the user still ticks."""
    why = P.auto_name_problem(c.get("name") or "")
    if not why:
        return None
    return {"action": "remove", "new_name": "", "gender": "", "pronouns": "", "by_code": True,
            "reason": "Not a name (%s). Decided by the program, without the model." % why}


# ---------------------------------------------------------------- 1.4.2: obvious clean names are kept by code
# Root cause of most of the review time: the model was asked about every entry, also about ordinary, well-attested
# names with nothing to fix. The program now keeps such an entry itself, without a model call, but only when nothing
# about it could need a change: a clean 1-3 word name, seen at least 3 times, no other entry or alias spelled nearly the
# same (so split or joined spellings like "He Lianrongjiu" / "Helian Rongjiu" always go to the model), notes without a
# warning word, no gender timeline, and the program's pronoun count does not dispute the stored gender. Everything else
# still goes to the model. It is shown as "kept by the program"; nothing in the glossary changes.
AUTO_KEEP_MIN_SEEN = 3
_TITLE_ABBR = {"mr.", "mrs.", "ms.", "dr."}
_NAME_WORD = re.compile(r"^[A-Za-z][A-Za-z'\u2019]*(?:-[A-Za-z][A-Za-z'\u2019]*)*$")
# 1.4.3: root cause of auto-keep firing for only 6 of 210 entries on mum's PC: the 1.4.2 list blocked ordinary story
# words ("son of the Gao family", "village", "dog", "space"). Now only notes that say the entry ITSELF is another name, a
# duplicate or not a character stop the auto-keep.
_RED_FLAG = re.compile(
    r"\b(?:(?:alias|nick-?name|pet\s+name|short(?:ened)?\s+(?:name|form)|title\s+form|courtesy\s+name|"
    r"form\s+of\s+address|another\s+name|other\s+name|different\s+name)\s+(?:of|for|used\s+for)|"
    r"short\s+for|same\s+(?:person|character|people)\s+as|duplicate|typo|misspel\w*|mis-?spelling|"
    r"a\.?k\.?a\.?|also\s+known\s+as|(?:is|are)\s+also\s+called|"
    r"not\s+(?:a|an)\s+(?:real\s+|actual\s+)?(?:name|character|person|people)|not\s+named|unnamed|nameless|"
    r"generic\s+(?:term|title|label|word|role)|"
    r"(?:is|are)\s+(?:a|an|the)\s+(?:name\s+of\s+(?:a|an|the)\s+)?(?:place|location|village|town|city|country|kingdom|"
    r"sect|clan|organi[sz]ation|group|item|object|artifact|artefact|weapon|treasure|pill|technique|skill|building|"
    r"title|rank|term)\b|"
    r"(?:name|title)\s+of\s+(?:a|an|the)\s+(?:place|location|village|town|city|sect|clan|organi[sz]ation|group|item|"
    r"object|artifact|weapon|treasure|pill|technique|skill|building|shop|restaurant|company))", re.I)


def _plain_name_words(name):
    """The words of a clean personal name (1-3 words of letters, with hyphens or apostrophes inside a word and an
    optional Mr./Mrs./Ms./Dr. first), or None when the name has anything else in it."""
    toks = str(name or "").split()
    if not 1 <= len(toks) <= 3:
        return None
    out = []
    for i, t in enumerate(toks):
        if i == 0 and t.lower() in _TITLE_ABBR:
            out.append(t[:-1])
            continue
        if not _NAME_WORD.match(t):
            return None
        out.append(t)
    return out


def _one_edit(a, b):
    """True when a and b differ by exactly one inserted, deleted or changed letter."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1 or a == b:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] if la == lb else a[i:] == b[i + 1:]


def twin_index(chars):
    """Letters-only spellings (name, target, aliases) of every character entry, for the near-duplicate check."""
    out = []
    for c in chars or []:
        if not isinstance(c, dict):
            continue
        forms = [c.get("name"), c.get("target")] + (list(c.get("aliases") or []) if isinstance(c.get("aliases"), list) else [])
        for f in forms:
            k = letters(f)
            if k:
                out.append((k, c))
    return out


_TWIN_TITLES = {"mr", "mrs", "ms", "dr", "miss", "mister", "madam", "madame"}


def _name_parts(f):
    """(titles, words) of a name in letters-only form: "Mrs. Wei" -> (["mrs"], ["wei"])."""
    ws = [letters(w) for w in re.split(r"[\s]+", str(f or "").strip()) if letters(w)]
    tit = []
    while ws and (ws[0] in _TWIN_TITLES or ws[0] in _W.TITLE_WORDS) and len(ws) > 1:
        tit.append(ws.pop(0))
    return tit, ws


def is_twin(a, b):
    """1.4.3: True when two spellings are the same name written differently: the same letters apart from spaces,
    hyphens, apostrophes and case ("He Lianrongjiu" / "Helian Rongjiu"), or a one-letter typo in a long name (6+ letters,
    in the same title and the same other words: "Murong Lingran" / "Murong Lingrann"). One name inside another
    ("Murong" / "Murong Lingran", "Shi" / "Liu Shi"), "Mr." vs "Mrs." and short names one letter apart ("Mrs. Wei" /
    "Mrs. Wen", "Ding" / "Ling") are different people. Root cause of 408 blocked entries on mum's PC in 1.4.2."""
    la, lb = letters(a), letters(b)
    if not la or not lb:
        return False
    if la == lb:
        return True
    if not _one_edit(la, lb):
        return False
    ta, wa = _name_parts(a)
    tb, wb = _name_parts(b)
    if ta != tb:
        return False                    # Mr. / Mrs. or another title: two people
    if len(wa) == len(wb):
        diff = [(x, y) for x, y in zip(wa, wb) if x != y]
        return len(diff) == 1 and min(len(diff[0][0]), len(diff[0][1])) >= 6 and _one_edit(diff[0][0], diff[0][1])
    ca, cb = "".join(wa), "".join(wb)
    return min(len(ca), len(cb)) >= 6 and _one_edit(ca, cb)


def has_twin(c, twins):
    """The other entry's spelling that is the same name written differently (is_twin), or "" when there is none."""
    own = [x for x in [c.get("name"), c.get("target")] + list(c.get("aliases") or []) if letters(x)]
    own_l = [letters(x) for x in own]
    for k, o in twins or []:
        if o is c:
            continue
        for n, f in zip(own_l, own):
            if abs(len(k) - len(n)) > 1:
                continue
            if k == n:
                return k
            if _one_edit(k, n) and any(is_twin(f, of) for of in _forms(o) if letters(of) == k):
                return k
    return ""


def _forms(c):
    return [x for x in [c.get("name"), c.get("target")] + (list(c.get("aliases") or []) if isinstance(c.get("aliases"), list) else [])
            if str(x or "").strip()]


def _clear_gender(ev):
    """male / female when the program's count clearly shows it (the same bar as for a gender suggestion), else None."""
    m, f = int(ev.get("male", 0) or 0), int(ev.get("female", 0) or 0)
    if m >= 3 and m >= 4 * f:
        return "male"
    if f >= 3 and f >= 4 * m:
        return "female"
    return None


def auto_keep_why(c, ev, twins):
    """None when the entry needs the model, otherwise the short reason it is an obvious clean name."""
    if twins is None or not isinstance(c, dict):
        return None
    name = str(c.get("name") or "").strip()
    ws = _plain_name_words(name)
    if not ws:
        return None
    low = [w.lower() for w in ws]
    real = [w for w in low if w not in _W.TITLE_WORDS]
    if not real or any(re.sub(r"['\u2019]", "", w) in _W.COMMON_EN for w in real):
        return None                      # a title or role alone, or an ordinary English word in it
    if len(letters(name)) < 4:
        return None                      # too short to tell apart from other names
    try:
        seen = int(c.get("seen") or 0)
    except (TypeError, ValueError):
        seen = 0
    if seen < AUTO_KEEP_MIN_SEEN:
        return None
    if c.get("gender_changes") or (c.get("target") and P._key(c.get("target")) != P._key(name)):
        return None
    if _RED_FLAG.search(str(c.get("notes") or "")):
        return None
    if int(ev.get("mentions", 0) or 0) < 2:
        return None                      # the name is hardly written in the chapters: let the model look
    if has_twin(c, twins):
        return None
    g = P._norm_gender(c.get("gender"))
    pron = re.sub(r"\s+", "", str(c.get("pronouns") or "").lower())
    if g in P.GT_DEFAULT_PRONOUNS and pron and pron != P.GT_DEFAULT_PRONOUNS[g]:
        return None                      # stored pronouns do not match the stored gender
    clear = _clear_gender(ev)
    m, f = int(ev.get("male", 0) or 0), int(ev.get("female", 0) or 0)
    if g in ("male", "female"):
        own, other = (m, f) if g == "male" else (f, m)
        if clear and clear != g:
            return None
        if other >= 2 and own < 4 * other:
            return None                  # the count disputes the stored gender
        gtxt = "gender %s fits the text (%d %s, %d other signs)" % (g, own, g, other)
    elif g == "nonbinary" or not g or g == "unknown":
        if clear:
            return None                  # gender unknown/nonbinary but the text clearly shows male or female
        gtxt = "gender %s, the text shows no clear gender" % (g or "unknown")
    else:
        return None
    return "Clean name seen %d times, no similar spelling in the glossary, %s." % (seen, gtxt)


def review_one(settings, prompts, model, think, book_title, slug, c, names_rx=None, twins=None):
    code = code_decision(c)
    if code:
        return code
    ev = gender_evidence(slug, c, names_rx)
    why = auto_keep_why(c, ev, twins)      # 1.4.2: obvious clean names, no model call
    if why:
        return {"action": "keep", "new_name": "", "gender": "", "pronouns": "", "by_code": True,
                "reason": "Kept by the program, without the model: " + why, "ev": _ev_small(ev)}
    snips = [snippet(slug, c.get("first_ch"), c.get("name") or "", width=700)]
    for ch, ex in ev.get("snips", [])[:2]:
        snips.append("[chapter %s] %s" % (ch, ex))
    if len(snips) > 1:
        snips[0] = "[chapter %s] %s" % (c.get("first_ch") or "?", snips[0])
    user = P.fill(_text(prompts, "user"), {"book_title": book_title or "", "entry": _entry_text(c),
                                           "chapter": c.get("first_ch") or "?",
                                           "evidence": evidence_text(ev, c),
                                           "snippet": "\n...\n".join(snips)})
    fast_note = ""
    if think is not None:
        # 1.4.2 pass 1: no thinking (True -> False; an effort level like gpt-oss "medium"/"high" -> "low")
        fast_think = False if think is True else ("low" if isinstance(think, str) else False)
        try:
            fast_system = _text(prompts, "system") + "\n" + _text(prompts, "fast_rule")   # 1.4.3: keep unless clearly wrong
            content, done_reason = review_chat(settings, fast_system, user, model, fast_think,
                                               num_predict=REVIEW_FAST_NUM_PREDICT, timeout=REVIEW_FAST_TIMEOUT)
            res = None if done_reason == "length" else _normalize(P._parse_json_obj(content), c)
            if res and res.get("action") == "keep":
                res["pass"] = "fast"
                return gate_gender(res, c, ev)
            # 1.4.3: a quick gender change that the program's count does not support is kept by code, without the slow
            # pass (the slow pass's answer would be dropped by the same check anyway: 15 of 19 on mum's PC)
            if res and res.get("action") == "fix_gender":
                why_g = _gate_why(res.get("gender") or "", c, ev)
                if why_g:
                    return {"action": "keep", "new_name": "", "gender": "", "pronouns": "", "pass": "fast",
                            "gender_check": "dropped", "ev": _ev_small(ev),
                            "dropped_gender": {"gender": res.get("gender") or "", "pronouns": res.get("pronouns") or "", "why": why_g},
                            "reason": ("Kept by the program: the quick answer suggested %s, but %s." % (
                                res.get("gender") or "another gender", why_g))[:240]}
            fast_note = (res or {}).get("action") or ("cut off" if done_reason == "length" else "unreadable")
        except ReviewTimeout:
            fast_note = "timeout"
    err = ""
    for attempt in range(2):
        content, done_reason = review_chat(settings, _text(prompts, "system"), user, model, think,
                                           num_predict=None if attempt else REVIEW_NUM_PREDICT)
        if done_reason == "length" and not attempt:
            continue          # cut off by the token cap: try once more without the cap
        res = _normalize(P._parse_json_obj(content), c)
        if res:
            if think is not None:
                res["pass"] = "thinking"
                res["fast_answer"] = fast_note
            return gate_gender(res, c, ev)
        err = "unreadable answer: %s" % (content or "")[:160]
    # 1.3.7: a refusal or garbled reply twice: the entry is marked "skipped" and left unchanged (not retried on resume)
    return {"action": "skipped", "new_name": "", "gender": "", "pronouns": "", "reason": err, "ev": _ev_small(ev)}


def status(slug):
    st = load_state(slug) if slug else {}
    out = dict(REVIEW)
    if slug and REVIEW.get("slug") != slug:
        out.update({"running": False, "state": "idle", "done": 0, "total": 0, "current": "", "message": "", "last_error": ""})
    if slug:
        gl = P.load_glossary(slug)
        by = {P._key(c.get("name")): c for c in gl.get("characters", [])}
        idx = name_index(gl.get("characters", []))
        if not (REVIEW.get("running") and REVIEW.get("slug") == slug):
            try:
                if _regate_old(slug, st, by):
                    P.write_json(state_path(slug), st)
            except Exception:
                pass
        autos = [c for c in gl.get("characters", []) if c.get("auto")]
        applied = set(st.get("applied", []))
        props, reviewed_now, skipped_now = [], 0, 0
        code_kept, code_removed, by_model, code_twin = 0, 0, 0, 0
        for k, r in st.get("reviewed", {}).items():
            c = by.get(k)
            if c and r.get("snapshot") == _snap(c):
                r = check_rename(r, c, idx)     # 1.4.1: also results saved by 1.4.0 (shown, not rewritten in the file)
                if c.get("auto"):
                    reviewed_now += 1
                    if r.get("by_code"):        # 1.4.2: how many were decided by the program vs checked by the model
                        if r.get("twin_of"):
                            code_twin += 1      # 1.4.4: same-letter twin, decided without the model
                        elif r.get("action") == "keep":
                            code_kept += 1
                        else:
                            code_removed += 1
                    elif r.get("action") != "skipped":
                        by_model += 1
                if r.get("action") == "skipped":
                    skipped_now += 1
        # 1.4.4: the suggestions shown are the saved ones re-sorted by the program checks (twins, title aliases, guards),
        # also for a review saved by 1.4.3, without asking the model again
        twin_synth = 0
        for k, r in resolve_all(st, gl.get("characters", [])).items():
            c = by.get(k)
            if c is None or r.get("action") in ("keep", "skipped"):
                continue
            if r.get("twin_synth"):
                twin_synth += 1
            elif k in applied:
                continue
            props.append(dict(r, key=k, first_ch=c.get("first_ch"), seen=c.get("seen"),
                              cur_gender=c.get("gender", ""), cur_pronouns=c.get("pronouns", "")))
        props.sort(key=lambda p: (int(p.get("first_ch") or 0), p.get("name", "").lower()))
        dropped = sum(1 for k, r in st.get("reviewed", {}).items() if r.get("dropped_gender") and by.get(k) is not None
                      and r.get("snapshot") == _snap(by[k]))
        skips = []
        for k, r in st.get("reviewed", {}).items():
            c = by.get(k)
            if c and c.get("auto") and r.get("action") == "skipped" and r.get("snapshot") == _snap(c):
                skips.append({"key": k, "name": r.get("name") or c.get("name", ""), "reason": r.get("reason", ""),
                              "first_ch": c.get("first_ch")})
        skips.sort(key=lambda x: (int(x.get("first_ch") or 0), x["name"].lower()))
        out.update({"proposals": props, "gender_dropped_total": dropped, "skipped_list": skips, "auto_total": len(autos), "reviewed_total": reviewed_now,
                    "skipped_total": skipped_now, "saved_model": st.get("model", ""), "updated": st.get("updated"),
                    "code_kept_total": code_kept, "code_removed_total": code_removed, "model_total": by_model,
                    "code_twin_total": code_twin, "twin_suggestions": twin_synth})
    return out


def start(slug, model=None, retry_skipped=False, keys=None):
    global _THREAD
    with P._LOCK:
        if REVIEW.get("running"):
            raise RuntimeError("a glossary review is already running (%s)" % REVIEW.get("slug"))
        if P.JOB.get("running"):
            raise RuntimeError("a polish job is running (%s); stop it before reviewing the glossary" % P.JOB.get("slug"))
        proj = P.load_project(slug)
        if not proj:
            raise KeyError(slug)
        settings = dict(proj.get("settings") or {})
        model = (model or settings.get("model") or "").strip()
        if not model:
            raise ValueError("choose a model first")
        _STOP.clear()
        _REQ["cancelled"] = False
        if retry_skipped:
            st = load_state(slug)
            n = 0
            want = {P._key(k) for k in keys} if keys else None      # 1.3.10: retry only these skipped entries
            for k in [k for k, r in st["reviewed"].items() if r.get("action") == "skipped" and (want is None or k in want)]:
                del st["reviewed"][k]
                n += 1
            P.write_json(state_path(slug), st)
            _log("retry %d skipped entries (%s)" % (n, slug))
        REVIEW.update({"running": True, "slug": slug, "state": "running", "model": model, "think": None, "done": 0,
                       "total": 0, "current": "", "message": "starting", "last_error": "",
                       "started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": None, "eta_sec": None})
        _THREAD = threading.Thread(target=_worker, args=(slug, model), name="glossary-review", daemon=True)
        _THREAD.start()
        _log("start %s with %s" % (slug, model))
    return status(slug)


def stop():
    """1.3.9: Stop cancels the running Ollama call (closes the streamed response) instead of waiting for it."""
    _STOP.set()
    _REQ["cancelled"] = True
    r = _REQ.get("resp")
    if r is not None:
        try:
            r.close()
        except Exception:
            pass
    if REVIEW.get("running"):
        REVIEW["message"] = "stopping (the current entry is cancelled)"
        _log("stop requested (%s)" % REVIEW.get("slug"))
    return dict(REVIEW)


def reset(slug):
    """Forget the review results. 1.3.9: the review file is backed up first (glossary_review_backups/)."""
    with P._LOCK:
        if REVIEW.get("running") and REVIEW.get("slug") == slug:
            raise RuntimeError("stop the review first")
        src = state_path(slug)
        backup = ""
        if src.exists():
            bdir = P.pdir(slug) / "glossary_review_backups"
            bdir.mkdir(parents=True, exist_ok=True)
            dst = bdir / ("glossary_review-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(src, dst)
            backup = "glossary_review_backups/" + dst.name
            src.unlink()
        _log("start over (%s); backup: %s" % (slug, backup or "none"))
    out = status(slug)
    out["backup"] = backup
    return out


def _worker(slug, model):
    st = load_state(slug)
    try:
        proj = P.load_project(slug) or {}
        settings = dict(proj.get("settings") or {})
        prompts = P.load_prompts()
        book_title = proj.get("title") or slug
        think = P.thinking_mode(settings.get("ollama_url"), model)
        REVIEW["think"] = think
        if st.get("model") and st.get("model") != model:
            st.setdefault("models_used", [])
            if st["model"] not in st["models_used"]:
                st["models_used"].append(st["model"])
        st["model"] = model
        gl = P.load_glossary(slug)
        idx = name_index(gl.get("characters", []))     # 1.4.1: rename check
        twins = twin_index(gl.get("characters", []))   # 1.4.2: near-duplicate check for the code auto-keep
        canon, _members = twin_groups(gl.get("characters", []))   # 1.4.4: same-letter twins are decided by the program
        todo = []
        for c in gl.get("characters", []):
            k = P._key(c.get("name"))
            r = st["reviewed"].get(k)
            if c.get("auto") and not (r and r.get("snapshot") == _snap(c)):
                todo.append(c)
        REVIEW.update({"total": len(todo), "run_code_kept": 0, "run_code_removed": 0, "run_fast": 0, "run_thinking": 0,
                       "message": "reviewing %d entries with %s%s" % (
            len(todo), model, {None: " (no thinking)", True: " (quick answer first, thinks only when it suggests a change)",
                               "high": " (quick answer first, thinks only when it suggests a change)"}.get(think, ""))})
        done, fails, since_save = 0, 0, 0
        recent = []      # 1.4.3: seconds per entry of the last ETA_WINDOW entries, for the rolling ETA
        for c in todo:
            if _STOP.is_set():
                break
            REVIEW["current"] = c.get("name", "")
            if think == "high":
                think_use = "medium"      # 1.3.9: gpt-oss thinks less per entry; the answer is a short JSON object
            else:
                think_use = think
            t_entry = time.time()
            try:
                top = canon.get(id(c))
                if top is not None and not code_decision(c):
                    # 1.4.4: the same letters as another entry: no model call; shown as "add as alias of" (resolve_all)
                    res = {"action": "keep", "new_name": "", "gender": "", "pronouns": "", "by_code": True,
                           "twin_of": top.get("name", ""),
                           "reason": "Same name as %s written differently (decided by the program, without the model)." % top.get("name", "")}
                else:
                    res = review_one(settings, prompts, model, think_use, book_title, slug, c, twins=twins)
                res = check_rename(res, c, idx)      # 1.4.1: the program decides spacing fix / merge / keep
                if res.get("by_code"):
                    REVIEW["run_code_kept" if res.get("action") == "keep" else "run_code_removed"] += 1
                elif res.get("pass") == "fast":
                    REVIEW["run_fast"] += 1
                elif res.get("pass") == "thinking":
                    REVIEW["run_thinking"] += 1
                fails = 0
            except ReviewCancelled:
                break
            except OllamaDown as e:
                if _STOP.is_set():
                    break
                fails += 1
                REVIEW["last_error"] = "%s: %s" % (c.get("name", ""), e)
                _log("error %s: %s" % (c.get("name", ""), e))
                if fails >= 3:
                    raise RuntimeError("3 entries in a row failed; is Ollama running? last error: %s" % e)
                continue
            except Exception as e:
                if _STOP.is_set():
                    break
                # 1.3.9: a timed-out or failed entry is saved as "skipped" with the reason (listed, not retried silently)
                why = str(e) if isinstance(e, ReviewTimeout) else "failed: %s" % str(e)[:200]
                REVIEW["last_error"] = "%s: %s" % (c.get("name", ""), why)
                _log("%s %s: %s (saved as skipped)" % ("timeout" if isinstance(e, ReviewTimeout) else "error", c.get("name", ""), why))
                res = {"action": "skipped", "new_name": "", "gender": "", "pronouns": "", "reason": why}
            res.update({"name": c.get("name", ""), "snapshot": _snap(c), "model": model,
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"), "sec": round(time.time() - t_entry, 1)})
            k = P._key(c.get("name"))
            st["reviewed"][k] = res
            if k in st["applied"]:
                st["applied"].remove(k)
            done += 1
            since_save += 1
            recent.append(time.time() - t_entry)
            del recent[:-ETA_WINDOW]
            REVIEW.update({"done": done, "eta_sec": rolling_eta(recent, done, len(todo) - done)})
            if since_save >= SAVE_EVERY:
                st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
                P.write_json(state_path(slug), st)
                since_save = 0
        REVIEW.update({"state": "stopped" if _STOP.is_set() else "finished",
                       "message": ("stopped; Start resumes from here" if _STOP.is_set() else "done")})
        _log("%s %s: %d entries this run" % (REVIEW["state"], slug, done))
    except Exception as e:
        REVIEW.update({"state": "error", "last_error": str(e), "message": "stopped by an error; Start resumes from here"})
        _log("stopped by an error (%s): %s" % (slug, e))
    finally:
        st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            P.write_json(state_path(slug), st)
        except Exception as e:
            REVIEW["last_error"] = "could not save the review: %s" % e
        REVIEW.update({"running": False, "current": "", "finished": time.strftime("%Y-%m-%d %H:%M:%S"), "eta_sec": None})


def _keep_alias(other, c):
    """1.3.8: an alias merged into an existing entry stays in that entry's aliases and notes (1.4.3: polisher.add_aliases)."""
    return P.add_aliases(other, c)


def apply(slug, keys):
    """Apply the ticked proposals. Backs up glossary.json to glossary_backups/ first. Returns a summary."""
    keys = [P._key(k) for k in (keys or []) if str(k or "").strip()]
    if not keys:
        raise ValueError("nothing ticked")
    with P._LOCK:
        if P.JOB.get("running") and P.JOB.get("slug") == slug:
            raise RuntimeError("a polish job is running on this book; stop it before applying")
        st = load_state(slug)
        src = P.pdir(slug) / "glossary.json"
        bdir = P.pdir(slug) / "glossary_backups"
        bdir.mkdir(parents=True, exist_ok=True)
        backup = bdir / ("glossary-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
        P.write_text(backup, P.read_text(src, "{}"))
        gl = P.load_glossary(slug)
        chars = gl.get("characters", [])
        by = {P._key(c.get("name")): c for c in chars}
        drop, n = set(), {"remove": 0, "rename": 0, "merged": 0, "alias": 0, "fix_gender": 0, "skipped": 0}
        resolved = resolve_all(st, chars)     # 1.4.4: the same re-sorted suggestions the list shows (twins included)
        for k in keys:
            r = resolved.get(k)
            c = by.get(k)
            if not r or not c or id(c) in drop or r.get("snapshot") != _snap(c):
                n["skipped"] += 1
                continue
            # 1.4.1: the rename check runs again on the glossary as it is now (earlier applies in this batch included),
            # so a relative or a moved title is never renamed, and a merge goes into the entry that has that name or alias
            r = check_rename(r, c, name_index([x for x in chars if id(x) not in drop]))
            act = r.get("action")
            if act == "keep":
                n["skipped"] += 1
                continue
            if act == "remove":
                drop.add(id(c))
                n["remove"] += 1
            elif act == "rename":
                nk = P._key(r.get("new_name"))
                other = by.get(P._key(r.get("merge_with"))) if r.get("kind") in ("merge", "alias") else None
                if other is None or other is c or id(other) in drop:
                    other = by.get(nk)
                if other is not None and other is not c and id(other) not in drop:
                    _keep_alias(other, c)
                    other["seen"] = int(other.get("seen", 1) or 1) + int(c.get("seen", 1) or 1)
                    if c.get("first_ch") and (not other.get("first_ch") or int(c["first_ch"]) < int(other["first_ch"])):
                        other["first_ch"] = c["first_ch"]
                    drop.add(id(c))
                    n["alias" if r.get("kind") in ("alias", "spacing") else "merged"] += 1
                else:
                    c["name"] = r["new_name"]
                    by[nk] = c
                    if r.get("gender"):
                        c["gender"], c["pronouns"] = r["gender"], r.get("pronouns") or c.get("pronouns", "")
                    c["auto"] = False
                    n["rename"] += 1
            elif act == "fix_gender":
                c["gender"] = r.get("gender") or c.get("gender", "")
                c["pronouns"] = r.get("pronouns") or c.get("pronouns", "")
                c["auto"] = False
                n["fix_gender"] += 1
            else:
                n["skipped"] += 1
                continue
            if k not in st["applied"]:
                st["applied"].append(k)
        gl["characters"] = [c for c in chars if id(c) not in drop]
        P.save_glossary(slug, gl)
        st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        P.write_json(state_path(slug), st)
    n["backup"] = backup.name
    return n


# ---------------------------------------------------------------- 1.4.4: program checks on top of the saved review
# Root causes found in the 1.4.3 review on mum's PC (logs B_GGI_20261217-201637):
#  1. About 90 same-letter twins ("He Lianrongjiu" / "Helian Rongjiu", "Murongliang" / "Murong Liang", "Lizheng" /
#     "Li Zheng") were kept: the quick pass ("keep unless clearly wrong") said keep, although the program can see that
#     the letters are the same. The program now suggests folding the less used spelling into the main one itself.
#  2. Title forms whose notes say "alias of X" ("Ninth Brother", "Ninth Young Master", "Ama") were marked Remove by the
#     not-a-name check, which never read the notes. They now become "Add as alias of X" when X is in the glossary.
#  3. "Add as alias" trusted the notes alone: a male entry went into a female character ("Murong Ling" -> "Murong
#     Lingran"), and "Jiuge" / "He Lianhan" went to Murong Lingran while their same-letter twins ("Jiu Ge", "Helianhan")
#     are someone else. Those now go to the unticked "Merge suggestions".
# All three run whenever the review list is shown or applied (resolve_all), so a review saved by 1.4.3 is re-sorted
# without asking the model again. A running review also decides twins itself, without a model call.
TWIN_MIN_LETTERS = 4


def _seen_n(c):
    try:
        return int(c.get("seen") or 0)
    except (TypeError, ValueError):
        return 0


def _first_n(c):
    try:
        return int(c.get("first_ch") or 0) or 10 ** 9
    except (TypeError, ValueError):
        return 10 ** 9


def _well_written(name):
    """2: several words, each starting with a capital ("Murong Liang"); 1: one capitalised word; 0: anything else."""
    ws = str(name or "").split()
    if not ws or not all(w[:1].isupper() for w in ws):
        return 0
    return 2 if len(ws) > 1 else 1


def _canon_rank(c):
    """Which spelling of a same-letter group stays: your own entry first, then the one seen most, then the properly
    spaced and capitalised one, then the one met first."""
    return (0 if c.get("auto") else 1, _seen_n(c), _well_written(c.get("name")), -_first_n(c), str(c.get("name") or ""))


def twin_groups(chars):
    """Same-letter spellings (spaces, hyphens, apostrophes and case ignored). Returns (canon, members):
    canon[id(entry)] = the entry it should fold into (only for the entries that are not the main spelling),
    members[id(entry)] = every entry of its group. An entry spelled like another character's alias (letters only) belongs
    to that character."""
    chars = [c for c in chars or [] if isinstance(c, dict) and str(c.get("name") or "").strip()]
    by_l = {}
    for c in chars:
        k = letters(c.get("name"))
        if len(k) >= TWIN_MIN_LETTERS:
            by_l.setdefault(k, []).append(c)
    canon, members = {}, {}
    for g in by_l.values():
        if len(g) < 2:
            continue
        top = max(g, key=_canon_rank)
        for c in g:
            members[id(c)] = g
            if c is not top:
                canon[id(c)] = top
    owner = {}
    for c in chars:
        own = letters(c.get("name"))
        for a in [c.get("target")] + (list(c.get("aliases") or []) if isinstance(c.get("aliases"), list) else []):
            la = letters(a)
            if len(la) >= TWIN_MIN_LETTERS and la != own:
                owner.setdefault(la, {})[id(c)] = c
    for c in chars:
        if id(c) in members:
            continue
        os_ = [o for o in owner.get(letters(c.get("name")), {}).values() if o is not c]
        if len(os_) == 1:
            canon[id(c)] = os_[0]
            members[id(c)] = [c, os_[0]]
    return canon, members


def _gender_conflict(c, x):
    """Why c cannot be another name of x because of the saved genders or a gendered title, or ""."""
    gc, gx = P._norm_gender(c.get("gender")), P._norm_gender(x.get("gender"))
    if gc in ("male", "female") and gx in ("male", "female") and gc != gx:
        return "%s is saved as %s, but %s is %s" % (c.get("name"), gc, x.get("name"), gx)
    return P.title_conflict(c.get("name"), x) or ""


def _res_target(r, c, by, idx):
    """The entry a (checked) result sends c to: the character of a rename/alias/merge, or c itself."""
    if isinstance(r, dict) and r.get("action") == "rename":
        n = r.get("merge_with") or r.get("new_name")
        o = by.get(P._key(n)) or find_other(idx, n, c)
        if o is not None and o is not c:
            return o
    return c


def _twin_clash(c, x, members, out, by, idx):
    """Why c cannot be an alias of x because an entry with the same letters as c is (or goes to) another character,
    or "". Entries in c's own same-letter group are the same name, so a fold inside the group is never a clash.
    1.4.5: a twin that folds into c itself ("Azhe" -> "A Zhe", "Wushi" -> "Wu Shi", "A Qing" -> "Aqing") is the same
    name too; before, it counted as a clash and blocked "A Zhe" -> "Murong Zhe", "Wu Shi" -> "Wu Chunhong" and
    "Aqing" -> "Murong Qing"."""
    group = members.get(id(c)) or []
    if any(t is x for t in group):
        return ""
    for t in group:
        if t is c:
            continue
        tt = _res_target(out.get(P._key(t.get("name"))), t, by, idx)
        if tt is x:
            continue
        if tt is c:                   # 1.4.5: the twin folds into c itself ("Azhe" -> "A Zhe"), so it is the same name
            continue
        if tt is t:
            return "%s has the same letters and is a separate character" % t.get("name")
        return "%s has the same letters and goes to %s" % (t.get("name"), tt.get("name"))
    return ""


_ALIAS_TARGET_RX = re.compile(
    r"(?:\b(?:alias|nick-?name|pet\s+name|short(?:ened)?\s+(?:name|form)|another\s+name|other\s+name|title\s+form|"
    r"form\s+of\s+address|courtesy\s+name|childhood\s+name|milk\s+name|diminutive|way\s+of\s+addressing)\s+"
    r"(?:of|for|used\s+for)|\bshort\s+for|\bsame\s+(?:person|character)\s+as|\b(?:also\s+called|also\s+known\s+as|a\.?k\.?a\.?))"
    r"\s+(?:the\s+)?([A-Z][\w'\u2019-]*(?:\s+[A-Z][\w'\u2019-]*){0,3})", re.I)
_ALIAS_OWNER_RX = re.compile(
    r"([A-Z][\w-]*(?:\s+[A-Z][\w-]*){0,3})\s*['\u2019]s?\s+(?:alias|nick-?name|pet\s+name|short\s+name|title|"
    r"another\s+name|other\s+name|courtesy\s+name|form\s+of\s+address)\b")


def note_alias_target(c, idx):
    """The existing character (not c) that c's notes call it another name of ("alias of X", "nickname for X", "short for
    X", "also called X", "X's nickname"), or None."""
    t = str(c.get("notes") or "")
    if not t:
        return None
    cands = [m.group(1) for m in _ALIAS_TARGET_RX.finditer(t)] + [m.group(1) for m in _ALIAS_OWNER_RX.finditer(t)]
    for cand in cands:
        ws = cand.split()
        for n in range(len(ws), 0, -1):            # "alias of Helian Rongjiu When ..." -> try the shorter forms too
            name = " ".join(ws[:n]).strip(" ,.;:'\u2019-")
            if len(letters(name)) < 2:
                continue
            o = find_other(idx, name, c)
            if o is not None and o is not c and P.says_alias_of(t, [name]):
                return o
    return None


def resolve_all(st, chars):
    """The review results as they should be shown and applied now: the saved results with the rename check (1.4.1),
    plus the 1.4.4 program checks. Returns {key: result} for entries that are in the glossary (results whose entry was
    edited since the review are left out). Results made by the program here have "by_code"; twins have "twin_synth"."""
    chars = [c for c in chars or [] if isinstance(c, dict) and str(c.get("name") or "").strip()]
    by = {P._key(c.get("name")): c for c in chars}
    idx = name_index(chars)
    canon, members = twin_groups(chars)
    out = {}
    for k, r in ((st or {}).get("reviewed") or {}).items():
        c = by.get(k)
        if c is not None and isinstance(r, dict) and r.get("snapshot") == _snap(c):
            out[k] = check_rename(r, c, idx)
    # a spelling fix to an existing entry folds into it: remember which one (the guards below need it)
    for k, r in list(out.items()):
        if r.get("action") == "rename" and r.get("kind") == "spacing" and not r.get("merge_with"):
            o = find_other(idx, r.get("new_name"), by[k])
            if o is not None:
                out[k] = dict(r, merge_with=o.get("name"))
    # 2. "remove" of a title form whose notes say it is another name of a character in the glossary: add as alias
    for k, r in list(out.items()):
        if r.get("action") != "remove":
            continue
        c = by[k]
        x = note_alias_target(c, idx)
        if x is None:
            continue
        why = _gender_conflict(c, x) or _twin_clash(c, x, members, out, by, idx)
        if why:
            out[k] = dict(r, alias_blocked=why, reason=(str(r.get("reason") or "") + " (The notes call it another name "
                          "of %s, but %s, so it is not added as an alias.)" % (x.get("name"), why))[:400])
            continue
        out[k] = {"action": "rename", "new_name": x.get("name"), "gender": "", "pronouns": "", "kind": "alias",
                  "as_alias": True, "merge_with": x.get("name"), "by_code": True, "was_remove": True,
                  "name": r.get("name") or c.get("name"), "snapshot": r.get("snapshot"),
                  "reason": ("The notes say this is another name of %s, so it is kept as an alias instead of removed "
                             "(decided by the program; it was: %s)" % (x.get("name"), r.get("reason") or "remove"))[:400]}
    # 1. same-letter twins: the less used spelling folds into the main one
    for c in chars:
        top = canon.get(id(c))
        if top is None or not c.get("auto"):
            continue
        k = P._key(c.get("name"))
        r = out.get(k)
        if r is not None and r.get("action") not in ("keep", "skipped"):
            continue                    # a stronger suggestion (remove, gender, another rename) stays
        rt = out.get(P._key(top.get("name")))
        if rt is not None and rt.get("action") == "remove":
            continue                    # the main spelling itself is not a name
        why = _gender_conflict(c, top)
        if not why and (is_relative_of(c.get("notes"), top.get("name")) or is_relative_of(top.get("notes"), c.get("name"))):
            why = "the notes say they are relatives"
        same = letters(c.get("name")) == letters(top.get("name"))
        what = ("the same letters as %s (only spaces, hyphens or capitals differ)" % top.get("name") if same else
                "spelled like %s, an alias of %s" % (next((a for a in _forms(top) if letters(a) == letters(c.get("name"))),
                                                          top.get("name")), top.get("name")))
        res = {"action": "rename", "new_name": top.get("name"), "gender": "", "pronouns": "",
               "kind": "merge" if why else "alias", "merge_with": top.get("name"), "twin": True, "twin_synth": True,
               "by_code": True, "name": c.get("name"), "snapshot": _snap(c)}
        if why:
            res["guard"] = why
            res["reason"] = ("Program: %s, but %s. Merge only if they are the same person." % (what, why))[:400]
        else:
            res["as_alias"] = True
            res["reason"] = ("Program: %s, seen %d times there and %d times here. The row becomes an alias of %s." % (
                what, _seen_n(top), _seen_n(c), top.get("name")))[:400]
        out[k] = res
    # 3. "add as alias" needs matching genders and no same-letter twin that is someone else
    for k, r in list(out.items()):
        if r.get("action") != "rename" or r.get("twin_synth") or r.get("kind") not in ("alias", "spacing"):
            continue
        c = by[k]
        x = by.get(P._key(r.get("merge_with") or r.get("new_name"))) or find_other(idx, r.get("merge_with") or r.get("new_name"), c)
        if x is None or x is c:
            continue
        why = _gender_conflict(c, x) or _twin_clash(c, x, members, out, by, idx)
        if why:
            out[k] = dict(r, kind="merge", merge_with=x.get("name"), gender="", pronouns="", guard=why,
                          reason=("Not added as an alias by the program: %s. %s" % (why, r.get("reason") or ""))[:400])
    return out


# ---------------------------------------------------------------- 1.4.4: Audit aliases (second pass, code only)
# After a big Apply, a wrong alias hides inside a character's row. The audit reads the chapters once (no model) and
# flags an alias when the book shows it as another person: named together with the character in the same sentence
# with an action or speech between them ("X looked at Y", "X and Y", "'Y,' X said") in 2+ sentences, or the alias's
# own pronoun count clearly shows the other gender. "Split out" moves it back to its own row (with a backup).
AUDIT_WINDOW = 120
AUDIT_MIN_SENTENCES = 2
_AUDIT_WORD = re.compile(r"(?<![A-Za-z'\u2019])[A-Za-z][A-Za-z'\u2019]*")
_AUDIT_BREAK = re.compile(r"[.!?](?![\"'\u201d\u2019])|\n")
_AUDIT_APPOS = re.compile(r"^[\s,(\[\-\u2014\u2013]*(?:also\s+called|also\s+known\s+as|known\s+as|called|named|nicknamed|"
                          r"a\.?k\.?a\.?|or|alias|that\s+is|i\.e\.)?[\s,)\]\-\u2014\u2013:]*$", re.I)
_AUDIT_ACT = re.compile(r"\b(?:and|with|to|at|toward|towards|said|says|asked|told|tells|looked|looks|glanced|stared|"
                        r"smiled|nodded|called|shouted|yelled|replied|answered|whispered|turned|walked|ran|hit|slapped|"
                        r"grabbed|pulled|pushed|hugged|kissed|followed|helped|handed|gave|saw|watched|met|married|beside|"
                        r"behind|against|scolded|thanked|greeted|than|while|for|from|patted|held|took|let|brought)\b", re.I)
_AUDIT_QUOTE = re.compile("[\"\u201c\u201d]")
_AUDIT = {"running": False}


# 1.4.5: Audit aliases fixes (mum's 1.4.4 log B_GGI_20261217-211140: 14 aliases flagged, all 14 real aliases).
#  1. "named together": a sentence where the character is named in the narration and the alias is spoken in the dialogue
#     right beside it (Murong Lingran looked at Helian Rongjiu, "Ninth Young Master, you said..."; slapped Murong Xue,
#     "Axue, ...") was counted as two people, because the quote mark between them counted as speech. Now both mentions
#     must be in the narration outside the quotes; a mention inside quoted dialogue (often direct address) never counts.
#  2. The matcher only checked that the next character is not a letter, so a short alias matched inside a longer name:
#     "Murong" in "Murong Qing" / "Murong Zhe", "Mu" in "Mu Shi" / "Xiu Mu" / "the Mu family", "Ling Ran" in "Murong
#     Ling Ran". A match now has to be the whole name: not right after or before another capitalised name word, and not
#     overlapping a longer known glossary name.
#  3. The gender check used the same loose matches, so "Ling Ran" (inside "Murong Ling Ran", with a stray MT "him") and
#     "Chunling Township" (inside "Chunling Township Lord") were called male. It now counts only whole-name mentions
#     in the narration, and needs a clearer margin before it calls an alias the other gender.
_AUDIT_GROUP = frozenset("family clan mansion household house manor residence estate tribe sect dynasty palace compound "
                         "village line".split())
_AUDIT_NAMEWORD = re.compile(r"[A-Z][A-Za-z'\u2019\-]*")
_AUDIT_NOT_NAME = set(_FUNC) | {"chapter", "god", "heaven", "earth", "miss", "mr", "mrs", "ms"}
AUDIT_GENDER_MIN = 4          # 1.4.5: at least this many signs of the other gender (was 3, via _clear_gender)


def _audit_nameword(w):
    """True when a neighbouring capitalised word looks like part of a name or title ("Qing", "Lord", "Xiu"), not an
    ordinary English word ("Then", "Seeing", "The")."""
    w = w.strip("'\u2019-").lower()
    if not w or w in _AUDIT_NOT_NAME or w in _W.TITLE_WORDS and w not in ("lord", "master", "lady", "young"):
        return False
    return w not in _W.COMMON_EN


def _audit_standalone(para, s, e, f, longer=None):
    """True when para[s:e] (the form f) is a whole name there, not part of a longer capitalised name or title phrase.
    longer: optional list of known longer glossary names (any spelling) to reject overlaps with."""
    own = {w.lower() for w in re.findall(r"[A-Za-z'\u2019\-]+", f)}
    # followed by a capitalised name word: "Murong Qing", "Chunling Township Lord"
    m = re.match(r"[ \u00a0]+(\S+)", para[e:])
    if m:
        w = m.group(1).strip(",.!?;:\"'\u201c\u201d\u2018\u2019()")
        # any capitalised word right after (also "Murong He", "Murong Broadband": names translated oddly)
        if _AUDIT_NAMEWORD.fullmatch(w) and w.lower() not in own and w.lower() not in ("i",):
            return False
    # followed by a group word: "the Mu family", "Murong Clan"
    m = re.match(r"[ \u00a0]+([A-Za-z]+)", para[e:])
    if m and m.group(1).lower() in _AUDIT_GROUP and m.group(1).lower() not in own:
        return False
    # preceded by a capitalised name word: "Xiu Mu", "Murong Ling Ran"
    m = re.search(r"(\S+)[ \u00a0]+$", para[:s])
    if m:
        w = m.group(1).strip(",.!?;:\"'\u201c\u201d\u2018\u2019()")
        if _AUDIT_NAMEWORD.fullmatch(w) and w.lower() not in own and _audit_nameword(w):
            return False
    # inside a longer known glossary name
    for k in longer or []:
        if len(k) <= e - s or letters(k) == letters(f):
            continue
        a = max(0, s - len(k))
        pos = para.find(k, a, e + len(k))
        while pos != -1:
            ke = pos + len(k)
            if pos <= s and ke >= e and (pos < s or ke > e) and not (ke < len(para) and para[ke].isalpha()) \
                    and not (pos > 0 and para[pos - 1].isalpha()):
                return False
            pos = para.find(k, pos + 1, e + len(k))
    return True


def _audit_known_names(gl):
    """Every name, target and alias in the glossary (for the overlap check)."""
    out = set()
    for c in (gl or {}).get("characters", []) or []:
        if isinstance(c, dict):
            for x in _forms(c):
                x = str(x).strip()
                if len(x) >= 2:
                    out.add(x)
    return sorted(out, key=len, reverse=True)


def _audit_longer_index(names):
    idx = {}
    for k in names:
        m = _AUDIT_WORD.match(k)
        if m:
            idx.setdefault(m.group(0), []).append(k)
    return idx


def _audit_longer_for(para, s, idx):
    """Known names that could cover position s: those starting with a word found shortly before s."""
    out = []
    for m in _AUDIT_WORD.finditer(para, max(0, s - 60), s + 1):
        out += idx.get(m.group(0), [])
    return out


def _audit_in_quote(nq, para, s):
    return nq[s] == " " and not para[s].isspace()


def _audit_clear_gender(v):
    """1.4.5: male / female only when the standalone narration count clearly shows it."""
    m, f = int(v.get("male", 0) or 0), int(v.get("female", 0) or 0)
    if m >= AUDIT_GENDER_MIN and m >= 4 * f:
        return "male"
    if f >= AUDIT_GENDER_MIN and f >= 4 * m:
        return "female"
    return None


class _M(object):
    """A small stand-in for a regex match (for _vote)."""
    __slots__ = ("s", "e", "t")

    def __init__(self, s, e, t):
        self.s, self.e, self.t = s, e, t

    def start(self):
        return self.s

    def end(self):
        return self.e

    def group(self, _n=0):
        return self.t


def audit_aliases(slug):
    """Flag aliases that look like a different person. Pure code, one pass over the chapters."""
    if _AUDIT["running"]:
        raise RuntimeError("the alias audit is already running")
    _AUDIT["running"] = True
    t0 = time.time()
    try:
        gl = P.load_glossary(slug)
        longer_idx = _audit_longer_index(_audit_known_names(gl))      # 1.4.5
        chars = [c for c in gl.get("characters", []) if isinstance(c, dict) and str(c.get("name") or "").strip()
                 and isinstance(c.get("aliases"), list) and c.get("aliases")]
        forms = {}            # form as written -> [(character index, "main" | "alias")]
        for i, c in enumerate(chars):
            mains = [x for x in [c.get("name"), c.get("target")] if str(x or "").strip()]
            als = P.alias_list(c.get("aliases") or [], c.get("name"))
            mk = {P._key(x) for x in mains}
            for f in mains:
                forms.setdefault(str(f).strip(), []).append((i, "main"))
            for a in als:
                if P._key(a) not in mk and len(letters(a)) >= 2:
                    forms.setdefault(a, []).append((i, "alias"))
        first = {}
        for f in forms:
            m = _AUDIT_WORD.match(f)
            if m:
                first.setdefault(m.group(0), []).append(f)
        for v in first.values():
            v.sort(key=len, reverse=True)
        total = _chapter_count(slug) if chars else 0
        pairs = {}            # (character index, alias key) -> {"sent": set, "chs": set, "ex": [...]}
        votes = {}            # alias form -> {"male", "female", "ex": {"male": [], "female": []}}
        alias_forms = {f for f, lst in forms.items() if any(r == "alias" for _, r in lst)}
        for n in range(1, total + 1):
            t = _chapter_text(slug, n)
            if not t:
                continue
            for pi, para in enumerate(t.split("\n")):
                if len(para) < 3:
                    continue
                hits, last = [], -1
                for m in _AUDIT_WORD.finditer(para):
                    if m.start() < last:
                        continue
                    cands = first.get(m.group(0))
                    if not cands:
                        continue
                    for f in cands:
                        e = m.start() + len(f)
                        if para.startswith(f, m.start()) and not (e < len(para) and para[e].isalpha()):
                            # 1.4.5: only a whole-name mention counts (not "Murong" in "Murong Qing")
                            if _audit_standalone(para, m.start(), e, f,
                                                 _audit_longer_for(para, m.start(), longer_idx)):
                                hits.append((m.start(), e, f))
                            last = e
                            break
                if not hits:
                    continue
                nq = None
                for s, e, f in hits:
                    if f not in alias_forms:
                        continue
                    v = votes.setdefault(f, {"male": 0, "female": 0, "ex": {"male": [], "female": []}})
                    if v["male"] + v["female"] >= EV_MAX_VOTES:
                        continue
                    if nq is None:
                        nq = _mask_quotes(para)
                    if _audit_in_quote(nq, para, s):
                        continue          # 1.4.5: pronouns near a name inside dialogue belong to the speaker
                    own = set(re.findall(r"[A-Za-z]+", f))
                    g = _vote(para, nq, _M(s, e, para[s:e]), own)
                    if g:
                        v[g] += 1
                        if len(v["ex"][g]) < 2:
                            v["ex"][g].append((n, _excerpt(para, _M(s, e, para[s:e]))))
                if len(hits) < 2:
                    continue
                for i in range(len(hits)):
                    si, ei, fi = hits[i]
                    for j in range(i + 1, len(hits)):
                        sj, ej, fj = hits[j]
                        if sj - ei > AUDIT_WINDOW:
                            break
                        if P._key(fi) == P._key(fj):
                            continue
                        between = para[ei:sj]
                        if _AUDIT_BREAK.search(between) or _AUDIT_APPOS.match(between):
                            continue
                        if not (_AUDIT_ACT.search(between) or _AUDIT_QUOTE.search(between)):
                            continue
                        # 1.4.5: both mentions must be narration outside quotes (an alias spoken in dialogue next to the
                        # character named in the narration is usually that character being addressed)
                        if nq is None:
                            nq = _mask_quotes(para)
                        if _audit_in_quote(nq, para, si) or _audit_in_quote(nq, para, sj):
                            continue
                        if '"' in between or "“" in between or "”" in between:
                            continue
                        for ci, ri in forms[fi]:
                            for cj, rj in forms[fj]:
                                if ci != cj or ri == rj:
                                    continue
                                af = fi if ri == "alias" else fj
                                p = pairs.setdefault((ci, P._key(af)), {"alias": af, "sent": set(), "chs": set(), "ex": []})
                                cut = max(para.rfind(". ", 0, si), para.rfind("! ", 0, si), para.rfind("? ", 0, si))
                                key = (n, pi, cut)
                                if key not in p["sent"]:
                                    p["sent"].add(key)
                                    p["chs"].add(n)
                                    if len(p["ex"]) < 2:
                                        a = max(0, si - 60)
                                        b = min(len(para), ej + 60)
                                        p["ex"].append((n, ("..." if a else "") + para[a:b].strip() + ("..." if b < len(para) else "")))
        items = {}
        for (ci, ak), p in pairs.items():
            if len(p["sent"]) < AUDIT_MIN_SENTENCES:
                continue
            c = chars[ci]
            it = items.setdefault((ci, ak), {"main": c.get("name"), "alias": p["alias"], "reasons": [], "excerpts": [],
                                            "main_gender": P._norm_gender(c.get("gender")) or "unknown"})
            it["together"] = len(p["sent"])
            it["together_chapters"] = len(p["chs"])
            it["reasons"].append("named together with %s in %d sentence(s) in %d chapter(s), as two people" % (
                c.get("name"), len(p["sent"]), len(p["chs"])))
            it["excerpts"] += [{"ch": ch, "q": q} for ch, q in p["ex"]]
        for ci, c in enumerate(chars):
            g = P._norm_gender(c.get("gender"))
            if g not in ("male", "female"):
                continue
            for a in P.alias_list(c.get("aliases") or [], c.get("name")):
                v = votes.get(a)
                if not v:
                    continue
                clear = _audit_clear_gender(v)       # 1.4.5
                if not clear or clear == g:
                    continue
                it = items.setdefault((ci, P._key(a)), {"main": c.get("name"), "alias": a, "reasons": [], "excerpts": [],
                                                       "main_gender": g})
                it["reasons"].append("the text calls %s %s (%d %s, %d %s sign(s)), but %s is %s" % (
                    a, clear, v[clear], clear, v[g], g, c.get("name"), g))
                it["gender_clash"] = True
                it["excerpts"] += [{"ch": ch, "q": q} for ch, q in v["ex"][clear][:1]]
        for (ci, ak), it in items.items():
            v = votes.get(it["alias"]) or {}
            it["detected_gender"] = _audit_clear_gender(v) or "" if v else ""
            it["m"], it["f"] = int(v.get("male", 0) or 0), int(v.get("female", 0) or 0)
            it["reason"] = "; ".join(it["reasons"])
            it["excerpts"] = it["excerpts"][:3]
        out = sorted(items.values(), key=lambda x: (str(x["main"]).lower(), str(x["alias"]).lower()))
        return {"items": out, "characters_checked": len(chars), "aliases_checked": len(alias_forms), "chapters": total,
                "sec": round(time.time() - t0, 1)}
    finally:
        _AUDIT["running"] = False


def _drop_also_called(notes, alias):
    """Remove alias from an "also called a, b, c" part of the notes (written there by add_aliases)."""
    def fix(m):
        keep = [x.strip() for x in m.group(2).split(",") if x.strip() and P._key(x) != P._key(alias)]
        return (m.group(1) + ", ".join(keep)) if keep else ""
    t = re.sub(r"(also called )([^;.]*)", fix, str(notes or ""), flags=re.I)
    return re.sub(r"\s*;\s*(?=;|$)", "", t).strip(" ;")


def _alias_saved_meta(slug, alias):
    """1.4.5: seen / first_ch of the alias's own row as saved in a glossary backup, before it was merged into another
    character (rows made by an earlier Split out are skipped). None when no backup has it."""
    bdir = P.pdir(slug) / "glossary_backups"
    if not bdir.is_dir():
        return None
    best = None
    for f in sorted(bdir.glob("glossary-*.json")):
        try:
            g = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for c in g.get("characters", []) or []:
            if not isinstance(c, dict) or P._key(c.get("name")) != P._key(alias):
                continue
            if "Split out of" in str(c.get("notes") or ""):
                continue
            try:
                seen = int(c.get("seen") or 0)
            except (TypeError, ValueError):
                seen = 0
            if seen > 0 and (best is None or seen > best["seen"]):
                best = {"seen": seen, "first_ch": c.get("first_ch")}
    return best


def _alias_count_meta(slug, alias, gl):
    """1.4.5: seen (whole-name mentions) and first chapter of an alias in the book's chapters, or None when the
    chapters are not there."""
    total = len((P.load_project(slug) or {}).get("chapters", []) or [])
    if not total:
        return None
    idx = _audit_longer_index([k for k in _audit_known_names(gl) if k != alias])
    rx = re.compile(r"(?<![A-Za-z'’])" + re.escape(alias))
    seen, first, found = 0, None, False
    for n in range(1, total + 1):
        t = P.read_text(P.src_path(slug, n)) or P.read_text(P.pol_path(slug, n)) or ""
        if t:
            found = True
        if not t or alias not in t:
            continue
        for m in rx.finditer(t):
            e = m.start() + len(alias)
            if e < len(t) and t[e].isalpha():
                continue
            para_a = t.rfind("\n", 0, m.start()) + 1
            para_b = t.find("\n", e)
            para = t[para_a:para_b if para_b != -1 else len(t)]
            s = m.start() - para_a
            if not _audit_standalone(para, s, s + len(alias), alias, _audit_longer_for(para, s, idx)):
                continue
            seen += 1
            if first is None:
                first = n
    if not found:
        return None
    return {"seen": max(seen, 1), "first_ch": first}


def split_aliases(slug, items):
    """Split ticked aliases out of their character into their own rows. glossary.json is backed up first.
    items: [{"main": name, "alias": alias, "gender": "male" | "female" | ""}]."""
    want = []
    for it in items or []:
        if isinstance(it, dict) and str(it.get("main") or "").strip() and str(it.get("alias") or "").strip():
            want.append((str(it["main"]).strip(), str(it["alias"]).strip(), str(it.get("gender") or "").strip().lower()))
    if not want:
        raise ValueError("nothing ticked")
    with P._LOCK:
        if P.JOB.get("running") and P.JOB.get("slug") == slug:
            raise RuntimeError("a polish job is running on this book; stop it before splitting aliases")
        if REVIEW.get("running") and REVIEW.get("slug") == slug:
            raise RuntimeError("the glossary review is running on this book; stop it before splitting aliases")
        backup = P.backup_glossary(slug)
        gl = P.load_glossary(slug)
        chars = gl.setdefault("characters", [])
        by = {P._key(c.get("name")): c for c in chars if isinstance(c, dict)}
        done, missing = [], []
        for main, alias, g in want:
            c = by.get(P._key(main))
            als = P.alias_list((c or {}).get("aliases") or [], (c or {}).get("name"))
            keep = [a for a in als if P._key(a) != P._key(alias)]
            if c is None or len(keep) == len(als):
                missing.append("%s (%s)" % (alias, main))
                continue
            c["aliases"] = keep
            c["notes"] = _drop_also_called(c.get("notes"), alias)
            c["auto"] = False
            done.append({"alias": alias, "main": c.get("name")})
            if P._key(alias) in by:
                continue                      # a row with that name exists already: only the alias is removed
            g = g if g in ("male", "female") else "unknown"
            new = {"name": alias, "gender": g, "pronouns": P.GT_DEFAULT_PRONOUNS.get(g, ""), "auto": False,
                   "notes": "Split out of %s's aliases by Audit aliases (a different person)." % c.get("name")}
            # 1.4.5: the alias's own seen / first chapter (before: seen 1 and the main character's first chapter)
            meta = _alias_saved_meta(slug, alias) or _alias_count_meta(slug, alias, gl)
            new["seen"] = meta["seen"] if meta else 1
            if meta and meta.get("first_ch"):
                new["first_ch"] = meta["first_ch"]
            elif c.get("first_ch"):
                new["first_ch"] = c["first_ch"]
            chars.append(new)
            by[P._key(alias)] = new
        gl = P.save_glossary(slug, gl)
    _log("audit aliases: split %d out (%s); backup %s" % (len(done), slug, backup))
    return {"split": len(done), "done": done, "missing": missing, "backup": backup, "glossary": gl}


# ---------------------------------------------------------------- 1.3.7: review models and automatic download
# The review works best with a thinking model. When Ollama has none, the default review model is downloaded through
# Ollama's own API (POST /api/pull, streamed progress), so mum's PC gets one without using the command line.

REVIEW_DEFAULT_MODEL = "qwen3:8b"
OLLAMA_DOWNLOAD = "https://ollama.com/download"

PULL = {"running": False, "model": "", "status": "", "done": 0, "total": 0, "error": "", "cancelled": False,
        "finished": False, "started": None}
_PULL_CANCEL = threading.Event()
_PULL_RESP = {"r": None}
_PULL_LOCK = threading.Lock()
_SIZE_CACHE = {}


def _url_for(slug):
    proj = P.load_project(slug) if slug else None
    s = (proj or {}).get("settings") or {}
    return (str(s.get("ollama_url") or "").strip() or P.default_settings().get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")


def _tags(url, timeout=4):
    """Installed models from /api/tags: list of dicts, or None when Ollama does not answer."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/api/tags", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8-sig", "replace"))
        return [m for m in (data.get("models") or []) if isinstance(m, dict)]
    except Exception:
        return None


def find_ollama_exe():
    """Same places as the launcher (updater.find_ollama_exe)."""
    cands = []
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(Path(la) / "Programs" / "Ollama" / "ollama.exe")
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(env):
            cands.append(Path(os.environ[env]) / "Ollama" / "ollama.exe")
    w = shutil.which("ollama")
    if w:
        cands.append(Path(w))
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            pass
    return None


def _is_local(url):
    host = urllib.parse.urlparse(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def start_ollama(slug=None):
    url = _url_for(slug)
    if _tags(url) is not None:
        return {"started": False, "running": True}
    if not _is_local(url):
        raise RuntimeError("Ollama is on another computer (%s); start it there." % url)
    exe = find_ollama_exe()
    if not exe:
        raise RuntimeError("Ollama is not installed on this PC.")
    app_exe = exe.with_name("ollama app.exe")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    if app_exe.is_file():
        subprocess.Popen([str(app_exe)], cwd=str(exe.parent), creationflags=flags, close_fds=True)
    else:
        subprocess.Popen([str(exe), "serve"], cwd=str(exe.parent), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        time.sleep(0.5)
        if _tags(url) is not None:
            return {"started": True, "running": True}
    return {"started": True, "running": False}


def _norm_model(n):
    n = str(n or "").strip().lower()
    return n if ":" in n.rsplit("/", 1)[-1] else n + ":latest"


def _is_thinking(url, m):
    caps = m.get("capabilities")
    if isinstance(caps, list):
        return "thinking" in [str(c).lower() for c in caps]
    name = str(m.get("name") or m.get("model") or "")
    return P.thinking_mode(url, name) is not None


def model_size(name, timeout=8):
    """Download size in bytes from the registry manifest (Ollama library or hf.co); None if unknown."""
    if name in _SIZE_CACHE:
        return _SIZE_CACHE[name]
    try:
        last = name.rsplit("/", 1)[-1]
        repo, tag = name.rsplit(":", 1) if ":" in last else (name, "latest")
        parts = repo.split("/")
        if len(parts) == 1:
            host, path = "registry.ollama.ai", "library/" + parts[0]
        elif len(parts) == 2:
            host, path = "registry.ollama.ai", repo
        else:
            host, path = parts[0], "/".join(parts[1:])
        req = urllib.request.Request("https://%s/v2/%s/manifests/%s" % (host, path, tag),
                                     headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read(2 * 1024 * 1024).decode("utf-8"))
        total = sum(int(l.get("size", 0)) for l in data.get("layers", [])) + int((data.get("config") or {}).get("size", 0))
        _SIZE_CACHE[name] = total or None
    except Exception:
        return None
    return _SIZE_CACHE[name]


def models_status(slug):
    url = _url_for(slug)
    tags = _tags(url)
    out = {"ollama_url": url, "default_model": REVIEW_DEFAULT_MODEL, "download_url": OLLAMA_DOWNLOAD,
           "pull": dict(PULL), "local": _is_local(url)}
    if tags is None:
        installed = find_ollama_exe() is not None if _is_local(url) else True
        out.update({"ollama": "not_running" if installed else "not_installed", "models": [], "has_thinking": False,
                    "default_installed": False})
        return out
    models = []
    for m in tags:
        name = str(m.get("name") or m.get("model") or "")
        if not name:
            continue
        models.append({"name": name, "size": m.get("size", 0), "thinking": bool(_is_thinking(url, m)),
                       "params": (m.get("details") or {}).get("parameter_size", "")})
    models.sort(key=lambda x: (not x["thinking"], x["name"].lower()))
    names = {_norm_model(x["name"]) for x in models}
    out.update({"ollama": "running", "models": models, "has_thinking": any(x["thinking"] for x in models),
                "default_installed": _norm_model(REVIEW_DEFAULT_MODEL) in names})
    if not out["has_thinking"] and not PULL["running"]:
        out["default_size"] = model_size(REVIEW_DEFAULT_MODEL)
    return out


def _pull_worker(url, model):
    body = json.dumps({"model": model, "name": model, "stream": True}).encode("utf-8")
    layers = {}
    attempts = 0
    try:
        while True:
            req = urllib.request.Request(url + "/api/pull", data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    _PULL_RESP["r"] = r
                    for raw in r:
                        if _PULL_CANCEL.is_set():
                            return
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            msg = json.loads(raw.decode("utf-8"))
                        except ValueError:
                            continue
                        if msg.get("error"):
                            PULL["error"] = str(msg["error"])
                            return
                        if msg.get("digest") and msg.get("total"):
                            layers[msg["digest"]] = (int(msg["total"]), int(msg.get("completed", 0)))
                        status = str(msg.get("status", ""))
                        PULL.update({"status": status[:80], "done": sum(c for _, c in layers.values()),
                                     "total": sum(t for t, _ in layers.values())})
                        if status == "success":
                            PULL.update({"finished": True, "status": "success"})
                            return
                if _PULL_CANCEL.is_set():
                    return
                raise OSError("the download stopped early")
            except Exception as e:
                if _PULL_CANCEL.is_set():
                    return
                attempts += 1
                if attempts >= 4:
                    PULL["error"] = "download failed: %s" % e
                    return
                PULL["status"] = "connection problem - trying again (%d/3)" % attempts
                time.sleep(3)
    finally:
        _PULL_RESP["r"] = None
        if _PULL_CANCEL.is_set():
            PULL.update({"cancelled": True, "status": "cancelled"})
        PULL["running"] = False


def pull_start(slug, model=None):
    model = (model or REVIEW_DEFAULT_MODEL).strip()
    url = _url_for(slug)
    with _PULL_LOCK:
        if PULL["running"]:
            return dict(PULL)
        if _tags(url) is None:
            raise RuntimeError("Ollama is not running at %s." % url)
        _PULL_CANCEL.clear()
        PULL.update({"running": True, "model": model, "status": "starting", "done": 0, "total": model_size(model) or 0,
                     "error": "", "cancelled": False, "finished": False, "started": time.strftime("%Y-%m-%d %H:%M:%S")})
        threading.Thread(target=_pull_worker, args=(url, model), name="review-model-pull", daemon=True).start()
    return dict(PULL)


def pull_cancel():
    if PULL["running"]:
        _PULL_CANCEL.set()
        r = _PULL_RESP.get("r")
        try:
            if r is not None:
                r.close()
        except Exception:
            pass
    return dict(PULL)


def pull_status():
    return dict(PULL)
