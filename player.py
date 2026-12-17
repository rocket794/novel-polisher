"""player.py - Audiobook player (1.4.0).

A small player for the .m4b audiobooks: /player in Novel Polisher, opened in its own window by the "Player" button or
the tray icon. Lists every project's audiobook folder plus folders she adds, shows the chapters, plays with speed,
+-30 s, previous/next chapter and volume, and remembers the position per book (player_positions.json next to the app),
continuing into the next volume.

"Listen on phone" (off by default): a second small web server on port 5074 for phones on the home network. It only
answers computers/phones on the private home network (like lan_logs) and only after the 6-digit PIN shown in the player
was typed (or the QR code with the PIN was scanned); the browser then keeps a cookie signed with a secret that changes
with every new PIN. It serves only the player page, the book list, the audio files of the library and the position.
No settings, project files or folders can be read or changed from there.
"""
import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from flask import Blueprint, Flask, abort, jsonify, redirect, render_template, request, send_file, send_from_directory, current_app

import polisher as P
import lan_logs as LAN

PHONE_PORT = 5074
COOKIE = "np_player"
bp = Blueprint("player", __name__)          # shared by the PC app and the phone server
local_bp = Blueprint("player_local", __name__)   # PC app only
_SRV = {"srv": None, "thread": None, "error": ""}
_LOCK = threading.RLock()
_FAILS = {}
_APP = {"app": None}


# ---------------------------------------------------------------- settings / positions
def _settings_path():
    return Path(P.APP_DIR) / "player_settings.json"


