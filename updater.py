#!/usr/bin/env python3
"""Novel Polisher launcher with auto-update from GitHub (standard library only).

Started by update_and_run.bat. On start it:
  1. reads update_settings.json (mode: "ask" | "auto" | "off"; created with defaults if missing),
  2. checks version.json on GitHub (no login, short timeout; continues offline if unreachable),
  3. if a newer version exists: shows what is new, downloads that version's zip, backs up the
     current code files to _backups/update_<version>_<time>/, replaces only the program's code files
     and merges prompts.json so your own prompt edits are kept,
  4. starts Novel Polisher (app.py) the same way run.bat does.

Never touched: projects/, uploads/, exports/, tts_models/, listen_env/, _backups/, update_settings.json.

Options (for testing):  --dry-run   show what would happen, change nothing, do not start the app
                        --from-zip FILE   use a local release zip instead of downloading
                        --no-start  do not start the app afterwards
                        --check     only check and print the versions
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = APP_DIR / "update_settings.json"
LOG_PATH = APP_DIR / "updater.log"
BASE_DIR = APP_DIR / "_update_base"          # shipped copies of the installed version (for merging)
VERSION_PATH = APP_DIR / "VERSION"

DEFAULT_SETTINGS = {
    "_about": "Novel Polisher updates. mode: ask = ask before installing (default), auto = install without asking, off = never check.",
    "mode": "ask",
    "repo": "rocket794/novel-polisher",
    "branch": "main",
    "timeout_seconds": 6,
}

# Folders and files the updater never writes to or deletes.
PROTECTED_DIRS = {"projects", "uploads", "exports", "tts_models", "listen_env", "_backups", "_update_base",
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


def http_get(url, timeout, limit=MAX_ZIP_BYTES):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("download is too large")
    return data


def current_version():
    v = read_text(VERSION_PATH).strip()
    return v or "0.0.0"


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


# ---------------------------------------------------------------- main flow
def ask_user(new_version):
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
    log("Novel Polisher %s - checking for updates..." % cur)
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
            return
    new = str(manifest.get("version", "0.0.0")).strip()
    if parse_version(new) <= parse_version(cur):
        log("You have the newest version (%s)." % cur)
        return
    log("")
    log("A new version is available: %s  (you have %s)" % (new, cur))
    for line in manifest.get("notes", []) or []:
        log("  - " + str(line))
    if args.check:
        return
    if not args.dry_run and settings["mode"] == "ask" and not ask_user(new):
        log("Update skipped. Starting the version you have.")
        return
    if release is None:
        try:
            release = read_release(download_zip(settings, manifest))
        except Exception as e:
            log("%s. Starting the version you have." % e)
            return
    got = release.get("VERSION", b"").decode("utf-8", "replace").strip()
    if not ("app.py" in release and "polisher.py" in release):
        log("The downloaded file does not look like Novel Polisher - update cancelled.")
        return
    if got and parse_version(got) != parse_version(new):
        log("The download is version %s, not %s (GitHub may still be updating) - update cancelled for now." % (got, new))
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
    else:
        log("UPDATE FAILED - your old version was put back and still works.")


def start_app():
    port = os.environ.get("POLISHER_PORT", "5050")
    os.environ["POLISHER_PORT"] = port
    log("Novel Polisher: open http://127.0.0.1:%s" % port)
    try:
        return subprocess.call([sys.executable, str(APP_DIR / "app.py")], cwd=str(APP_DIR))
    except KeyboardInterrupt:
        return 0


def main():
    ap = argparse.ArgumentParser(description="Novel Polisher launcher and updater")
    ap.add_argument("--dry-run", action="store_true", help="show what an update would change; change nothing, do not start the app")
    ap.add_argument("--from-zip", metavar="FILE", help="use a local release zip instead of downloading from GitHub")
    ap.add_argument("--no-start", action="store_true", help="do not start Novel Polisher afterwards")
    ap.add_argument("--check", action="store_true", help="only check for a newer version")
    args = ap.parse_args()
    settings = load_settings()
    port = int(os.environ.get("POLISHER_PORT", "5050") or 5050)
    if port_in_use(port) and not (args.dry_run or args.check):
        log("Novel Polisher already seems to be open (port %d is in use). Close its window first, then start it again." % port)
        return 1
    if settings["mode"] == "off" and not (args.dry_run or args.check or args.from_zip):
        log("Update check is off (update_settings.json).")
    else:
        try:
            check_and_update(args, settings)
        except Exception as e:      # an updater problem must never stop the app from starting
            log("Updater problem: %s. Starting the version you have." % e)
    if (APP_DIR / "listen.py").exists() and not (APP_DIR / "tts_models" / "kokoro-v1.0.onnx").exists():
        log("Note: the Listen tab's voice model (tts_models\\kokoro-v1.0.onnx + voices-v1.0.bin) is not installed. "
            "It is a separate one-time download and is not part of the updates.")
    if args.dry_run or args.check or args.no_start:
        return 0
    return start_app()


if __name__ == "__main__":
    sys.exit(main() or 0)
