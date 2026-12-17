#!/usr/bin/env python3
"""Novel Polisher all-in-one launcher: setup page + auto-update from GitHub (standard library only).

On start it opens a small setup page in the browser (a tiny local web server, not the polisher) that goes through:
  1. Ollama   - running? if not: download link / start it, and waits until it is up;
  2. model    - the model the polisher is set up to use; downloads it through Ollama if missing (with progress);
  3. voice    - Listen tab only: downloads the Kokoro voice files from the official kokoro-onnx release if missing;
  4. update   - the GitHub update described below (Install / Not now / Always buttons on the page);
  5. start    - starts Novel Polisher and sends the page to it.
Steps that already pass are ticked instantly. If the browser cannot be opened it falls back to the console flow below.

One codebase for both kinds of install:
  * source install (app.py next to this file): started by update_and_run.bat, replaces code files;
  * portable exe install: built as Updater.exe and placed next to NovelPolisher.exe; downloads the
    matching prebuilt NovelPolisher.exe (with or without the Listen tab) from the GitHub release,
    checks its SHA-256, backs up and swaps the old exe, merges prompts.json, then starts it.

Downloads over https never switch certificate checking off: Python's default certificates first, then Windows' own check
(truststore) and the bundled certifi certificates; file downloads that still fail are done by Windows' curl.exe.

Started by update_and_run.bat. On start it:
  1. reads update_settings.json (mode: "ask" | "auto" | "off"; created with defaults if missing),
  2. checks version.json on GitHub (no login, short timeout; continues offline if unreachable),
  3. if a newer version exists: shows what is new, downloads that version's zip, backs up the
     current code files to _backups/update_<version>_<time>/, replaces only the program's code files
     and merges prompts.json so your own prompt edits are kept,
  4. starts Novel Polisher (app.py) the same way run.bat does.

Never touched: projects/, uploads/, exports/, tts_models/, tools/, listen_env/, _backups/, update_settings.json.

Options (for testing):  --dry-run   show what would happen, change nothing, do not start the app
                        --from-zip FILE   use a local release zip instead of downloading
                        --no-start  do not start the app afterwards
                        --check     only check and print the versions
                        --console   no setup page: update and start in this window (the old behaviour)
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
EXE_NAME = "NovelPolisher.exe"


def set_app_dir(d):
    global APP_DIR, SETTINGS_PATH, LOG_PATH, BASE_DIR, VERSION_PATH
    APP_DIR = Path(d).resolve()
    SETTINGS_PATH = APP_DIR / "update_settings.json"
    LOG_PATH = APP_DIR / "updater.log"
    BASE_DIR = APP_DIR / "_update_base"      # shipped copies of the installed version (for merging)
    VERSION_PATH = APP_DIR / "VERSION"


set_app_dir(Path(sys.executable).parent if FROZEN else Path(__file__).parent)


def install_mode():
    """'source' (app.py here), 'exe' (NovelPolisher.exe here) or '' (neither)."""
    if (APP_DIR / "app.py").is_file() and (APP_DIR / "polisher.py").is_file():
        return "source"
    if (APP_DIR / EXE_NAME).is_file():
        return "exe"
    return ""

DEFAULT_SETTINGS = {
    "_about": "Novel Polisher updates. mode: ask = ask before installing (default), auto = install without asking, off = never check.",
    "mode": "ask",
    "repo": "rocket794/novel-polisher",
    "branch": "main",
    "timeout_seconds": 6,
}

# Folders and files the updater never writes to or deletes.
PROTECTED_DIRS = {"projects", "uploads", "exports", "tts_models", "tools", "listen_env", "_backups", "_update_base",
                  "_staging", "updates", ".git", "__pycache__", ".venv", "venv", "env"}
PROTECTED_FILES = {"update_settings.json", "updater.log", "push_to_github.bat"}
MERGED_FILES = {"prompts.json"}     # merged, not replaced
LAST_FILES = {"VERSION"}            # written at the very end
MAX_ZIP_BYTES = 200 * 1024 * 1024
UA = {"User-Agent": "NovelPolisher-Updater"}
_MISSING = object()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass


# ---------------------------------------------------------------- small helpers
def log(msg, show=True):
    if show:
        print(msg)
    try:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(stamp + "  " + str(msg).strip() + "\n")
    except OSError:
        pass
    try:
        LOG_BUF.append(stamp[11:] + "  " + str(msg).strip())
        del LOG_BUF[:-300]
    except Exception:
        pass


def norm(data):
    """Bytes with Windows line endings turned into plain ones (git may check files out either way)."""
    return data.replace(b"\r\n", b"\n") if data is not None else None


def sha256(data):
    return hashlib.sha256(norm(data)).hexdigest()


def parse_version(v):
    out = []
    for part in str(v).strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out)


def read_text(p, default=""):
    try:
        return Path(p).read_text(encoding="utf-8-sig")
    except OSError:
        return default


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            user = json.loads(read_text(SETTINGS_PATH))
            if isinstance(user, dict):
                settings.update(user)
        except ValueError:
            log("update_settings.json is not valid JSON - using the defaults (mode: ask).")
    else:
        try:
            SETTINGS_PATH.write_text(json.dumps(DEFAULT_SETTINGS, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
    mode = str(settings.get("mode", "ask")).strip().lower()
    settings["mode"] = mode if mode in ("ask", "auto", "off") else "ask"
    return settings


def save_mode(mode):
    try:
        data = json.loads(read_text(SETTINGS_PATH, "{}")) if SETTINGS_PATH.exists() else dict(DEFAULT_SETTINGS)
        if not isinstance(data, dict):
            data = dict(DEFAULT_SETTINGS)
        data["mode"] = mode
        SETTINGS_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- secure downloads
# Some PCs cannot verify GitHub's download servers (objects.githubusercontent.com) with Python's own certificate
# lookup: "CERTIFICATE_VERIFY_FAILED ... unable to get local issuer certificate". Certificate checking is NEVER switched
# off. Order tried: 1. Python's default (the Windows certificate store), 2. Windows' own check (truststore, if it is
# in the program), 3. the certifi bundle that ships inside the program. File downloads that still fail are done by
# Windows' own curl.exe (System32, it uses the Windows certificate store), without a console window.
NET = {"ctx": None, "name": "", "method": ""}     # ctx/name: the context that worked last; method: how the last download was done
RELEASES_URL = "https://github.com/%s/releases"


def _truststore_ctx():
    import truststore
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _certifi_ctx():
    import certifi
    return ssl.create_default_context(cafile=certifi.where())


def _contexts():
    """(name, ssl context) candidates; the one that worked last comes first. Contexts are made only when needed."""
    done = set()
    if NET["ctx"] is not None:
        done.add(NET["name"])
        yield NET["name"], NET["ctx"]
    for name, make in (("Windows certificates", ssl.create_default_context),
                       ("Windows certificate check (truststore)", _truststore_ctx),
                       ("bundled certifi certificates", _certifi_ctx)):
        if name in done:
            continue
        try:
            ctx = make()
        except Exception:       # truststore / certifi not in this program
            continue
        yield name, ctx


def is_cert_error(e):
    r = getattr(e, "reason", None)
    return (isinstance(e, ssl.SSLCertVerificationError) or isinstance(r, ssl.SSLCertVerificationError)
            or "CERTIFICATE_VERIFY_FAILED" in str(e) or "CERTIFICATE_VERIFY_FAILED" in str(r))


def is_ssl_failure(e):
    r = getattr(e, "reason", None)
    return is_cert_error(e) or isinstance(e, ssl.SSLError) or isinstance(r, ssl.SSLError)


def can_use_curl(e):
    """True for network / certificate problems (curl may succeed), False for HTTP errors such as 404."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    return isinstance(e, (urllib.error.URLError, OSError, ssl.SSLError))


def urlopen_safe(req, timeout=30):
    """urllib.request.urlopen that works on PCs missing a root certificate: on a certificate error it retries with the
    next certificate source (see above). Other errors are raised as they are. http:// URLs (Ollama on this PC) are opened plainly."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if not url.lower().startswith("https:"):
        return urllib.request.urlopen(req, timeout=timeout)
    last, failed = None, []
    for name, ctx in _contexts():
        try:
            r = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        except Exception as e:
            if not is_cert_error(e):
                raise
            last = e
            failed.append(name)
            continue
        if name != NET["name"]:
            NET["ctx"], NET["name"] = ctx, name
            if failed:
                log("The secure connection could not be checked with %s - using %s instead." % (failed[-1], name))
        return r
    raise last if last else RuntimeError("no certificate source is available")


def curl_path():
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    p = Path(root) / "System32" / "curl.exe"
    return p if p.is_file() else None


def curl_download(url, dst, size=0, progress=None, resume=False, max_time=0, connect_timeout=30):
    """Download url to dst with Windows' own curl.exe (no console window). resume=True continues a partial dst.
    progress(bytes_so_far) is called while it runs. Raises OSError with curl's message if it fails."""
    exe = curl_path()
    if exe is None:
        raise OSError("curl.exe was not found on this PC (it comes with Windows 10 and 11)")
    dst = Path(dst)
    if not resume:
        try:
            dst.unlink()
        except OSError:
            pass
    cmd = [str(exe), "-L", "--fail", "--silent", "--show-error", "--connect-timeout", str(int(connect_timeout)),
           "-A", UA["User-Agent"], "-o", str(dst)]
    if resume:
        cmd[1:1] = ["-C", "-"]
    if max_time:
        cmd[1:1] = ["--max-time", str(int(max_time))]
    else:
        cmd[1:1] = ["--retry", "2", "--retry-delay", "2"]
    cmd.append(url)
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    while p.poll() is None:
        time.sleep(0.3)
        if progress:
            try:
                progress(dst.stat().st_size if dst.exists() else 0)
            except OSError:
                pass
    err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
    p.stderr.close()
    if p.returncode != 0:
        raise OSError("curl.exe failed (code %d): %s" % (p.returncode, err or "no message"))
    return dst.stat().st_size if dst.exists() else 0


