"""Review glossary (1.3.6): a model checks every automatic character entry of a book's glossary, one entry per call,
and proposes keep / rename / remove / fix_gender with a one-line reason. Nothing changes until the user ticks proposals
and presses Apply; glossary.json is backed up first.

Runs as a background thread like the polish job (only one of the two at a time). Results are saved after every few
entries in projects/<slug>/glossary_review.json, so Stop, a restart of the app or a crash loses almost nothing and Start
resumes where it stopped. An entry is reviewed again only when its name, gender, pronouns or notes changed since.
"""
import threading
import time

import polisher as P

REVIEW_DEFAULTS = {
    "system": (
        "You check ONE entry of a character glossary that was built automatically while a translated (mostly Chinese) "
        "web novel was being polished. The glossary may only contain NAMED characters: people, or animals and beings with "
        "a personal name. The automatic extraction often added things that are not names.\n"
        "Choose exactly one action:\n"
        "- keep: a real personal name, or a title/kinship word together with a personal name (\"Mrs. Gao\", "
        "\"Uncle Zhuang\", \"Sister-in-law Tian\", \"Lin Lingran\"), and the gender is right or unknown.\n"
        "- rename: a real named character, but the entry is written wrongly (typo, wrong word order, extra words around "
        "the name, a broken translation of the name). Give the correct name in new_name, as the novel writes it.\n"
        "- remove: NOT a named character: a label (\"Woman A\", \"Guest B\", \"Thug 2\"), a title or role on its own "
        "(\"Her Majesty\", \"Teacher\", \"Third Brother\", \"the old man\"), a description (\"golden monkey\"), a group, "
        "place, building, sect, item, skill, plant or time period, or a word that is ordinary English (\"Life\", "
        "\"House\", \"Water\").\n"
        "- fix_gender: a real named character whose gender or pronouns are wrong according to the notes and the text. "
        "Give gender (male, female, nonbinary or unknown) and pronouns (he/him, she/her, they/them).\n"
        "Think it through carefully, using the name, the notes and the text excerpt. When it is a real name and you are "
        "not sure, choose keep. Answer with ONLY a JSON object: "
        "{\"action\": \"keep|rename|remove|fix_gender\", \"new_name\": \"\", \"gender\": \"\", \"pronouns\": \"\", "
        "\"reason\": \"one short line\"}"
    ),
    "user": (
        "Book: {book_title}\n\nGlossary entry:\n{entry}\n\n"
        "Text from chapter {chapter}, where this entry first appeared:\n<<<\n{snippet}\n>>>"
    ),
}

ACTIONS = ("keep", "rename", "remove", "fix_gender")
SAVE_EVERY = 5

REVIEW = {"running": False, "slug": None, "state": "idle", "model": "", "think": None, "done": 0, "total": 0,
          "current": "", "message": "", "last_error": "", "started": None, "finished": None, "eta_sec": None}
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


def _normalize(obj, c):
    if not isinstance(obj, dict):
        return None
    act = str(obj.get("action") or "").strip().lower().replace("-", "_").replace(" ", "_")
    act = {"delete": "remove", "fix": "fix_gender", "gender": "fix_gender", "fixgender": "fix_gender"}.get(act, act)
    if act not in ACTIONS:
        return None
    new_name = str(obj.get("new_name") or "").strip()[:60]
    gender = P._norm_gender(obj.get("gender")) if str(obj.get("gender") or "").strip() else ""
    pron = P._norm_pron(obj.get("pronouns"), gender) if gender else ""
    if act == "rename" and (not new_name or P._key(new_name) == P._key(c.get("name"))):
        act = "keep" if not gender or gender == P._norm_gender(c.get("gender")) else "fix_gender"
    if act == "fix_gender" and (not gender or (gender == P._norm_gender(c.get("gender")) and pron == str(c.get("pronouns") or "").strip().lower())):
        act = "keep"
    return {"action": act, "new_name": new_name if act == "rename" else "", "gender": gender if act in ("rename", "fix_gender") else "",
            "pronouns": pron if act in ("rename", "fix_gender") else "", "reason": str(obj.get("reason") or "").strip()[:240]}


def review_one(settings, prompts, model, think, book_title, slug, c):
    user = P.fill(_text(prompts, "user"), {"book_title": book_title or "", "entry": _entry_text(c),
                                           "chapter": c.get("first_ch") or "?",
                                           "snippet": snippet(slug, c.get("first_ch"), c.get("name") or "")})
    err = ""
    for attempt in range(2):
        content, _ = P.ollama_chat(settings, _text(prompts, "system"), user, fmt="json", temperature=0.2, think=think, model=model)
        res = _normalize(P._parse_json_obj(content), c)
        if res:
            return res
        err = "unreadable answer: %s" % (content or "")[:160]
    raise ValueError(err)