def load_settings():
    d = P.read_json(_settings_path(), {}) or {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("folders", [])
    d.setdefault("phone", False)
    return d


def save_settings(d):
    P.write_json(_settings_path(), d)


def _pos_path():
    return Path(P.APP_DIR) / "player_positions.json"


def load_positions():
    d = P.read_json(_pos_path(), {}) or {}
    return d if isinstance(d, dict) else {}


# ---------------------------------------------------------------- library
def _vol_sort(f, side):
    return (side.get("vol") or 0, f.name.lower())


def library():
    """Books: [{id, title, author, folder, volumes: [{file, label, seconds, chapters: [{title, start, end}]}]}]."""
    books = []
    pd = Path(P.PROJECTS_DIR)
    if pd.is_dir():
        for d in sorted(pd.iterdir()):
            ab = d / "audiobook"
            if ab.is_dir() and any(ab.glob("*.m4b")):
                proj = P.read_json(d / "project.json", {}) or {}
                books += _books_in(ab, "p-" + d.name, proj.get("title") or d.name, proj.get("author") or "")
    for folder in load_settings().get("folders", []):
        f = Path(folder)
        if f.is_dir():
            fid = "f-" + hashlib.sha1(str(f).lower().encode("utf-8")).hexdigest()[:10]
            books += _books_in(f, fid, f.name, "")
    return books


def _books_in(folder, base_id, title, author):
    groups = {}
    for f in folder.glob("*.m4b"):
        side = P.read_json(f.with_suffix(".json"), {}) or {}
        name = side.get("book") or (f.stem.split(" - Vol ")[0] if " - Vol " in f.stem else f.stem)
        groups.setdefault(name, []).append((f, side))
    out = []
    for name in sorted(groups):
        files = sorted(groups[name], key=lambda fs: _vol_sort(*fs))
        bid = base_id if len(groups) == 1 else base_id + "-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
        vols = []
        for f, side in files:
            chs = [{"title": c.get("title") or "", "start": float(c.get("start") or 0), "end": float(c.get("end") or 0)}
                   for c in (side.get("chapters") or [])]
            vols.append({"file": f.name, "label": f.stem, "seconds": side.get("seconds"), "chapters": chs,
                         "size": f.stat().st_size})
        out.append({"id": bid, "title": name if len(groups) > 1 else (files[0][1].get("book") or title),
                    "author": files[0][1].get("author") or author, "folder": str(folder), "volumes": vols,
                    "cover": (folder / "_cache").is_dir() and any((folder / "_cache").glob("cover.*"))})
    return out


def _book(bid):
    for b in library():
        if b["id"] == bid:
            return b
    abort(404)


# ---------------------------------------------------------------- shared routes (PC + phone)
@bp.get("/player")
def page():
    return render_template("player.html", phone=bool(current_app.config.get("NP_PHONE")))


@bp.get("/player/static/<name>")
def static_file(name):
    if name != "qrcode.js":
        abort(404)
    return send_from_directory(current_app.template_folder, name, max_age=3600)


@bp.get("/api/player/library")
def api_library():
    pos = load_positions()
    books = library()
    for b in books:
        b["position"] = pos.get(b["id"])
    return jsonify({"ok": True, "books": books, "phone": bool(current_app.config.get("NP_PHONE"))})


@bp.get("/api/player/audio/<bid>/<int:i>")
def api_audio(bid, i):
    b = _book(bid)
    if i < 0 or i >= len(b["volumes"]):
        abort(404)
    path = Path(b["folder"]) / b["volumes"][i]["file"]
    if not path.is_file():
        abort(404)
    return send_file(str(path), mimetype="audio/mp4", conditional=True, max_age=0)


@bp.get("/api/player/cover/<bid>")
def api_cover(bid):
    b = _book(bid)
    for f in sorted((Path(b["folder"]) / "_cache").glob("cover.*")):
        return send_file(str(f), max_age=3600)
    abort(404)


@bp.get("/api/player/position/<bid>")
def api_get_position(bid):
    return jsonify({"ok": True, "position": load_positions().get(bid)})


@bp.post("/api/player/position/<bid>")
def api_set_position(bid):
    d = request.get_json(silent=True) or {}
    try:
        rec = {"vol": max(0, int(d.get("vol") or 0)), "t": max(0.0, round(float(d.get("t") or 0), 1)),
               "speed": round(max(0.5, min(float(d.get("speed") or 1.0), 3.0)), 2),
               "client": str(d.get("client") or "")[:40], "device": "phone" if current_app.config.get("NP_PHONE") else "pc",
               "updated": time.time()}
    except (TypeError, ValueError):
        abort(400)
    with _LOCK:
        pos = load_positions()
        pos[bid[:80]] = rec
        P.write_json(_pos_path(), pos)
    return jsonify({"ok": True, "position": rec})


# ---------------------------------------------------------------- PC-only routes
@local_bp.get("/api/player/phone")
def api_phone_status():
    return jsonify(dict(phone_status(), ok=True))


@local_bp.post("/api/player/phone")
def api_phone_set():
    d = request.get_json(silent=True) or {}
    s = load_settings()
    if d.get("on"):
        s["phone"] = True
        s["pin"] = "%06d" % secrets.randbelow(1000000)       # new PIN (and so a new cookie secret) each time it is turned on
        s["secret"] = secrets.token_hex(16)
        save_settings(s)
        start_phone()
        P.log_event("player: Listen on phone turned on (port %d)" % PHONE_PORT)
    else:
        s["phone"] = False
        save_settings(s)
        stop_phone()
        P.log_event("player: Listen on phone turned off")
    return jsonify(dict(phone_status(), ok=True))


@local_bp.post("/api/player/folders")
def api_folders():
    d = request.get_json(silent=True) or {}
    s = load_settings()
    folders = [f for f in s.get("folders", []) if f]
    if d.get("add"):
        f = Path(str(d["add"]).strip().strip('"'))
        if f.is_file() and f.suffix.lower() == ".m4b":
            f = f.parent
        if not f.is_dir():
            return jsonify({"ok": False, "error": "That folder was not found."}), 400
        if not any(f.glob("*.m4b")):
            return jsonify({"ok": False, "error": "There are no .m4b files in that folder."}), 400
        if str(f) not in folders:
            folders.append(str(f))
    if d.get("remove"):
        folders = [x for x in folders if x != d["remove"]]
    s["folders"] = folders[:50]
    save_settings(s)
    return jsonify({"ok": True, "folders": s["folders"]})


@local_bp.post("/api/player/open_window")
def api_open_window():
    return jsonify({"ok": open_window(request.host_url.rstrip("/") + "/player")})


def _edge():
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if p.is_file():
                return str(p)
    return shutil.which("msedge")


def open_window(url):
    """Open the player in its own small app window (Edge --app). False when Edge is not found."""
    exe = _edge() if os.name == "nt" else None
    if not exe:
        return False
    try:
        subprocess.Popen([exe, "--app=" + url, "--window-size=480,820"], close_fds=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- phone server
def phone_status():
    s = load_settings()
    running = _SRV["srv"] is not None
    urls = ["http://%s:%d/" % (ip, PHONE_PORT) for ip in LAN.local_ips()] if running else []
    return {"on": bool(s.get("phone")), "running": running, "pin": s.get("pin") if running else "",
            "urls": urls, "port": PHONE_PORT, "error": _SRV["error"]}


def _token(s):
    return hmac.new(str(s.get("secret") or "").encode(), ("ok:" + str(s.get("pin") or "")).encode(), hashlib.sha256).hexdigest()


def _make_phone_app():
    ph = Flask("np_player_phone", template_folder=_APP["app"].template_folder if _APP["app"] else str(Path(P.APP_DIR) / "templates"))
    ph.config["NP_PHONE"] = True
    ph.register_blueprint(bp)

    @ph.before_request
    def guard():
        ip = request.remote_addr or ""
        if not LAN.is_private(ip):
            abort(403)
        if request.path in ("/login", "/favicon.ico"):
            return None
        s = load_settings()
        pin = request.args.get("pin")
        if pin is not None:
            return _try_pin(ip, pin, s)
        if not s.get("secret") or not hmac.compare_digest(request.cookies.get(COOKIE, ""), _token(s)):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "PIN needed"}), 401
            return redirect("/login")
        return None

    @ph.route("/login", methods=["GET", "POST"])
    def login():
        msg = ""
        if request.method == "POST":
            r = _try_pin(request.remote_addr or "", request.form.get("pin", ""), load_settings())
            if r.status_code in (302, 303):
                return r
            msg = r.get_data(as_text=True)
        return render_template("player.html", phone=True, login=True, msg=msg)

    @ph.get("/")
    def root():
        return redirect("/player")
    return ph