def http_get(url, timeout, limit=MAX_ZIP_BYTES):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urlopen_safe(req, timeout=timeout) as r:
            data = r.read(limit + 1)
    except Exception as e:
        if not (url.lower().startswith("https:") and is_ssl_failure(e)):
            raise
        log("Secure download of %s failed (%s) - trying Windows curl.exe." % (url, short(e)))
        fd, tmp = tempfile.mkstemp(suffix=".download")
        os.close(fd)
        try:
            curl_download(url, tmp, max_time=max(10, int(timeout) * 4), connect_timeout=max(5, int(timeout)))
            with open(tmp, "rb") as f:
                data = f.read(limit + 1)
            NET["method"] = "Windows curl.exe"
        except Exception as e2:
            raise RuntimeError("%s (Windows curl.exe also failed: %s)" % (short(e), short(e2)))
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    if len(data) > limit:
        raise ValueError("download is too large")
    return data


def current_version():
    v = read_text(VERSION_PATH).strip()
    return v or "0.0.0"


def app_mutex_exists(port):
    """True while the running app holds its single-instance mutex (desktop_entry._claim_single_instance)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenMutexW.restype = ctypes.c_void_p
        k32.OpenMutexW.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_wchar_p]
        h = k32.OpenMutexW(0x00100000, False, "Local\\NovelPolisher-%d" % port)    # SYNCHRONIZE
        if h:
            k32.CloseHandle(ctypes.c_void_p(h))
            return True
    except Exception:
        pass
    return False


def wait_for_app_exit(port, timeout=90):
    """1.3.7: the update button starts this launcher and then closes the app. Wait until the app is really gone
    (port closed and mutex released), so the files / NovelPolisher.exe are no longer in use."""
    log("Update started from the app - waiting for Novel Polisher to close ...")
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not port_in_use(port) and not app_mutex_exists(port):
            time.sleep(1.5)          # let Windows release the program files
            log("Novel Polisher has closed.")
            return True
        time.sleep(0.5)
    log("Novel Polisher did not close within %d seconds - continuing anyway." % timeout)
    return False


def port_in_use(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- what is on GitHub
def fetch_manifest(settings):
    repo, branch, t = settings["repo"], settings["branch"], float(settings.get("timeout_seconds", 6))
    urls = ["https://raw.githubusercontent.com/%s/%s/version.json" % (repo, branch)]
    last = None
    for url in urls:
        try:
            m = json.loads(http_get(url, t, 1024 * 1024).decode("utf-8-sig"))
            if isinstance(m, dict) and m.get("version"):
                return m
            last = "version.json has no version"
        except Exception as e:      # offline, timeout, 404, bad JSON ...
            last = e
    raise RuntimeError(str(last))


def download_zip(settings, manifest):
    repo, branch = settings["repo"], settings["branch"]
    t = max(30.0, float(settings.get("timeout_seconds", 6)) * 5)
    tag = manifest.get("tag") or ("v" + str(manifest["version"]))
    urls = ["https://codeload.github.com/%s/zip/refs/tags/%s" % (repo, tag),
            "https://codeload.github.com/%s/zip/refs/heads/%s" % (repo, branch)]
    last = None
    for url in urls:
        try:
            data = http_get(url, t)
            log("Downloaded %s (%d KB)" % (url, len(data) // 1024))
            return data
        except Exception as e:
            last = e
    raise RuntimeError("could not download the update: %s" % last)


def read_release(zip_bytes):
    """Return {relative/posix/path: bytes} for every file in a GitHub-style zip (one top folder)."""
    files = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        tops = {n.split("/", 1)[0] for n in names}
        strip = len(tops) == 1 and all("/" in n for n in names)
        for n in names:
            rel = n.split("/", 1)[1] if strip else n
            if not rel or rel.startswith("/") or ".." in rel.split("/") or ":" in rel:
                continue
            files[rel] = z.read(n)
    return files


def is_protected(rel):
    parts = rel.split("/")
    return parts[0] in PROTECTED_DIRS or rel in PROTECTED_FILES or "__pycache__" in parts


# ---------------------------------------------------------------- prompts.json merge
def merge_values(user, base, new, path, report):
    """Three-way merge: base = the prompts.json shipped with the installed version."""
    if user == base:
        return new                      # you never changed it: take the new text
    if user == new:
        return user
    if isinstance(user, dict) and isinstance(new, dict):
        b = base if isinstance(base, dict) else {}
        out = {}
        for k in new:
            p = path + "." + k if path else k
            if k in user:
                out[k] = merge_values(user[k], b.get(k, _MISSING), new[k], p, report)
            elif k in b:
                report["kept_deleted"].append(p)        # you deleted it on purpose: stays deleted
            else:
                out[k] = new[k]
                report["added"].append(p)
        for k in user:
            if k in out or k in new:
                continue
            p = path + "." + k if path else k
            if k in b and user[k] == b[k]:
                report["removed"].append(p)             # dropped by the update and never edited by you
                continue
            out[k] = user[k]
        return out
    report["kept_yours"].append(path or "(whole file)")
    return user                         # you edited it: keep your version


def merge_prompts(user_bytes, base_bytes, new_bytes):
    """Return (bytes_to_write_or_None, report). None means: leave the user's file alone."""
    report = {"added": [], "kept_yours": [], "kept_deleted": [], "removed": [], "note": ""}
    if user_bytes is None:
        report["note"] = "no prompts.json yet - the new one is installed"
        return new_bytes, report
    if norm(user_bytes) == norm(new_bytes):
        report["note"] = "already the new version"
        return None, report
    if base_bytes is not None and norm(user_bytes) == norm(base_bytes):
        report["note"] = "you had not edited it - replaced with the new version"
        return new_bytes, report
    try:
        user = json.loads(user_bytes.decode("utf-8-sig"))
        new = json.loads(new_bytes.decode("utf-8-sig"))
    except ValueError:
        report["note"] = "your prompts.json is not valid JSON - left alone; the new one is saved as prompts.new.json"
        return None, report
    base = _MISSING
    if base_bytes is not None:
        try:
            base = json.loads(base_bytes.decode("utf-8-sig"))
        except ValueError:
            base = _MISSING
    if base is _MISSING:
        report["note"] = "no shipped copy to compare with - kept all your text and only added new sections"
    merged = merge_values(user, base, new, "", report)
    if merged == user:
        report["note"] = report["note"] or "nothing new to add"
        return None, report
    report["note"] = report["note"] or "merged: your edits kept, new sections added"
    return (json.dumps(merged, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), report


# ---------------------------------------------------------------- plan + apply
def load_base_files():
    try:
        data = json.loads(read_text(BASE_DIR / "files.json", "{}"))
        return data.get("files", {}) if isinstance(data, dict) else {}
    except ValueError:
        return {}


def make_plan(release):
    base_hashes = load_base_files()
    plan = {"write": [], "same": 0, "delete": [], "edited_by_you": [], "prompts": None, "skipped": []}
    for rel, data in sorted(release.items()):
        if is_protected(rel):
            plan["skipped"].append(rel)
            continue
        if rel in MERGED_FILES or rel in LAST_FILES:
            continue
        dst = APP_DIR / rel
        old = dst.read_bytes() if dst.is_file() else None
        if old is not None and norm(old) == norm(data):
            plan["same"] += 1
            continue
        if old is not None and rel in base_hashes and sha256(old) != base_hashes[rel]:
            plan["edited_by_you"].append(rel)
        plan["write"].append((rel, "new" if old is None else "changed"))
    # files the old version shipped, the new one dropped, and you never edited
    for rel, h in sorted(base_hashes.items()):
        if rel in release or is_protected(rel) or rel in MERGED_FILES or rel in LAST_FILES:
            continue
        p = APP_DIR / rel
        if p.is_file() and sha256(p.read_bytes()) == h:
            plan["delete"].append(rel)
    if "prompts.json" in release:
        user = (APP_DIR / "prompts.json").read_bytes() if (APP_DIR / "prompts.json").is_file() else None
        base = (BASE_DIR / "prompts.json").read_bytes() if (BASE_DIR / "prompts.json").is_file() else None
        plan["prompts"] = merge_prompts(user, base, release["prompts.json"])
    return plan


def print_plan(plan):
    for rel, kind in plan["write"]:
        extra = "   (you had edited this file - your copy goes to the backup)" if rel in plan["edited_by_you"] else ""
        log("  %-8s %s%s" % ("add" if kind == "new" else "replace", rel, extra))
    for rel in plan["delete"]:
        log("  remove   %s (no longer part of the program)" % rel)
    if plan["prompts"]:
        data, rep = plan["prompts"]
        log("  prompts.json: " + rep["note"])
        for k in ("added", "kept_yours", "kept_deleted", "removed"):
            if rep[k]:
                label = {"added": "new sections", "kept_yours": "your edits kept", "kept_deleted": "kept deleted (you removed them)",
                         "removed": "removed by the update"}[k]
                log("      %s: %s" % (label, ", ".join(rep[k][:12]) + (" ..." if len(rep[k]) > 12 else "")))
    log("  unchanged files: %d" % plan["same"])


def atomic_write(dst, data):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".updating")
    tmp.write_bytes(data)
    os.replace(tmp, dst)