def status(slug):
    st = load_state(slug) if slug else {}
    out = dict(REVIEW)
    if slug and REVIEW.get("slug") != slug:
        out.update({"running": False, "state": "idle", "done": 0, "total": 0, "current": "", "message": "", "last_error": ""})
    if slug:
        gl = P.load_glossary(slug)
        by = {P._key(c.get("name")): c for c in gl.get("characters", [])}
        autos = [c for c in gl.get("characters", []) if c.get("auto")]
        applied = set(st.get("applied", []))
        props, reviewed_now = [], 0
        for k, r in st.get("reviewed", {}).items():
            c = by.get(k)
            if c and r.get("snapshot") == _snap(c):
                if c.get("auto"):
                    reviewed_now += 1
                if r.get("action") != "keep" and k not in applied:
                    props.append(dict(r, key=k, first_ch=c.get("first_ch"), seen=c.get("seen"),
                                      cur_gender=c.get("gender", ""), cur_pronouns=c.get("pronouns", "")))
        props.sort(key=lambda p: (int(p.get("first_ch") or 0), p.get("name", "").lower()))
        out.update({"proposals": props, "auto_total": len(autos), "reviewed_total": reviewed_now,
                    "saved_model": st.get("model", ""), "updated": st.get("updated")})
    return out


def start(slug, model=None):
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
        REVIEW.update({"running": True, "slug": slug, "state": "running", "model": model, "think": None, "done": 0,
                       "total": 0, "current": "", "message": "starting", "last_error": "",
                       "started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": None, "eta_sec": None})
        _THREAD = threading.Thread(target=_worker, args=(slug, model), name="glossary-review", daemon=True)
        _THREAD.start()
    return status(slug)


def stop():
    _STOP.set()
    if REVIEW.get("running"):
        REVIEW["message"] = "stopping after the current entry"
    return dict(REVIEW)


def reset(slug):
    with P._LOCK:
        if REVIEW.get("running") and REVIEW.get("slug") == slug:
            raise RuntimeError("stop the review first")
        try:
            state_path(slug).unlink()
        except FileNotFoundError:
            pass
    return status(slug)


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
        todo = []
        for c in gl.get("characters", []):
            k = P._key(c.get("name"))
            r = st["reviewed"].get(k)
            if c.get("auto") and not (r and r.get("snapshot") == _snap(c)):
                todo.append(c)
        REVIEW.update({"total": len(todo), "message": "reviewing %d entries with %s%s" % (
            len(todo), model, {None: " (no thinking)", True: " (thinking)", "high": " (thinking: high)"}.get(think, ""))})
        t0, done, fails, since_save = time.time(), 0, 0, 0
        for c in todo:
            if _STOP.is_set():
                break
            REVIEW["current"] = c.get("name", "")
            try:
                res = review_one(settings, prompts, model, think, book_title, slug, c)
                fails = 0
            except Exception as e:
                fails += 1
                REVIEW["last_error"] = "%s: %s" % (c.get("name", ""), e)
                if fails >= 3:
                    raise RuntimeError("3 entries in a row failed; is Ollama running? last error: %s" % e)
                continue
            res.update({"name": c.get("name", ""), "snapshot": _snap(c), "model": model,
                        "at": time.strftime("%Y-%m-%d %H:%M:%S")})
            k = P._key(c.get("name"))
            st["reviewed"][k] = res
            if k in st["applied"]:
                st["applied"].remove(k)
            done += 1
            since_save += 1
            el = time.time() - t0
            REVIEW.update({"done": done, "eta_sec": int(el / done * (len(todo) - done))})
            if since_save >= SAVE_EVERY:
                st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
                P.write_json(state_path(slug), st)
                since_save = 0
        REVIEW.update({"state": "stopped" if _STOP.is_set() else "finished",
                       "message": ("stopped; Start resumes from here" if _STOP.is_set() else "done")})
    except Exception as e:
        REVIEW.update({"state": "error", "last_error": str(e), "message": "stopped by an error; Start resumes from here"})
    finally:
        st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            P.write_json(state_path(slug), st)
        except Exception as e:
            REVIEW["last_error"] = "could not save the review: %s" % e
        REVIEW.update({"running": False, "current": "", "finished": time.strftime("%Y-%m-%d %H:%M:%S"), "eta_sec": None})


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
        drop, n = set(), {"remove": 0, "rename": 0, "merged": 0, "fix_gender": 0, "skipped": 0}
        for k in keys:
            r = st["reviewed"].get(k)
            c = by.get(k)
            if not r or not c or id(c) in drop or r.get("snapshot") != _snap(c):
                n["skipped"] += 1
                continue
            act = r.get("action")
            if act == "remove":
                drop.add(id(c))
                n["remove"] += 1
            elif act == "rename":
                nk = P._key(r.get("new_name"))
                other = by.get(nk)
                if other is not None and other is not c:
                    other["seen"] = int(other.get("seen", 1) or 1) + int(c.get("seen", 1) or 1)
                    if c.get("first_ch") and (not other.get("first_ch") or int(c["first_ch"]) < int(other["first_ch"])):
                        other["first_ch"] = c["first_ch"]
                    drop.add(id(c))
                    n["merged"] += 1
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
