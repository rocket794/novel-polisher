"""audiobook.py - Export audiobook (1.4.0).

Renders polished chapters with the Listen tab's voice (Kokoro, the same text steps, voice, speed, pause and
pronunciation rows as Listen) and writes M4B audiobook files: AAC audio in MP4 with one chapter mark per novel chapter,
title/author tags and the book cover when the project's EPUB has one.

Files (all inside the project folder, created only when used):
  audiobook/<Book> - Vol 01 (Ch 1-100).m4b      the audiobook volumes (+ a small .json next to each, for the player)
  audiobook/_cache/ch0001.m4a (+ .json)          each chapter's audio, so a stopped export continues where it stopped

ffmpeg does the AAC/MP4 work. It is not bundled (it would add ~100 MB to every download). The app uses ffmpeg on PATH
when there is one, otherwise it downloads a pinned build once (size and sha256 checked) and keeps only ffmpeg.exe in
<app>/tools/ (the updaters never touch that folder).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import polisher as P

FFMPEG_URL = "https://github.com/GyanD/codexffmpeg/releases/download/8.1/ffmpeg-8.1-essentials_build.zip"
FFMPEG_ZIP_SIZE = 108771139
FFMPEG_ZIP_SHA256 = "8748283d821613d930b0e7be685aaa9df4ca6f0ad4d0c42fd02622b3623463c6"
FFMPEG_MEMBER = "ffmpeg-8.1-essentials_build/bin/ffmpeg.exe"
SR = 24000
BITRATE = "64k"
CACHE_VERSION = 1
PER_VOL_DEFAULT = 100
MADE_BY = "Novel Polisher audiobook"

JOB = {"running": False, "stop": False, "slug": None, "phase": "", "done": 0, "total": 0, "chapter": None,
       "volume": "", "volumes": [], "error": "", "message": "", "started": None, "finished": None,
       "dl_bytes": 0, "dl_total": 0, "eta_seconds": None, "folder": ""}
_LOCK = threading.Lock()
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Stopped(Exception):
    pass


def log(msg):
    P.log_event("audiobook: " + msg)


# ---------------------------------------------------------------- ffmpeg
def tools_dir():
    return Path(P.APP_DIR) / "tools"


def find_ffmpeg():
    own = tools_dir() / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if own.is_file():
        return str(own)
    return shutil.which("ffmpeg")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _curl_exe():
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    exe = Path(root) / "System32" / "curl.exe"
    return str(exe) if exe.is_file() else None


def _download(url, dest):
    """Download to dest with progress in JOB; Windows' curl.exe first (Windows certificate store, like the launcher)."""
    JOB.update({"dl_bytes": 0, "dl_total": FFMPEG_ZIP_SIZE})
    curl = _curl_exe() if os.name == "nt" else None
    if curl:
        proc = subprocess.Popen([curl, "-L", "--fail", "--silent", "--show-error", "--retry", "2", "-o", str(dest), url],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NOWIN)
        while proc.poll() is None:
            if JOB["stop"]:
                proc.kill()
                raise Stopped()
            try:
                JOB["dl_bytes"] = dest.stat().st_size
            except OSError:
                pass
            time.sleep(0.5)
        if proc.returncode != 0:
            err = proc.stderr.read().decode("utf-8", "replace")[:200] if proc.stderr else ""
            raise OSError("download failed (curl %s) %s" % (proc.returncode, err))
        return
    req = urllib.request.Request(url, headers={"User-Agent": "NovelPolisher"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
        while True:
            if JOB["stop"]:
                raise Stopped()
            block = r.read(256 * 1024)
            if not block:
                break
            f.write(block)
            JOB["dl_bytes"] += len(block)


def install_ffmpeg():
    """Download the pinned ffmpeg zip once, check size + sha256, keep only ffmpeg.exe in tools/."""
    if os.name != "nt":
        raise RuntimeError("ffmpeg was not found - install it with your package manager (for example: apt install ffmpeg)")
    td = tools_dir()
    td.mkdir(parents=True, exist_ok=True)
    part = td / "ffmpeg-download.zip.part"
    try:
        log("downloading ffmpeg (%d MB) from %s" % (FFMPEG_ZIP_SIZE // (1024 * 1024), FFMPEG_URL))
        _download(FFMPEG_URL, part)
        size = part.stat().st_size
        if size != FFMPEG_ZIP_SIZE:
            raise OSError("ffmpeg download has the wrong size (%d bytes, expected %d)" % (size, FFMPEG_ZIP_SIZE))
        got = _sha256_file(part)
        if got.lower() != FFMPEG_ZIP_SHA256:
            raise OSError("ffmpeg download failed the sha256 check (%s...)" % got[:12])
        tmp = td / "ffmpeg.exe.tmp"
        with zipfile.ZipFile(str(part)) as z, z.open(FFMPEG_MEMBER) as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)
        os.replace(str(tmp), str(td / "ffmpeg.exe"))
        log("ffmpeg installed in %s (sha256 of the download checked)" % td)
    finally:
        for f in (part, td / "ffmpeg.exe.tmp"):
            try:
                if f.exists():
                    f.unlink()
            except OSError:
                pass
    return str(td / "ffmpeg.exe")


def _run_ffmpeg(args, data=None):
    exe = find_ffmpeg()
    if not exe:
        raise RuntimeError("ffmpeg is missing")
    r = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y"] + args, input=data,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=_NOWIN)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg failed: %s" % r.stderr.decode("utf-8", "replace").strip()[-400:])


# ---------------------------------------------------------------- helpers
def book_dir(slug):
    return P.pdir(slug) / "audiobook"


def cache_dir(slug):
    return book_dir(slug) / "_cache"


def _listen():
    """The Listen module, or None in the plain version (no text-to-speech there)."""
    try:
        import listen
        return listen
    except Exception:
        return None


def availability():
    L = _listen()
    if L is None:
        return {"ok": False, "reason": "plain", "error": "The audiobook needs the Listen version of Novel Polisher (it uses the Listen voice)."}
    st = L.engine_status()
    if not st.get("ok"):
        return {"ok": False, "reason": "engine", "error": st.get("error") or "the speech engine is not ready"}
    return {"ok": True, "ffmpeg": bool(find_ffmpeg()), "ffmpeg_download_mb": FFMPEG_ZIP_SIZE // (1024 * 1024)}


def safe_name(s, n=80):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(s or "")).strip().rstrip(". ")
    s = re.sub(r"\s+", " ", s)
    return (s[:n].rstrip(". ") or "Book")


def _meta_escape(s):
    return re.sub(r"([=;#\\\n])", r"\\\1", str(s or ""))


def _cover(slug):
    """(bytes, ext) of the cover image in the project's source.epub, or (None, None)."""
    src = P.pdir(slug) / "source.epub"
    if not src.is_file():
        return None, None
    try:
        with zipfile.ZipFile(str(src)) as z:
            names = set(z.namelist())
            cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
            m = re.search(r'full-path="([^"]+)"', cont)
            if not m:
                return None, None
            opf_path = m.group(1)
            opf = z.read(opf_path).decode("utf-8", "replace")
            base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
            items = []
            for tag in re.findall(r"<(?:\w+:)?item\b[^>]*>", opf):
                a = dict(re.findall(r'([\w:-]+)="([^"]*)"', tag))
                items.append(a)
            href = None
            for a in items:
                if "cover-image" in a.get("properties", ""):
                    href = a.get("href")
            if not href:
                mm = re.search(r'<(?:\w+:)?meta\b[^>]*name="cover"[^>]*content="([^"]+)"', opf) or \
                    re.search(r'<(?:\w+:)?meta\b[^>]*content="([^"]+)"[^>]*name="cover"', opf)
                if mm:
                    href = next((a.get("href") for a in items if a.get("id") == mm.group(1)), None)
            if not href:
                href = next((a.get("href") for a in items if "cover" in (a.get("id", "") + a.get("href", "")).lower()
                             and a.get("media-type", "").startswith("image/")), None)
            if not href:
                return None, None
            from urllib.parse import unquote
            path = base + unquote(href)
            parts = []
            for p in path.split("/"):
                if p == "..":
                    if parts:
                        parts.pop()
                elif p and p != ".":
                    parts.append(p)
            path = "/".join(parts)
            if path not in names:
                return None, None
            data = z.read(path)
            if data[:3] == b"\xff\xd8\xff":
                return data, "jpg"
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                return data, "png"
    except Exception as e:
        log("no cover (%s)" % e)
    return None, None


def settings_from_listen(slug):
    L = _listen()
    st = L.load_state(slug)
    return {"voice": st["voice"], "speed": float(st["speed"]), "pause": float(st.get("pause") or 0),
            "auto_names": bool(st.get("auto_names", True))}


def _chapter_plan(L, slug, num, st):
    title, paras = L.chapter_paras(slug, num, st.get("mode"))
    items = []
    for text in paras:
        if L._SKIP_SPEECH.match(text) or P.is_ellipsis_line(text):
            items.append(None)                      # Listen plays 0.6 s of silence for these
        else:
            items.append(L.speak_text(slug, text, st["auto_names"]))
    key = hashlib.sha1(json.dumps([CACHE_VERSION, st["voice"], st["speed"], st["pause"], items],
                                  ensure_ascii=False).encode("utf-8")).hexdigest()
    return title, items, key


def _render_pcm(L, items, st):
    """Exactly what Listen plays: each paragraph with its tail padding, then the chosen pause."""
    import numpy as np
    k = L.get_engine()
    voice, speed = st["voice"], st["speed"]
    lang = "en-gb" if voice.startswith("b") else "en-us"
    gap = np.zeros(int(SR * st["pause"]), dtype="float32")
    parts = []
    for idx, text in enumerate(items):
        if JOB["stop"]:
            raise Stopped()
        if text is None:
            x = np.zeros(int(SR * 0.6), dtype="float32")
        else:
            with L._SYN_LOCK:
                samples, sr = k.create(text, voice=voice, speed=speed, lang=lang)
            x = L.pad_tail(samples, sr)
            if sr != SR:                            # Kokoro is 24 kHz; resample just in case
                n = int(round(len(x) * SR / float(sr)))
                x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype("float32")
        parts.append(x)
        if idx < len(items) - 1 and gap.size:
            parts.append(gap)
    x = np.concatenate(parts) if parts else np.zeros(SR, dtype="float32")
    return (np.clip(x, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def _chapter_audio(L, slug, num, st):
    """Cached chapter m4a: returns (path, seconds, title, rendered_now)."""
    title, items, key = _chapter_plan(L, slug, num, st)
    cd = cache_dir(slug)
    cd.mkdir(parents=True, exist_ok=True)
    audio, meta = cd / ("ch%04d.m4a" % num), cd / ("ch%04d.json" % num)
    old = P.read_json(meta, {}) or {}
    if audio.is_file() and old.get("key") == key and old.get("seconds"):
        return audio, float(old["seconds"]), title, False
    pcm = _render_pcm(L, items, st)
    tmp = cd / ("ch%04d.tmp.m4a" % num)
    _run_ffmpeg(["-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", "pipe:0", "-c:a", "aac", "-b:a", BITRATE,
                 "-f", "mp4", str(tmp)], data=pcm)
    os.replace(str(tmp), str(audio))
    seconds = len(pcm) / 2.0 / SR
    P.write_json(meta, {"key": key, "seconds": round(seconds, 3), "title": title, "made": time.strftime("%Y-%m-%d %H:%M:%S")})
    return audio, seconds, title, True


def plan_volumes(slug, ch_from=None, ch_to=None, per_vol=PER_VOL_DEFAULT, mode=None):
    """Volumes are fixed blocks of chapter numbers (Vol 1 = chapters 1..N, Vol 2 = N+1..2N, ...) so a later export with
    more chapters only replaces the last volume. Only polished chapters inside the chosen range are included."""
    L = _listen()
    chs = L.done_chapters(slug, mode) if L else []
    lo = int(ch_from) if ch_from else 1
    hi = int(ch_to) if ch_to else 10 ** 9
    chs = [c for c in chs if lo <= c["num"] <= hi]
    vols = {}
    for c in chs:
        vols.setdefault((c["num"] - 1) // per_vol + 1, []).append(c)
    return [{"vol": v, "chapters": vols[v]} for v in sorted(vols)]


def volume_name(book, vol, chapters):
    return "%s - Vol %02d (Ch %d-%d).m4b" % (safe_name(book), vol, chapters[0]["num"], chapters[-1]["num"])


def list_volumes(slug):
    out = []
    d = book_dir(slug)
    if d.is_dir():
        for f in sorted(d.glob("*.m4b")):
            side = P.read_json(f.with_suffix(".json"), {}) or {}
            out.append({"file": f.name, "size": f.stat().st_size, "vol": side.get("vol"),
                        "chapters": len(side.get("chapters") or []), "seconds": side.get("seconds")})
    return out


# ---------------------------------------------------------------- the job
def status(slug=None):
    with _LOCK:
        st = dict(JOB)
    st["volumes"] = list(st.get("volumes") or [])
    if slug:
        st["folder"] = str(book_dir(slug))
        st["files"] = list_volumes(slug)
        st["mine"] = st.get("slug") == slug
        try:
            st["listen"] = settings_from_listen(slug) if _listen() else None
            st["original"] = _listen().use_original(slug) if _listen() else False
        except Exception:
            st["listen"] = None
    st["available"] = availability()
    return st


def stop():
    with _LOCK:
        if JOB["running"]:
            JOB["stop"] = True
            JOB["message"] = "Stopping..."


def start(slug, ch_from=None, ch_to=None, per_vol=PER_VOL_DEFAULT, allow_download=False, fill=False):
    av = availability()
    if not av["ok"]:
        raise RuntimeError(av["error"])
    if not find_ffmpeg() and not allow_download:
        raise RuntimeError("ffmpeg_needed")
    per_vol = max(1, min(int(per_vol or PER_VOL_DEFAULT), 2000))
    L = _listen()
    # 1.4.0: "Read the original text" (book setting) = every chapter from the original; otherwise polished chapters,
    # and with fill the original text for the chapters that are not polished yet
    mode = "original" if L.use_original(slug) else ("fill" if fill else "polished")
    vols = plan_volumes(slug, ch_from, ch_to, per_vol, mode)
    if not vols:
        raise RuntimeError("no chapters to read in that range" if mode != "polished" else "no polished chapters in that range")
    with _LOCK:
        if JOB["running"]:
            raise RuntimeError("an audiobook export is already running")
        JOB.update({"running": True, "stop": False, "slug": slug, "phase": "starting", "done": 0,
                    "total": sum(len(v["chapters"]) for v in vols), "chapter": None, "volume": "", "volumes": [],
                    "error": "", "message": "", "started": time.strftime("%Y-%m-%d %H:%M:%S"), "finished": None,
                    "dl_bytes": 0, "dl_total": 0, "eta_seconds": None, "folder": str(book_dir(slug))})
    threading.Thread(target=_run, args=(slug, vols, per_vol, mode), name="audiobook", daemon=True).start()
    return status(slug)


def _run(slug, vols, per_vol, mode="polished"):
    L = _listen()
    try:
        proj = P.load_project(slug) or {}
        book = proj.get("title") or slug
        author = proj.get("author") or ""
        st = settings_from_listen(slug)
        st["mode"] = mode
        log("export started for %s: %d chapters in %d volume(s), %s text, voice %s, speed %s, pause %s s, %d per volume"
            % (slug, JOB["total"], len(vols), mode, st["voice"], st["speed"], st["pause"], per_vol))
        if not find_ffmpeg():
            JOB.update({"phase": "ffmpeg", "message": "Downloading ffmpeg (one time only)..."})
            install_ffmpeg()
        bd = book_dir(slug)
        bd.mkdir(parents=True, exist_ok=True)
        cover, ext = _cover(slug)
        cover_path = None
        if cover:
            cover_path = cache_dir(slug) / ("cover." + ext)
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            cover_path.write_bytes(cover)
        rendered, render_time = 0, 0.0
        for v in vols:
            name = volume_name(book, v["vol"], v["chapters"])
            JOB.update({"phase": "render", "volume": name})
            parts, chapter_marks, t = [], [], 0.0
            for c in v["chapters"]:
                if JOB["stop"]:
                    raise Stopped()
                JOB.update({"chapter": c["num"], "message": "Chapter %d: %s" % (c["num"], c["title"])})
                t0 = time.time()
                path, secs, title, fresh = _chapter_audio(L, slug, c["num"], st)
                if fresh:
                    rendered += 1
                    render_time += time.time() - t0
                    left = JOB["total"] - JOB["done"] - 1
                    JOB["eta_seconds"] = int(render_time / rendered * left)
                parts.append(path)
                label = "Chapter %d: %s" % (c["num"], title) if title else "Chapter %d" % c["num"]
                chapter_marks.append({"num": c["num"], "title": label, "start": round(t, 3), "end": round(t + secs, 3)})
                t += secs
                JOB["done"] += 1
            JOB.update({"phase": "volume", "message": "Writing %s" % name})
            _write_volume(slug, bd, name, v["vol"], per_vol, book, author, parts, chapter_marks, cover_path)
            JOB["volumes"].append(name)
        _cleanup_stale(bd, per_vol, [volume_name(book, v["vol"], v["chapters"]) for v in vols])
        JOB.update({"phase": "done", "message": "Finished: %d volume(s) in %s" % (len(vols), bd), "eta_seconds": 0})
        log("export finished for %s (%d chapters rendered now, the rest from the cache)" % (slug, rendered))
    except Stopped:
        JOB.update({"phase": "stopped", "message": "Stopped. Start again to continue - finished chapters are kept."})
        log("export stopped for %s at %d/%d chapters" % (slug, JOB["done"], JOB["total"]))
    except Exception as e:
        JOB.update({"phase": "error", "error": str(e)[:400], "message": "Problem: %s" % str(e)[:300]})
        log("export failed for %s: %s" % (slug, e))
        try:
            import traceback
            P.log_event(traceback.format_exc()[-1500:])
        except Exception:
            pass
    finally:
        JOB.update({"running": False, "stop": False, "finished": time.strftime("%Y-%m-%d %H:%M:%S")})


def _write_volume(slug, bd, name, vol, per_vol, book, author, parts, marks, cover_path):
    out = bd / name
    side_path = out.with_suffix(".json")
    key = hashlib.sha1(json.dumps([[str(p.name), (P.read_json(p.with_suffix(".json"), {}) or {}).get("key")] for p in parts]
                                  + [str(cover_path and cover_path.stat().st_size), book, author]).encode("utf-8")).hexdigest()
    old = P.read_json(side_path, {}) or {}
    if out.is_file() and old.get("key") == key:
        return
    cd = cache_dir(slug)
    lst = cd / "concat.txt"
    lst.write_text("".join("file '%s'\n" % str(p.resolve()).replace("\\", "/").replace("'", "'\\''") for p in parts),
                   encoding="utf-8")
    meta = [";FFMETADATA1", "title=" + _meta_escape("%s - Vol %02d" % (book, vol)), "album=" + _meta_escape(book),
            "artist=" + _meta_escape(author), "album_artist=" + _meta_escape(author), "genre=Audiobook",
            "track=%d" % vol, "comment=" + _meta_escape(MADE_BY)]
    for m in marks:
        meta += ["[CHAPTER]", "TIMEBASE=1/1000", "START=%d" % int(m["start"] * 1000), "END=%d" % int(m["end"] * 1000),
                 "title=" + _meta_escape(m["title"])]
    mf = cd / "chapters.txt"
    mf.write_text("\n".join(meta) + "\n", encoding="utf-8")
    tmp = bd / (name + ".part")
    args = ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(mf)]
    if cover_path:
        args += ["-i", str(cover_path)]
    args += ["-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
    if cover_path:
        args += ["-map", "2:v", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    args += ["-c:a", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    try:
        _run_ffmpeg(args)
        os.replace(str(tmp), str(out))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    P.write_json(side_path, {"made_by": MADE_BY, "slug": slug, "book": book, "author": author, "vol": vol,
                             "per_vol": per_vol, "file": name, "key": key, "seconds": round(marks[-1]["end"], 3),
                             "chapters": marks, "made": time.strftime("%Y-%m-%d %H:%M:%S")})
    log("wrote %s (%d chapters, %.1f MB)" % (name, len(marks), out.stat().st_size / 1048576.0))


def _cleanup_stale(bd, per_vol, keep):
    """Remove volumes this app made earlier that a new export replaced (same volume number with other chapters, or a
    different chapters-per-volume number). Files she put there herself (no sidecar from us) are never touched."""
    by_vol = {}
    for n in keep:
        side = P.read_json((bd / n).with_suffix(".json"), {}) or {}
        by_vol[side.get("vol")] = n
    for side_path in bd.glob("*.json"):
        side = P.read_json(side_path, {}) or {}
        if side.get("made_by") != MADE_BY or side.get("file") in keep:
            continue
        if side.get("per_vol") != per_vol or side.get("vol") in by_vol:
            for f in (bd / str(side.get("file") or ""), side_path):
                try:
                    if f.is_file() and f.parent == bd:
                        f.unlink()
                except OSError:
                    pass
            log("removed the replaced volume %s" % side.get("file"))


def open_folder(slug):
    d = book_dir(slug)
    d.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(d))
    else:
        subprocess.Popen(["xdg-open", str(d)])
    return str(d)