def apply_update(release, plan, new_version):
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bk = APP_DIR / "_backups" / ("update_%s_%s" % (new_version, stamp))
    touched = [rel for rel, _ in plan["write"]] + plan["delete"] + ["prompts.json", "VERSION",
               "_update_base/prompts.json", "_update_base/files.json", "_update_base/VERSION"]
    created = []
    for rel in touched:
        src = APP_DIR / rel
        if src.is_file():
            (bk / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, bk / rel)
        else:
            created.append(rel)
    log("Backup of the current files: %s" % bk)
    try:
        for rel, _ in plan["write"]:
            atomic_write(APP_DIR / rel, release[rel])
        for rel in plan["delete"]:
            (APP_DIR / rel).unlink()
        if plan["prompts"]:
            data, rep = plan["prompts"]
            if data is not None:
                atomic_write(APP_DIR / "prompts.json", data)
            elif rep["note"].startswith("your prompts.json is not valid"):
                atomic_write(APP_DIR / "prompts.new.json", release["prompts.json"])
        # shipped copies of the new version, to compare against next time
        if "prompts.json" in release:
            atomic_write(BASE_DIR / "prompts.json", release["prompts.json"])
        hashes = {rel: sha256(d) for rel, d in release.items() if not is_protected(rel)}
        atomic_write(BASE_DIR / "files.json", (json.dumps({"version": new_version, "files": hashes}, indent=1) + "\n").encode("utf-8"))
        atomic_write(BASE_DIR / "VERSION", (new_version + "\n").encode("utf-8"))
        atomic_write(VERSION_PATH, release.get("VERSION", (new_version + "\n").encode("utf-8")))
    except Exception as e:
        log("Problem while installing (%s) - putting the old files back." % e)
        for f in bk.rglob("*"):
            if f.is_file():
                rel = f.relative_to(bk)
                (APP_DIR / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, APP_DIR / rel)
        for rel in created:
            p = APP_DIR / rel
            if p.is_file() and rel != "prompts.json":
                try:
                    p.unlink()
                except OSError:
                    pass
        return False
    return True


# ---------------------------------------------------------------- portable exe installs
def detect_variant(settings):
    """Which NovelPolisher.exe this install has: 'listen' (with the Listen tab) or 'plain'."""
    v = str(settings.get("exe_variant", "")).strip().lower()
    if v in ("listen", "plain"):
        return v, "set in update_settings.json"
    if (APP_DIR / "tts_models" / "kokoro-v1.0.onnx").is_file():
        return "listen", "voice model found in tts_models"
    exe = APP_DIR / EXE_NAME
    try:
        needle, tail = b"kokoro_onnx", b""
        with open(exe, "rb") as f:
            while True:
                chunk = f.read(4 * 1024 * 1024)
                if not chunk:
                    break
                if needle in tail + chunk:
                    return "listen", "the current NovelPolisher.exe contains the Listen tab"
                tail = chunk[-len(needle):]
    except OSError:
        pass
    return "plain", "the current NovelPolisher.exe has no Listen tab"


def file_sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def asset_url(settings, tag, name):
    return "https://github.com/%s/releases/download/%s/%s" % (settings["repo"], tag, name)


