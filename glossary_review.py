"""Review glossary (1.3.6): a model checks every automatic character entry of a book's glossary, one entry per call,
and proposes keep / rename / remove / fix_gender with a one-line reason. Nothing changes until the user ticks proposals
and presses Apply; glossary.json is backed up first.

Runs as a background thread like the polish job (only one of the two at a time). Results are saved after every few
entries in projects/<slug>/glossary_review.json, so Stop, a restart of the app or a crash loses almost nothing and Start
resumes where it stopped. An entry is reviewed again only when its name, gender, pronouns or notes changed since.
"""
import json
import os
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from pathlib import Path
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
    # 1.3.7: a refusal or garbled reply twice: the entry is marked "skipped" and left unchanged (not retried on resume)
    return {"action": "skipped", "new_name": "", "gender": "", "pronouns": "", "reason": err}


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
        props, reviewed_now, skipped_now = [], 0, 0
        for k, r in st.get("reviewed", {}).items():
            c = by.get(k)
            if c and r.get("snapshot") == _snap(c):
                if c.get("auto"):
                    reviewed_now += 1
                if r.get("action") == "skipped":
                    skipped_now += 1
                elif r.get("action") != "keep" and k not in applied:
                    props.append(dict(r, key=k, first_ch=c.get("first_ch"), seen=c.get("seen"),
                                      cur_gender=c.get("gender", ""), cur_pronouns=c.get("pronouns", "")))
        props.sort(key=lambda p: (int(p.get("first_ch") or 0), p.get("name", "").lower()))
        out.update({"proposals": props, "auto_total": len(autos), "reviewed_total": reviewed_now,
                    "skipped_total": skipped_now, "saved_model": st.get("model", ""), "updated": st.get("updated")})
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
