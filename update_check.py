"""In-app update indicator (1.3.7).

The app checks version.json on GitHub (the same file the launcher reads) in the background, at startup and every few
hours. When a newer version exists, the page shows "Update to X" in the top bar. A click starts the launcher
(updater.py / Updater.exe) with --from-app --install and then quits the app cleanly, tray icon included. The launcher
waits for the app to exit, installs the update without asking (the click is the consent, for this run only) and starts
the app again.
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import polisher as P

CHECK_EVERY = 3 * 3600          # default; 1.4.0: chosen in the update window ("check_every" in update_settings.json)
INTERVALS = {"1h": 3600, "3h": 3 * 3600, "24h": 24 * 3600, "never": 0}
PAGE_CHECK_MIN = 600            # 1.4.0: the page asks for a check when it loads, at most once per 10 minutes
_LAST = {"t": 0.0}
STATE = {"current": "", "latest": "", "available": False, "notes": [], "checked": None, "error": "", "installing": False}
_LOCK = threading.Lock()
_STARTED = threading.Event()


def _settings():
    s = {"repo": "rocket794/novel-polisher", "branch": "main", "timeout_seconds": 6}
    try:
        u = json.loads((Path(P.APP_DIR) / "update_settings.json").read_text(encoding="utf-8-sig"))
        if isinstance(u, dict):
            s.update({k: v for k, v in u.items() if v})
    except Exception:
        pass
    return s


def check_every_key():
    k = str(_settings().get("check_every") or "3h").strip().lower()
    return k if k in INTERVALS else "3h"


def save_check_every(key):
    """Save the check interval in update_settings.json, keeping every other key (repo, mode, ...)."""
    key = str(key or "").strip().lower()
    if key not in INTERVALS:
        raise ValueError("unknown interval")
    path = Path(P.APP_DIR) / "update_settings.json"
    data = {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    if not data:
        data = {"mode": "ask"}
    data["check_every"] = key
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))
    return key


def current_version():
    try:
        return (Path(P.APP_DIR) / "VERSION").read_text(encoding="utf-8-sig").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def parse_version(v):
    out = []
    for part in str(v or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out + [0] * (4 - len(out)))[:4]


def _curl_get(url, timeout):
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    exe = Path(root) / "System32" / "curl.exe"
    if not exe.is_file():
        raise OSError("curl.exe not found")
    r = subprocess.run([str(exe), "-L", "--fail", "--silent", "--show-error", "--max-time", str(int(timeout) + 5), url],
                       capture_output=True, timeout=timeout + 15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise OSError("curl failed: %s" % r.stderr.decode("utf-8", "replace")[:200])
    return r.stdout


def _fetch(url, timeout):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "NovelPolisher", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(1024 * 1024)
    except Exception:
        if os.name == "nt":
            return _curl_get(url, timeout)     # Windows' own certificate check, like the launcher
        raise


def check():
    _LAST["t"] = time.time()
    s = _settings()
    cur = current_version()
    url = "https://raw.githubusercontent.com/%s/%s/version.json" % (s["repo"], s["branch"])
    try:
        m = json.loads(_fetch(url, float(s.get("timeout_seconds", 6))).decode("utf-8-sig"))
        latest = str(m.get("version", "")).strip()
        if not latest:
            raise ValueError("version.json has no version")
        with _LOCK:
            STATE.update({"current": cur, "latest": latest, "available": parse_version(latest) > parse_version(cur),
                          "notes": [str(x) for x in (m.get("notes") or [])][:12], "error": "",
                          "checked": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception as e:
        with _LOCK:
            STATE.update({"current": cur, "error": str(e)[:200], "checked": time.strftime("%Y-%m-%d %H:%M:%S")})
    return status()


def status():
    with _LOCK:
        st = dict(STATE)
    try:
        import glossary_review as GR
        review_running = bool(GR.REVIEW.get("running"))
    except Exception:
        review_running = False
    st["job_running"] = bool(P.JOB.get("running")) or review_running
    try:
        import audiobook
        st["audiobook_running"] = bool(audiobook.JOB.get("running"))
    except Exception:
        st["audiobook_running"] = False
    st["job_running"] = st["job_running"] or st["audiobook_running"]
    st["launcher"] = bool(find_launcher()[0])
    st["check_every"] = check_every_key()
    st["current"] = st.get("current") or current_version()
    return st


def maybe_check():
    """Page-load check: only when the last check is older than PAGE_CHECK_MIN (any interval, even "never",
    since opening the page is a moment she is looking)."""
    if time.time() - _LAST["t"] >= PAGE_CHECK_MIN:
        return check()
    return status()


def _loop():
    time.sleep(5)
    check()
    while True:
        time.sleep(30)
        every = INTERVALS.get(check_every_key(), CHECK_EVERY)
        if every and time.time() - _LAST["t"] >= every:
            check()


def start_background():
    if _STARTED.is_set():
        return
    _STARTED.set()
    threading.Thread(target=_loop, name="update-check", daemon=True).start()


def find_launcher():
    """(command list, kind) for the launcher, or (None, reason)."""
    home = Path(P.APP_DIR)
    if getattr(sys, "frozen", False):
        exe = home / "Updater.exe"
        return ([str(exe)], "exe") if exe.is_file() else (None, "Updater.exe was not found next to NovelPolisher.exe")
    script = home / "updater.py"
    if not script.is_file():
        return (None, "updater.py was not found in %s" % home)
    cands = [home / "listen_env" / "Scripts" / "pythonw.exe", Path(sys.executable).with_name("pythonw.exe")]
    py = next((c for c in cands if c.is_file()), Path(sys.executable))
    return ([str(py), str(script)], "source")


def launch_updater():
    cmd, kind = find_launcher()
    if not cmd:
        raise RuntimeError(kind)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(cmd + ["--from-app", "--install"], cwd=str(P.APP_DIR), creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with _LOCK:
        STATE["installing"] = True
    return kind