def asset_reachable(url, timeout):
    try:
        req = urllib.request.Request(url, headers=UA, method="HEAD")
        with urlopen_safe(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Length")
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:
        return str(e), None


def download_asset(url, dst, size, sha, timeout=30, progress=None):
    """Download url to dst, checking size and SHA-256 (unchanged: a file that does not match is removed and refused).
    Tries Python first (see "secure downloads" above), then Windows' curl.exe; NET["method"] says which one worked.
    progress(got, total) is called a few times a second (setup page); without it a console counter is shown."""
    dst = Path(dst)
    NET["method"] = ""
    state = {"shown": 0, "last": 0.0}
    size = int(size or 0)

    def tick(got):
        if progress:
            now = time.time()
            if now - state["last"] >= 0.3:
                state["last"] = now
                progress(got, size)
        elif size and got - state["shown"] >= 5 * 1024 * 1024:
            state["shown"] = got
            print("  downloading... %d of %d MB" % (got // 1048576, size // 1048576), end="\r", flush=True)

    def unlink():
        try:
            dst.unlink()
        except OSError:
            pass
    try:
        try:
            got = 0
            req = urllib.request.Request(url, headers=UA)
            with urlopen_safe(req, timeout=timeout) as r, open(dst, "wb") as f:
                NET["method"] = "Python, " + (NET["name"] or "default certificates")
                while True:
                    chunk = r.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    tick(got)
        except Exception as e:
            if not can_use_curl(e):
                raise
            log("Download through Python failed: %s" % short(e))
            unlink()
            NET["method"] = "Windows curl.exe"
            log("Trying Windows' own curl.exe instead ...")
            try:
                got = curl_download(url, dst, size, progress=tick)
            except Exception as e2:
                NET["method"] = ""
                raise RuntimeError("Python: %s | Windows curl.exe: %s" % (short(e), short(e2)))
        if not progress:
            print(" " * 60, end="\r")
        got = dst.stat().st_size
        if size and got != size:
            raise ValueError("download is %d bytes, expected %d" % (got, size))
        if sha and file_sha256(dst).lower() != str(sha).lower():
            raise ValueError("SHA-256 check failed (the file is damaged or not the expected one)")
    except BaseException:
        unlink()
        raise
    return got


def exe_update(args, settings, manifest, new):
    exe_info = manifest.get("exe") or {}
    tag = manifest.get("tag") or ("v" + new)
    notes = [str(x) for x in (manifest.get("notes") or [])]
    variant, why = detect_variant(settings)
    asset = (exe_info.get("assets") or {}).get(variant)
    log("Program type: NovelPolisher.exe %s (%s)" % ("with the Listen tab" if variant == "listen" else "without the Listen tab", why))
    if not asset or not asset.get("name") or not asset.get("sha256"):
        log("This version has no ready-made NovelPolisher.exe yet - update skipped for now.")
        U("skip", "Version %s has no ready-made program file yet - starting the version you have." % new)
        return
    url = asset_url(settings, tag, asset["name"])
    t = float(settings.get("timeout_seconds", 6))
    U("running", "Preparing version %s ..." % new, lines=notes)
    # the release's prompts.json (small zip of the tagged source)
    try:
        release = read_release(download_zip(settings, manifest))
    except Exception as e:
        log("%s. Starting the version you have." % e)
        U("error", "Could not download the update (%s) - starting the version you have." % short(e), lines=notes)
        return
    got = release.get("VERSION", b"").decode("utf-8", "replace").strip()
    if got and parse_version(got) != parse_version(new):
        log("The download is version %s, not %s (GitHub may still be updating) - update cancelled for now." % (got, new))
        U("error", "GitHub is still updating (it has %s, expected %s) - try again in a few minutes." % (got, new), lines=notes)
        return
    prompts = None
    if "prompts.json" in release:
        pp = APP_DIR / "prompts.json"
        prompts = merge_prompts(pp.read_bytes() if pp.is_file() else None,
                                (BASE_DIR / "prompts.json").read_bytes() if (BASE_DIR / "prompts.json").is_file() else None,
                                release["prompts.json"])
    upd = exe_info.get("updater") or {}
    self_update = bool(FROZEN and upd.get("sha256") and file_sha256(sys.executable).lower() != str(upd["sha256"]).lower())
    log("")
    log("What the update changes:" if not args.dry_run else "DRY RUN - what the update would change:")
    log("  replace  %s  <- %s (%.1f MB, SHA-256 %s...)" % (EXE_NAME, asset["name"], int(asset.get("size", 0)) / 1048576, str(asset["sha256"])[:16]))
    log("           from %s" % url)
    if prompts:
        data, rep = prompts
        log("  prompts.json: " + rep["note"])
        for k, label in (("added", "new sections"), ("kept_yours", "your edits kept"), ("kept_deleted", "kept deleted (you removed them)"), ("removed", "removed by the update")):
            if rep[k]:
                log("      %s: %s" % (label, ", ".join(rep[k][:12]) + (" ..." if len(rep[k]) > 12 else "")))
    if self_update:
        log("  replace  Updater.exe  <- %s (newer updater)" % upd.get("name", "Updater.exe"))
    if args.dry_run:
        status, length = asset_reachable(url, max(t, 10))
        if status == 200:
            log("  release file check: OK (HTTP 200, %s bytes)" % length)
        else:
            log("  release file check: NOT available yet (%s) - a real update would be skipped until it is uploaded" % status)
        log("DRY RUN finished - nothing was changed.")
        return

    dl = APP_DIR / (EXE_NAME + ".download")
    size = int(asset.get("size", 0))

    def prog(got_, total_):
        set_step("update", status="running", progress=(got_ / float(total_)) if total_ else None,
                 detail="Downloading %s: %s of %s%s" % (asset["name"], fmt_bytes(got_), fmt_bytes(total_ or got_),
                                                         (" (" + NET["method"] + ")") if NET["method"] else ""))
    try:
        log("Downloading %s ..." % asset["name"])
        U("running", "Downloading %s ..." % asset["name"], progress=0.0, lines=notes)
        download_asset(url, dl, size, asset["sha256"], progress=prog if GUI["on"] else None)
        log("Download OK, SHA-256 checked (downloaded with: %s)." % (NET["method"] or "Python"))
        U("running", "Download OK, checked (%s). Installing ..." % (NET["method"] or "Python"), lines=notes)
    except Exception as e:
        page = (RELEASES_URL % settings["repo"]) + "/tag/" + tag
        log("Could not download the new program (%s). Starting the version you have." % e)
        log("To update by hand: open %s , download %s and put it in %s as %s." % (page, asset["name"], APP_DIR, EXE_NAME))
        U("error", "Could not download the new program (%s) - starting the version you have." % short(e, 300),
          links=[{"label": "Open the release page to download it yourself", "url": page}],
          lines=["Tried: Python with the Windows certificates, the bundled certificates, and Windows' curl.exe.",
                 "By hand: download %s from the release page, close Novel Polisher, and save it in %s named %s (replace the old one)." % (asset["name"], APP_DIR, EXE_NAME)] + notes)
        return

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bk = APP_DIR / "_backups" / ("update_%s_%s" % (new, stamp))
    saved = []
    for rel in (EXE_NAME, "prompts.json", "VERSION", "_update_base/prompts.json", "_update_base/VERSION"):
        src = APP_DIR / rel
        if src.is_file():
            (bk / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, bk / rel)
            saved.append(rel)
    log("Backup of the current files: %s" % bk)
    try:
        os.replace(dl, APP_DIR / EXE_NAME)
        if prompts:
            data, rep = prompts
            if data is not None:
                atomic_write(APP_DIR / "prompts.json", data)
            elif rep["note"].startswith("your prompts.json is not valid"):
                atomic_write(APP_DIR / "prompts.new.json", release["prompts.json"])
            atomic_write(BASE_DIR / "prompts.json", release["prompts.json"])
        atomic_write(BASE_DIR / "VERSION", (new + "\n").encode("utf-8"))
        atomic_write(VERSION_PATH, (new + "\n").encode("utf-8"))
    except Exception as e:
        log("Problem while installing (%s) - putting the old files back." % e)
        for rel in saved:
            try:
                shutil.copy2(bk / rel, APP_DIR / rel)
            except OSError as e2:
                log("  could not restore %s: %s (it is in %s)" % (rel, e2, bk))
        try:
            dl.unlink()
        except OSError:
            pass
        log("UPDATE FAILED - your old version was put back and still works.")
        U("error", "The update failed - your old version was put back and still works.", lines=notes)
        return
    log("UPDATE OK - Novel Polisher is now version %s." % new)
    U("ok", "Updated to version %s. Backup of the old files: %s" % (new, bk.name), lines=notes)
    if self_update:
        update_self(settings, tag, upd)


def update_self(settings, tag, upd):
    """Replace the running Updater.exe: Windows lets a running exe be renamed, just not overwritten."""
    me = Path(sys.executable)
    new = me.with_name(me.stem + ".new.exe")
    old = me.with_name(me.stem + ".old.exe")
    try:
        download_asset(asset_url(settings, tag, upd.get("name", "Updater.exe")), new, int(upd.get("size", 0)), upd["sha256"])
        if old.exists():
            old.unlink()
        os.replace(me, old)
        os.replace(new, me)
        log("Updater.exe updated too.")
    except Exception as e:
        log("(The updater itself could not be updated this time: %s. Not a problem.)" % e)
        if not me.exists() and old.exists():
            try:
                os.replace(old, me)
            except OSError:
                pass


def cleanup_old_updater():
    if FROZEN:
        old = Path(sys.executable).with_name(Path(sys.executable).stem + ".old.exe")
        try:
            if old.exists():
                old.unlink()
        except OSError:
            pass


def start_exe(updated_msgs):
    port = os.environ.get("POLISHER_PORT", "5050")
    os.environ["POLISHER_PORT"] = port
    exe = APP_DIR / EXE_NAME
    log("Starting Novel Polisher (%s) - it opens http://127.0.0.1:%s" % (exe.name, port))
    try:
        # 1.3.4: NovelPolisher.exe has no console window any more (it shows a tray icon instead)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen([str(exe)], cwd=str(APP_DIR), creationflags=flags)
    except OSError as e:
        log("Could not start %s: %s" % (exe, e))
        wait_enter()
        return 1
    if updated_msgs:
        import time
        time.sleep(6)       # leave the update messages readable for a moment
    return 0


# ---------------------------------------------------------------- console (Updater.exe is built without a console since 1.3.4)
_NO_CONSOLE = {"on": False}      # set when the windowed .exe started without console streams


def _has_console_streams():
    try:
        return not _NO_CONSOLE["on"] and sys.stdout is not None and sys.stdin is not None
    except Exception:
        return False


def ensure_console():
    """Windowed Updater.exe: attach to the console it was started from, or open a new console window,
    so the --console / fallback / --check flows can print and ask questions as before."""
    if os.name != "nt" or not FROZEN or _has_console_streams():
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        attached = bool(k32.AttachConsole(-1))          # ATTACH_PARENT_PROCESS (started from a command prompt)
        if not attached:
            attached = bool(k32.AllocConsole())         # double-clicked: give it its own window
        if not attached:
            return
        _NO_CONSOLE["on"] = False
        try:
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            pass
        try:
            sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
        except OSError:
            pass
    except Exception:
        pass


def guard_streams():
    """Without a console, sys.stdout/stderr/stdin are None in a windowed .exe; make print()/input() harmless."""
    try:
        if sys.stdout is None or sys.stderr is None:
            _NO_CONSOLE["on"] = True
        if sys.stdout is None:
            sys.stdout = io.StringIO()
        if sys.stderr is None:
            sys.stderr = io.StringIO()
        if sys.stdin is None:
            sys.stdin = io.StringIO()
    except Exception:
        pass

def wait_enter():
    try:
        input("Press Enter to close this window...")
    except (EOFError, KeyboardInterrupt):
        pass


# ---------------------------------------------------------------- setup page (one launcher for everything)
# Steps: Ollama -> language model -> voice files -> update -> start. The page polls /api/status.
FALLBACK_MODEL = "hf.co/mradermacher/Huihui-Mistral-Small-3.2-24B-Instruct-2506-abliterated-llamacppfixed-i1-GGUF:i1-Q4_K_S"
OLLAMA_DOWNLOAD = "https://ollama.com/download"
VOICE_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
VOICE_PAGE = "https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0"
VOICE_SIZES = {"kokoro-v1.0.onnx": 325532387, "kokoro-v1.0.int8.onnx": 92361271, "voices-v1.0.bin": 28214398}
STEP_DEFS = [("ollama", "Ollama"), ("model", "Language model"), ("voice", "Voice files (Listen tab)"),
             ("update", "Novel Polisher update"), ("start", "Start Novel Polisher")]
ACTIONS = {"start_ollama", "skip_ollama", "pull_model", "skip_model", "cancel_pull", "voice_retry", "voice_skip",
           "update_install", "update_skip", "update_always"}
GUI = {"on": False, "token": "", "done": threading.Event()}
_ST_LOCK = threading.RLock()
LOG_BUF = []
STATE = {"steps": [{"id": i, "title": t, "status": "pending", "detail": "", "progress": None, "buttons": [], "links": [], "lines": []}
                   for i, t in STEP_DEFS], "ready_url": None}


def set_step(sid, **kw):
    with _ST_LOCK:
        for s in STATE["steps"]:
            if s["id"] == sid:
                s.update(kw)
                return


def step(sid, status, detail="", **kw):
    """Set a step's whole state (buttons, links, lines and progress reset unless given)."""
    kw.setdefault("buttons", [])
    kw.setdefault("links", [])
    kw.setdefault("lines", [])
    kw.setdefault("progress", None)
    set_step(sid, status=status, detail=detail, **kw)


def U(status, detail="", **kw):
    step("update", status, detail, **kw)


def snapshot():
    with _ST_LOCK:
        return {"steps": json.loads(json.dumps(STATE["steps"])), "ready_url": STATE["ready_url"], "log": LOG_BUF[-80:],
                "version": current_version(), "folder": str(APP_DIR)}


class Actions:
    """Button clicks from the page, picked up by the step that is waiting for them."""
    def __init__(self):
        self.cv = threading.Condition()
        self.pending = set()

    def post(self, name):
        with self.cv:
            self.pending.add(name)
            self.cv.notify_all()

    def clear(self, names=None):
        with self.cv:
            if names is None:
                self.pending.clear()
            else:
                self.pending.difference_update(names)

    def take(self, names):
        with self.cv:
            for n in names:
                if n in self.pending:
                    self.pending.discard(n)
                    return n
        return None

    def wait(self, names, timeout=None):
        end = None if timeout is None else time.time() + timeout
        with self.cv:
            while True:
                for n in names:
                    if n in self.pending:
                        self.pending.discard(n)
                        return n
                left = None if end is None else end - time.time()
                if left is not None and left <= 0:
                    return None
                self.cv.wait(1.0 if left is None else min(left, 1.0))


ACT = Actions()


def fmt_bytes(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return ("%.0f %s" if u in ("B", "KB") else "%.1f %s") % (n, u)
        n /= 1024.0


def short(e, n=160):
    s = str(e).strip().replace("\n", " ")
    return s if len(s) <= n else s[:n - 1] + "..."


# ---- page + tiny server
PAGE_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Novel Polisher - Setup</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#12141a;color:#e6e8ee;font:15px/1.5 "Segoe UI",system-ui,sans-serif;display:flex;justify-content:center;padding:44px 16px}
.wrap{width:100%;max-width:720px}
h1{font-size:23px;margin:0 0 4px;font-weight:600;letter-spacing:.2px}
.sub{color:#8b93a7;margin-bottom:26px;font-size:13px}
.step{background:#1a1d26;border:1px solid #272b38;border-radius:12px;padding:14px 16px;margin-bottom:10px;display:flex;gap:14px;align-items:flex-start}
.ico{flex:0 0 28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:15px;background:#262a37;color:#8b93a7}
.ok .ico{background:#1f6f43;color:#d9ffe9}
.error .ico{background:#7a2630;color:#ffe3e6}
.wait .ico{background:#7a5a15;color:#fff1cc}
.skip .ico{background:#2c3040;color:#9aa2b8}
.running .ico{background:none;border:3px solid #2b3550;border-top-color:#6ea8ff;animation:s .9s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}
.body{flex:1;min-width:0}
.t{font-weight:600}
.d{color:#aab1c4;margin-top:2px;overflow-wrap:anywhere}
.error .d{color:#ffb4bc}
.lines div{color:#8b93a7;font-size:13px;margin-top:3px;overflow-wrap:anywhere}
.bar{height:8px;background:#262a37;border-radius:6px;margin-top:10px;overflow:hidden}
.bar i{display:block;height:100%;background:#4f8cff;width:0;transition:width .3s}
.btns{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}
button,a.btn{font:inherit;font-size:14px;border-radius:8px;padding:7px 14px;border:1px solid #3a4160;background:#232838;color:#e6e8ee;cursor:pointer;text-decoration:none;display:inline-block}
button:hover,a.btn:hover{background:#2c3247}
.primary{background:#3d6fe0;border-color:#3d6fe0;color:#fff}
.primary:hover{background:#4a7bef}
.ghost{background:none}
details{margin-top:18px;color:#8b93a7;font-size:13px}
pre{background:#0f1116;border:1px solid #232734;border-radius:8px;padding:10px;max-height:240px;overflow:auto;white-space:pre-wrap;color:#a9b0c3;font-size:12px}
.foot{margin-top:18px;color:#6c7488;font-size:12px}
</style></head><body><div class="wrap">
<h1>Novel Polisher</h1>
<div class="sub" id="sub">Setting things up...</div>
<div id="steps"></div>
<details><summary>Details</summary><pre id="log"></pre></details>
<div class="foot" id="foot">You can keep this tab open; it continues by itself.</div>
</div>
<script>
var TOKEN="__TOKEN__";
var els={}, sigs={}, done=false, fails=0;
var ICON={ok:"\u2713",error:"\u2715",wait:"!",skip:"\u2013",pending:"",running:""};
function post(path,obj){obj.token=TOKEN;return fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(obj)});}
function mk(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e;}
function build(s,box){
  var body=box.querySelector(".body");
  body.textContent="";
  body.appendChild(mk("div","t",s.title));
  body.appendChild(mk("div","d",s.detail));
  var lines=mk("div","lines");
  (s.lines||[]).forEach(function(l){lines.appendChild(mk("div","",l));});
  body.appendChild(lines);
  if(s.progress!==null&&s.progress!==undefined){var b=mk("div","bar");b.appendChild(document.createElement("i"));body.appendChild(b);}
  var btns=mk("div","btns");
  (s.links||[]).forEach(function(l){var a=mk("a","btn primary",l.label);a.href=l.url;a.target="_blank";a.rel="noopener";btns.appendChild(a);});
  (s.buttons||[]).forEach(function(bt){var b=mk("button",bt.kind||"",bt.label);b.onclick=function(){b.disabled=true;post("/api/action",{action:bt.id});};btns.appendChild(b);});
  if(btns.childNodes.length)body.appendChild(btns);
}
function render(st){
  var host=document.getElementById("steps");
  st.steps.forEach(function(s){
    var box=els[s.id];
    if(!box){box=mk("div","step");box.appendChild(mk("div","ico"));box.appendChild(mk("div","body"));host.appendChild(box);els[s.id]=box;}
    box.className="step "+s.status;
    box.querySelector(".ico").textContent=ICON[s.status]||"";
    var sig=JSON.stringify([s.title,s.status,s.buttons,s.links,s.lines,s.progress===null||s.progress===undefined,s.detail&&s.progress===null?s.detail:""]);
    if(sigs[s.id]!==sig){sigs[s.id]=sig;build(s,box);}
    var d=box.querySelector(".d");if(d&&d.textContent!==s.detail)d.textContent=s.detail;
    var bar=box.querySelector(".bar i");if(bar&&s.progress!==null&&s.progress!==undefined)bar.style.width=Math.max(0,Math.min(100,s.progress*100))+"%";
  });
  document.getElementById("sub").textContent="Version "+st.version+"  \u00b7  "+st.folder;
  var lg=document.getElementById("log");var txt=st.log.join("\n");if(lg.textContent!==txt){var atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-20;lg.textContent=txt;if(atEnd)lg.scrollTop=lg.scrollHeight;}
  if(st.ready_url&&!done){done=true;document.getElementById("foot").textContent="Opening Novel Polisher...";
    setTimeout(function(){post("/api/done",{}).then(function(){location.href=st.ready_url;},function(){location.href=st.ready_url;});},1200);}
}
function tick(){
  if(done)return;
  fetch("/api/status",{cache:"no-store"}).then(function(r){return r.json();}).then(function(st){fails=0;render(st);}).catch(function(){
    fails++;if(fails>5)document.getElementById("foot").textContent="The setup program was closed. You can close this tab.";});
}
tick();setInterval(tick,700);
</script></body></html>"""


class SetupHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, PAGE_HTML.replace("__TOKEN__", GUI["token"]), "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(200, json.dumps(snapshot()), "application/json")
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        try:
            n = min(int(self.headers.get("Content-Length", "0") or 0), 4096)
            data = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except (ValueError, OSError):
            return self._send(400, "bad request", "text/plain")
        if not isinstance(data, dict) or data.get("token") != GUI["token"]:
            return self._send(403, "forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/api/action" and data.get("action") in ACTIONS:
            ACT.post(data["action"])
            return self._send(200, "{}", "application/json")
        if path == "/api/done":
            GUI["done"].set()
            return self._send(200, "{}", "application/json")
        self._send(404, "not found", "text/plain")


# ---- 1. Ollama
def is_local_url(url):
    host = urllib.parse.urlparse(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def ollama_tags(url, timeout=2.5):
    data = json.loads(http_get(url.rstrip("/") + "/api/tags", timeout, 8 * 1024 * 1024).decode("utf-8-sig"))
    return [str(m.get("name") or m.get("model")) for m in (data.get("models") or []) if isinstance(m, dict)]


def find_ollama_exe():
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
        if c.is_file():
            return c
    return None


def start_ollama(exe):
    """Start the Ollama tray app (or 'ollama serve') without a window. Returns an error text or ''."""
    app_exe = exe.with_name("ollama app.exe")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        if app_exe.is_file():
            subprocess.Popen([str(app_exe)], cwd=str(exe.parent), creationflags=flags, close_fds=True)
        else:
            subprocess.Popen([str(exe), "serve"], cwd=str(exe.parent), creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return ""
    except OSError as e:
        return str(e)


def step_ollama(url):
    step("ollama", "running", "Looking for Ollama at %s ..." % url)
    local = is_local_url(url)
    first = True
    while True:
        try:
            tags = ollama_tags(url)
            step("ollama", "ok", "Ollama is running.")
            log("Ollama is running (%s, %d model(s) installed)." % (url, len(tags)), show=first)
            return tags
        except Exception:
            pass
        exe = find_ollama_exe() if local else None
        buttons = [{"id": "skip_ollama", "label": "Start Novel Polisher anyway", "kind": "ghost"}]
        if exe:
            buttons.insert(0, {"id": "start_ollama", "label": "Start Ollama", "kind": "primary"})
            step("ollama", "wait", "Ollama is installed but not running.", buttons=buttons,
                 lines=["Click \"Start Ollama\" (or open Ollama from the Start menu). This page continues by itself."])
        elif local:
            step("ollama", "wait", "Ollama is not installed yet.", buttons=buttons,
                 links=[{"label": "Download Ollama", "url": OLLAMA_DOWNLOAD}],
                 lines=["1. Click \"Download Ollama\" and run the installer.",
                        "2. When it finishes, Ollama starts by itself (or open it from the Start menu).",
                        "3. Come back to this page - it notices within a few seconds."])
        else:
            step("ollama", "wait", "Cannot reach Ollama at %s." % url, buttons=buttons,
                 lines=["Check that the computer running Ollama is on, or fix the address in the polisher's settings."])
        if first:
            log("Ollama is not reachable at %s - waiting for it (the setup page explains what to do)." % url)
            first = False
        a = ACT.wait(["start_ollama", "skip_ollama"], timeout=3)
        if a == "skip_ollama":
            step("ollama", "skip", "Skipped - Ollama is needed before anything can be polished.")
            return None
        if a == "start_ollama" and exe:
            err = start_ollama(exe)
            if err:
                log("Could not start Ollama: %s" % err)
            step("ollama", "running", "Starting Ollama ...")
            time.sleep(4)


# ---- 2. language model
def configured_ollama(settings):
    """The Ollama address and model the polisher is set up to use, and where that came from."""
    url, defaults = "http://127.0.0.1:11434", {}
    try:
        defaults = json.loads(read_text(APP_DIR / "prompts.json", "{}")).get("defaults") or {}
    except (ValueError, AttributeError):
        defaults = {}
    if defaults.get("ollama_url"):
        url = str(defaults["ollama_url"])
    proj_model = proj_url = ""
    try:
        files = [p / "project.json" for p in (APP_DIR / "projects").iterdir() if (p / "project.json").is_file()]
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[:5]:
            s = json.loads(read_text(f, "{}")).get("settings") or {}
            if str(s.get("model", "")).strip():
                proj_model, proj_url = str(s["model"]).strip(), str(s.get("ollama_url") or "").strip()
                break
    except (OSError, ValueError, AttributeError):
        pass
    if str(settings.get("model", "")).strip():
        model, source = str(settings["model"]).strip(), "set in update_settings.json"
    elif proj_model:
        model, source, url = proj_model, "the model of your most recent book", proj_url or url
    elif os.environ.get("POLISHER_DEFAULT_MODEL"):
        model, source = os.environ["POLISHER_DEFAULT_MODEL"].strip(), "POLISHER_DEFAULT_MODEL"
    elif str(defaults.get("model", "")).strip():
        model, source = str(defaults["model"]).strip(), "the default in prompts.json"
    else:
        model, source = FALLBACK_MODEL, "Novel Polisher's built-in default for new books"
    if str(settings.get("ollama_url", "")).strip():
        url = str(settings["ollama_url"]).strip()
    return {"url": url, "model": model, "source": source}


def model_installed(name, installed):
    n = name.strip().lower()
    withtag = n if ":" in n.rsplit("/", 1)[-1] else n + ":latest"
    have = {i.strip().lower() for i in installed}
    return n in have or withtag in have


def model_download_size(name, timeout=8):
    """Total size of a model from its registry manifest (Ollama library or hf.co); None if unknown."""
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
                                     headers=dict(UA, Accept="application/vnd.docker.distribution.manifest.v2+json"))
        with urlopen_safe(req, timeout=timeout) as r:
            data = json.loads(r.read(2 * 1024 * 1024).decode("utf-8"))
        total = sum(int(l.get("size", 0)) for l in data.get("layers", [])) + int((data.get("config") or {}).get("size", 0))
        return total or None
    except Exception:
        return None


def pull_model(url, model, known_size):
    """Pull through Ollama's API with progress. Returns True, 'cancelled' or an error text."""
    body = json.dumps({"model": model, "name": model, "stream": True}).encode("utf-8")
    layers, t0, last_ui, attempts = {}, time.time(), 0.0, 0
    base_done = 0
    while True:
        req = urllib.request.Request(url.rstrip("/") + "/api/pull", data=body, headers=dict(UA, **{"Content-Type": "application/json"}))
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                for raw in r:
                    if ACT.take(["cancel_pull"]):
                        return "cancelled"
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        msg = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        continue
                    if msg.get("error"):
                        return str(msg["error"])
                    if msg.get("digest") and msg.get("total"):
                        layers[msg["digest"]] = (int(msg["total"]), int(msg.get("completed", 0)))
                    status = str(msg.get("status", ""))
                    if status == "success":
                        return True
                    now = time.time()
                    if now - last_ui >= 0.4:
                        last_ui = now
                        tot = sum(t for t, _ in layers.values())
                        done = sum(c for _, c in layers.values())
                        tot = max(tot, known_size or 0)
                        if tot and layers:
                            speed = max(done - base_done, 0) / max(now - t0, 0.1)
                            set_step("model", status="running", progress=min(done / float(tot), 1.0), buttons=[{"id": "cancel_pull", "label": "Cancel", "kind": "ghost"}],
                                     detail="Downloading %s: %s of %s  (%s/s)" % (model.rsplit("/", 1)[-1], fmt_bytes(done), fmt_bytes(tot), fmt_bytes(speed)))
                        else:
                            set_step("model", status="running", progress=None, buttons=[{"id": "cancel_pull", "label": "Cancel", "kind": "ghost"}],
                                     detail=status[:80] or "Starting the download ...")
            return "the download stopped early"
        except (urllib.error.URLError, OSError, ValueError) as e:
            attempts += 1
            if attempts >= 4:
                return "connection problem: %s" % short(e)
            set_step("model", status="running", detail="Connection problem - trying again (%d/3) ..." % attempts)
            time.sleep(3)
            base_done = sum(c for _, c in layers.values())
            t0 = time.time()


def step_model(settings, cfg, tags):
    if tags is None:
        step("model", "skip", "Needs Ollama first.")
        return
    model = cfg["model"]
    step("model", "running", "Checking %s ..." % model)
    tags = tags or []
    try:
        tags = ollama_tags(cfg["url"])
    except Exception:
        pass
    if model_installed(model, tags):
        step("model", "ok", "%s is installed." % model)
        log("Model %s is installed (%s)." % (model, cfg["source"]), show=False)
        return
    size = model_download_size(model)
    size_txt = fmt_bytes(size) if size else "a large download (several GB)"
    log("Model %s is not installed (%s). Download size: %s." % (model, cfg["source"], size_txt))
    auto = settings.get("auto_download_model") is True
    while True:
        if not auto:
            step("model", "wait", "The model %s is not installed yet." % model,
                 lines=["Download size: %s. It is stored once and used by all your books." % size_txt,
                        "Chosen because: %s." % cfg["source"],
                        "You can also skip this and pick another model in the polisher's settings."],
                 buttons=[{"id": "pull_model", "label": "Download (%s)" % (fmt_bytes(size) if size else "large"), "kind": "primary"},
                          {"id": "skip_model", "label": "Skip for now", "kind": "ghost"}])
            ACT.clear(["pull_model", "skip_model", "cancel_pull"])
            a = ACT.wait(["pull_model", "skip_model"])
            if a == "skip_model":
                step("model", "skip", "Skipped - choose a model in the polisher's settings.")
                return
        auto = False
        ACT.clear(["cancel_pull"])
        step("model", "running", "Starting the download of %s ..." % model, progress=0.0,
             buttons=[{"id": "cancel_pull", "label": "Cancel", "kind": "ghost"}])
        res = pull_model(cfg["url"], model, size)
        if res is True:
            step("model", "ok", "%s is installed." % model)
            log("Model %s downloaded." % model)
            return
        if res == "cancelled":
            log("Model download cancelled.")
            step("model", "wait", "Download cancelled. Ollama keeps what was already downloaded.",
                 buttons=[{"id": "pull_model", "label": "Download again", "kind": "primary"},
                          {"id": "skip_model", "label": "Skip for now", "kind": "ghost"}])
            ACT.clear(["pull_model", "skip_model"])
            a = ACT.wait(["pull_model", "skip_model"])
            if a == "skip_model":
                step("model", "skip", "Skipped - choose a model in the polisher's settings.")
                return
            continue
        log("Model download failed: %s" % res)
        step("model", "error", "The download failed: %s" % short(res),
             buttons=[{"id": "pull_model", "label": "Retry", "kind": "primary"},
                      {"id": "skip_model", "label": "Skip for now", "kind": "ghost"}])
        ACT.clear(["pull_model", "skip_model"])
        a = ACT.wait(["pull_model", "skip_model"])
        if a == "skip_model":
            step("model", "skip", "Skipped - choose a model in the polisher's settings.")
            return


# ---- 3. voice files (Listen tab)
def voice_file_names(mode):
    model_file, voices_file = "kokoro-v1.0.onnx", "voices-v1.0.bin"   # what listen.py expects in tts_models
    if mode == "source":
        src = read_text(APP_DIR / "listen.py")
        m1 = re.search(r'^MODEL_FILE\s*=\s*"([^"]+)"', src, re.M)
        m2 = re.search(r'^VOICES_FILE\s*=\s*"([^"]+)"', src, re.M)
        model_file = m1.group(1) if m1 else model_file
        voices_file = m2.group(1) if m2 else voices_file
    return [model_file, voices_file]


def voice_wanted(mode, settings):
    """(needed, why-not-or-why)"""
    if mode == "exe":
        variant, why = detect_variant(settings)
        return (variant == "listen"), ("this program has the Listen tab" if variant == "listen" else "this program has no Listen tab, so no voice files are needed")
    if not (APP_DIR / "listen.py").is_file():
        return False, "this install has no Listen tab"
    try:
        import importlib.util
        if importlib.util.find_spec("kokoro_onnx") is None:
            return False, "the speech engine (kokoro-onnx) is not installed for this Python, so the Listen tab is off"
    except (ImportError, ValueError):
        return False, "the speech engine (kokoro-onnx) is not installed for this Python"
    return True, "the Listen tab is installed"


def download_part(url, dst, size, on_progress):
    """Download to dst.part (resuming if there is one), check the size, then rename to dst.
    Python first, then Windows' curl.exe if that fails (NET["method"] says which one worked)."""
    dst = Path(dst)
    part = dst.with_name(dst.name + ".part")
    dst.parent.mkdir(parents=True, exist_ok=True)
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink()
        have = 0
    NET["method"] = ""
    if have < size:
        try:
            headers = dict(UA)
            if have:
                headers["Range"] = "bytes=%d-" % have
            with urlopen_safe(urllib.request.Request(url, headers=headers), timeout=30) as r:
                NET["method"] = "Python, " + (NET["name"] or "default certificates")
                resume = bool(have) and r.status == 206
                got = have if resume else 0
                with open(part, "ab" if resume else "wb") as f:
                    while True:
                        chunk = r.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        on_progress(got)
        except Exception as e:
            if not can_use_curl(e):
                raise
            log("Download through Python failed: %s" % short(e))
            log("Trying Windows' own curl.exe instead ...")
            NET["method"] = "Windows curl.exe"
            try:
                curl_download(url, part, size, progress=on_progress, resume=part.is_file() and part.stat().st_size > 0)
            except Exception as e2:
                NET["method"] = ""
                raise RuntimeError("Python: %s | Windows curl.exe: %s" % (short(e), short(e2)))
    final = part.stat().st_size if part.is_file() else 0
    if final != size:
        try:
            part.unlink()
        except OSError:
            pass
        raise ValueError("the downloaded file is %d bytes, expected %d" % (final, size))
    os.replace(part, dst)


def step_voice(mode, settings):
    needed, why = voice_wanted(mode, settings)
    if not needed:
        step("voice", "skip", "Not needed: %s." % why)
        return
    step("voice", "running", "Checking the voice files ...")
    tdir = APP_DIR / "tts_models"
    missing = [n for n in voice_file_names(mode) if not ((tdir / n).is_file() and (tdir / n).stat().st_size > 1024 * 1024)]
    if not missing:
        step("voice", "ok", "Voice files are installed.")
        return
    unknown = [n for n in missing if n not in VOICE_SIZES]
    if unknown:
        step("voice", "error", "The program expects %s, which I do not know how to download." % ", ".join(unknown))
        return
    total = sum(VOICE_SIZES[n] for n in missing)
    log("Voice files missing: %s (%s)." % (", ".join(missing), fmt_bytes(total)))
    while True:
        try:
            base = 0
            for k, n in enumerate(missing):
                t0 = time.time()
                last = [0.0]

                def prog(got, n=n, base=base, k=k, t0=t0):
                    now = time.time()
                    if now - last[0] < 0.4:
                        return
                    last[0] = now
                    set_step("voice", status="running", progress=min((base + got) / float(total), 1.0),
                             detail="Downloading %s (%d of %d): %s of %s%s" % (n, k + 1, len(missing), fmt_bytes(base + got), fmt_bytes(total),
                                                                              (" (" + NET["method"] + ")") if NET["method"] else ""))
                set_step("voice", status="running", progress=base / float(total), buttons=[], lines=[],
                         detail="Downloading %s (%d of %d) ..." % (n, k + 1, len(missing)))
                download_part(VOICE_BASE + n, tdir / n, VOICE_SIZES[n], prog)
                base += VOICE_SIZES[n]
            step("voice", "ok", "Voice files downloaded (%s, %s)." % (fmt_bytes(total), NET["method"] or "Python"))
            log("Voice files downloaded to %s (downloaded with: %s)." % (tdir, NET["method"] or "Python"))
            return
        except Exception as e:
            log("Voice file download failed: %s" % e)
            step("voice", "error", "The download failed: %s" % short(e, 300),
                 buttons=[{"id": "voice_retry", "label": "Retry", "kind": "primary"},
                          {"id": "voice_skip", "label": "Skip for now", "kind": "ghost"}],
                 links=[{"label": "Open the download page (to download by hand)", "url": VOICE_PAGE}],
                 lines=["Tried: Python with the Windows certificates, the bundled certificates, and Windows' curl.exe.",
                        "By hand: download %s from that page and save %s in %s, then press Retry." % (", ".join(missing), "them" if len(missing) > 1 else "it", tdir)])
            ACT.clear(["voice_retry", "voice_skip"])
            if ACT.wait(["voice_retry", "voice_skip"]) == "voice_skip":
                step("voice", "skip", "Skipped - the Listen tab will not work until the voice files are there.")
                return


# ---- 5. start
def launch_polisher(mode, port, quiet_browser):
    env = dict(os.environ)
    env["POLISHER_PORT"] = str(port)
    if quiet_browser:
        env["POLISHER_NO_BROWSER"] = "1"     # the setup page opens it, so the program must not open a second tab
    if mode == "exe":
        # 1.3.4: NovelPolisher.exe has no console window any more (it shows a tray icon instead)
        return subprocess.Popen([str(APP_DIR / EXE_NAME)], cwd=str(APP_DIR), env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    # 1.3.5: the source install also runs without a console window (app.py shows the tray icon).
    # Start it with pythonw.exe, detached, so it does not live in the launcher's console window and
    # keeps running when that window (or the terminal tab) is closed.
    env["POLISHER_BACKGROUND"] = "1"
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen([str(pyw if pyw.exists() else exe), str(APP_DIR / "app.py")], cwd=str(APP_DIR), env=env,
                            creationflags=flags, close_fds=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def step_start(mode, port):
    step("start", "running", "Starting Novel Polisher ...")
    log("Starting Novel Polisher on port %d ..." % port)
    try:
        proc = launch_polisher(mode, port, True)
    except OSError as e:
        step("start", "error", "Could not start Novel Polisher: %s" % short(e))
        log("Could not start Novel Polisher: %s" % e)
        return None
    t0 = time.time()
    while not port_in_use(port):
        if proc.poll() is not None:
            step("start", "error", "Novel Polisher closed right after starting (see polisher.log next to NovelPolisher.exe for the reason).")
            return proc
        if time.time() - t0 > 180:
            step("start", "error", "Novel Polisher did not answer on port %d after 3 minutes." % port)
            return proc
        time.sleep(0.4)
    url = "http://127.0.0.1:%d" % port
    step("start", "ok", "Novel Polisher is running.")
    with _ST_LOCK:
        STATE["ready_url"] = url
    GUI["done"].wait(25)        # let the page switch over before the setup server stops
    return proc


def guarded(sid, fn):
    try:
        return fn()
    except KeyboardInterrupt:
        raise
    except Exception as e:
        log("Problem in step '%s': %s" % (sid, e))
        step(sid, "error", "Unexpected problem: %s (continuing)" % short(e))
        return None


def run_flow(args, settings, mode, port):
    cfg = configured_ollama(settings)
    log("Setup page is running. Model to use: %s (%s)." % (cfg["model"], cfg["source"]), show=False)
    tags = guarded("ollama", lambda: step_ollama(cfg["url"]))
    guarded("model", lambda: step_model(settings, cfg, tags))
    guarded("voice", lambda: step_voice(mode, settings))
    if settings["mode"] == "off" and not (getattr(args, "from_app", False) and getattr(args, "install", False)):
        step("update", "skip", "Update check is off (update_settings.json).")
    else:
        try:
            check_and_update(args, settings)
        except KeyboardInterrupt:
            raise
        except Exception as e:      # an updater problem must never stop the app from starting
            log("Updater problem: %s. Starting the version you have." % e)
            U("error", "Update problem: %s - starting the version you have." % short(e))
    return step_start(mode, port)


def run_gui(args, settings, mode, port):
    """Run everything with the setup page. Returns an exit code, or None if the page could not be opened."""
    srv = None
    for _ in range(30):
        try:
            cand = ThreadingHTTPServer(("127.0.0.1", 0), SetupHandler)
        except OSError:
            continue
        if cand.server_address[1] in (5050, 5051, port):
            cand.server_close()
            continue
        srv = cand
        break
    if srv is None:
        return None
    GUI["token"] = secrets.token_hex(12)
    GUI["on"] = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % srv.server_address[1]
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        GUI["on"] = False
        srv.shutdown()
        srv.server_close()
        return None
    print("Setup page: %s   (keep this window open; it closes by itself when Novel Polisher has started)" % url)
    proc = None
    try:
        proc = run_flow(args, settings, mode, port)
    except KeyboardInterrupt:
        print()
    finally:
        GUI["on"] = False
        srv.shutdown()
        srv.server_close()
    if proc is None:
        return 1
    # 1.3.5: source installs are detached too, so the launcher does not wait for the app any more
    if proc.poll() is not None and not port_in_use(port):
        wait_enter()
    return 0


# ---------------------------------------------------------------- main flow
def ask_user(new_version, cur="", notes=None):
    if GUI["on"]:
        step("update", "wait", "Version %s is available (you have %s)." % (new_version, cur or "?"), lines=list(notes or []),
             buttons=[{"id": "update_install", "label": "Install", "kind": "primary"},
                      {"id": "update_skip", "label": "Not now", "kind": "ghost"},
                      {"id": "update_always", "label": "Always install updates", "kind": "ghost"}])
        ACT.clear(["update_install", "update_skip", "update_always"])
        a = ACT.wait(["update_install", "update_skip", "update_always"])
        if a == "update_always":
            save_mode("auto")
            log("Updates will now install automatically (update_settings.json: mode = auto).")
            return True
        return a == "update_install"
    try:
        ans = input("Install version %s now? [Y]es / [N]o / [A]lways install updates automatically: " % new_version)
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    ans = ans.strip().lower()
    if ans in ("a", "always"):
        save_mode("auto")
        log("Updates will now install automatically (update_settings.json: mode = auto).")
        return True
    return ans in ("", "y", "yes", "j", "ja")


def check_and_update(args, settings):
    cur = current_version()
    log("Novel Polisher %s (%s install) - checking for updates..." % (cur, install_mode()))
    U("running", "Checking GitHub for a newer version ...")
    release = None
    if args.from_zip:
        release = read_release(Path(args.from_zip).read_bytes())
        try:
            manifest = json.loads(release["version.json"].decode("utf-8-sig"))
        except (KeyError, ValueError):
            manifest = {"version": release.get("VERSION", b"0.0.0").decode().strip()}
        log("Using local release zip: %s" % args.from_zip)
    else:
        try:
            manifest = fetch_manifest(settings)
        except Exception as e:
            log("Could not check for updates (%s). Starting the version you have." % e)
            U("skip", "Could not reach GitHub (%s) - starting the version you have (%s)." % (short(e, 80), cur))
            return
    new = str(manifest.get("version", "0.0.0")).strip()
    if parse_version(new) <= parse_version(cur):
        log("You have the newest version (%s)." % cur)
        U("ok", "You have the newest version (%s)." % cur)
        return
    notes = [str(x) for x in (manifest.get("notes") or [])]
    log("")
    log("A new version is available: %s  (you have %s)" % (new, cur))
    for line in notes:
        log("  - " + line)
    if args.check:
        return
    from_app = bool(getattr(args, "from_app", False) and getattr(args, "install", False))
    if from_app and not args.dry_run and settings["mode"] != "auto":
        log("Installing version %s: started with the update button in the app (update_settings.json stays '%s')." % (new, settings["mode"]))
    elif not args.dry_run and settings["mode"] == "ask" and not ask_user(new, cur, notes):
        log("Update skipped. Starting the version you have.")
        U("skip", "Update to %s skipped - starting the version you have (%s)." % (new, cur), lines=notes)
        return
    U("running", "Updating to version %s ..." % new, lines=notes)
    if install_mode() == "exe":
        exe_update(args, settings, manifest, new)
        return
    if release is None:
        try:
            release = read_release(download_zip(settings, manifest))
        except Exception as e:
            log("%s. Starting the version you have." % e)
            U("error", "Could not download the update (%s) - starting the version you have." % short(e), lines=notes)
            return
    got = release.get("VERSION", b"").decode("utf-8", "replace").strip()
    if not ("app.py" in release and "polisher.py" in release):
        log("The downloaded file does not look like Novel Polisher - update cancelled.")
        U("error", "The downloaded file does not look like Novel Polisher - update cancelled.", lines=notes)
        return
    if got and parse_version(got) != parse_version(new):
        log("The download is version %s, not %s (GitHub may still be updating) - update cancelled for now." % (got, new))
        U("error", "GitHub is still updating (it has %s, expected %s) - try again in a few minutes." % (got, new), lines=notes)
        return
    plan = make_plan(release)
    log("")
    log("What the update changes:" if not args.dry_run else "DRY RUN - what the update would change:")
    print_plan(plan)
    if args.dry_run:
        log("DRY RUN finished - nothing was changed.")
        return
    if apply_update(release, plan, new):
        log("UPDATE OK - Novel Polisher is now version %s." % new)
        U("ok", "Updated to version %s." % new, lines=notes)
    else:
        log("UPDATE FAILED - your old version was put back and still works.")
        U("error", "The update failed - your old version was put back and still works.", lines=notes)


def start_app():
    port = os.environ.get("POLISHER_PORT", "5050")
    os.environ["POLISHER_PORT"] = port
    log("Novel Polisher: open http://127.0.0.1:%s" % port)
    try:
        return subprocess.call([sys.executable, str(APP_DIR / "app.py")], cwd=str(APP_DIR))
    except KeyboardInterrupt:
        return 0


def main():
    ap = argparse.ArgumentParser(description="Novel Polisher launcher: setup page (Ollama, model, voice files), updates, start")
    ap.add_argument("--dry-run", action="store_true", help="show what an update would change; change nothing, do not start the app")
    ap.add_argument("--from-zip", metavar="FILE", help="use a local release zip instead of downloading from GitHub")
    ap.add_argument("--no-start", action="store_true", help="do not start Novel Polisher afterwards")
    ap.add_argument("--check", action="store_true", help="only check for a newer version")
    ap.add_argument("--console", action="store_true", help="no setup page: only update and start, in this window (old behaviour)")
    ap.add_argument("--dir", metavar="FOLDER", help="the Novel Polisher folder to update (default: this program's folder)")
    # 1.3.7: started by the update button inside the app
    ap.add_argument("--from-app", action="store_true",
                    help="started by the update button in the app: wait until the app has closed, then update and start it again")
    ap.add_argument("--install", action="store_true",
                    help="with --from-app: install the update without asking (the click in the app is the answer), this run only")
    guard_streams()     # windowed Updater.exe: stdout/stderr/stdin can be None
    args = ap.parse_args()
    if args.dir:
        set_app_dir(args.dir)
    mode = install_mode()
    if not mode:
        msg = "No Novel Polisher was found in %s. Put %s next to NovelPolisher.exe (or app.py)." % (APP_DIR, "Updater.exe" if FROZEN else "updater.py")
        if FROZEN and not _has_console_streams():
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, msg, "Novel Polisher", 0x10)
            except Exception:
                pass
        else:
            print(msg)
            if FROZEN:
                wait_enter()
        return 1
    cleanup_old_updater()
    settings = load_settings()
    port = int(os.environ.get("POLISHER_PORT", "5050") or 5050)
    if args.from_app and not (args.dry_run or args.check):
        wait_for_app_exit(port)
    elif port_in_use(port) and not (args.dry_run or args.check):
        log("Novel Polisher already seems to be open (port %d is in use), so nothing is updated or started now." % port)
        try:
            webbrowser.open("http://127.0.0.1:%d" % port)
            log("Opened it in the browser. To update, quit Novel Polisher first (right-click its icon by the clock, then Quit).")
            if FROZEN:
                time.sleep(4)
        except Exception:
            pass
        return 1
    # the setup page is the normal way; the flags below are for testing and keep the old console behaviour
    if not (args.dry_run or args.check or args.from_zip or args.no_start or args.console):
        rc = run_gui(args, settings, mode, port)
        if rc is not None:
            return rc
        ensure_console()        # windowed Updater.exe: the fallback flow needs a window to print in and ask
        log("The browser could not be opened - continuing in this window instead.")
    else:
        ensure_console()        # windowed Updater.exe started with --console / --check / --dry-run ...
    log_size = LOG_PATH.stat().st_size if LOG_PATH.is_file() else 0   # to see later whether an update ran
    if settings["mode"] == "off" and not (args.dry_run or args.check or args.from_zip or (args.from_app and args.install)):
        log("Update check is off (update_settings.json).")
    else:
        try:
            check_and_update(args, settings)
        except Exception as e:      # an updater problem must never stop the app from starting
            log("Updater problem: %s. Starting the version you have." % e)
    has_voice = (APP_DIR / "tts_models" / "kokoro-v1.0.onnx").exists()
    if not has_voice and ((APP_DIR / "listen.py").exists() if mode == "source" else detect_variant(settings)[0] == "listen"):
        log("Note: the Listen tab's voice model (tts_models\\kokoro-v1.0.onnx + voices-v1.0.bin) is not installed. "
            "Start without --console to download it from the setup page.")
    if args.dry_run or args.check or args.no_start:
        return 0
    if mode == "exe":
        updated = LOG_PATH.is_file() and b"UPDATE" in LOG_PATH.read_bytes()[log_size:]
        return start_exe(updated)
    return start_app()


if __name__ == "__main__":
    sys.exit(main() or 0)