def _try_pin(ip, pin, s):
    from flask import make_response
    now = time.time()
    f = _FAILS.get(ip, {"n": 0, "until": 0})
    if f["until"] > now:
        return make_response("Too many wrong PINs - wait a minute and try again.", 429)
    if s.get("pin") and hmac.compare_digest(str(pin).strip(), str(s["pin"])):
        _FAILS.pop(ip, None)
        r = redirect("/player")
        r.set_cookie(COOKIE, _token(s), max_age=30 * 24 * 3600, httponly=True, samesite="Lax")
        P.log_event("player: a phone at %s signed in with the PIN" % ip)
        return r
    f["n"] += 1
    if f["n"] >= 10:
        f = {"n": 0, "until": now + 60}
    _FAILS[ip] = f
    return make_response("Wrong PIN.", 403)


def start_phone():
    with _LOCK:
        if _SRV["srv"] is not None:
            return
        try:
            from werkzeug.serving import make_server
            srv = make_server("0.0.0.0", PHONE_PORT, _make_phone_app(), threaded=True)
        except Exception as e:
            _SRV["error"] = "Could not start the phone player on port %d: %s" % (PHONE_PORT, e)
            P.log_event("player: " + _SRV["error"])
            return
        _SRV.update({"srv": srv, "error": ""})
        _SRV["thread"] = threading.Thread(target=srv.serve_forever, name="player-phone", daemon=True)
        _SRV["thread"].start()


def stop_phone():
    with _LOCK:
        srv = _SRV["srv"]
        _SRV.update({"srv": None, "thread": None})
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


def start_if_enabled():
    s = load_settings()
    if s.get("phone") and s.get("pin") and s.get("secret"):
        start_phone()


def register(app):
    _APP["app"] = app
    app.register_blueprint(bp)
    app.register_blueprint(local_bp)
