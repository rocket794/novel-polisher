"""portable_entry.py - frozen-aware launcher for the portable Novel Polisher.

Used only for the packaged NovelPolisher.exe. Live app files are never touched.
When frozen, user data (projects, uploads, exports) and prompts.json live NEXT TO the .exe,
while templates are bundled inside the .exe.

Since 1.3.4 the .exe is built without a console window (PyInstaller --windowed): the program runs in the
background and shows a small icon by the clock (tray) with "Open Novel Polisher" and "Quit".
Closing the browser tab does not stop it; "Quit" on the tray icon does.
Output goes to polisher.log next to the .exe, and fatal startup errors are shown in a message box.
Starting it a second time while it is already running just opens the page in the browser again.
"""
import ctypes
import io
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

DEFAULT_MODEL = os.environ.get("POLISHER_DEFAULT_MODEL") or "hf.co/mradermacher/Huihui-Mistral-Small-3.2-24B-Instruct-2506-abliterated-llamacppfixed-i1-GGUF:i1-Q4_K_S"
FROZEN = getattr(sys, "frozen", False)
APP_TITLE = "Novel Polisher"
LOG_NAME = "polisher.log"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 2

_LOG = {"file": None, "path": None, "size": 0}
_LOG_LOCK = threading.RLock()
_MUTEX = None


# ---------------------------------------------------------------- log file (there is no console any more)
class _LogStream(io.TextIOBase):
    """A text stream that writes to polisher.log (size-capped, keeps LOG_BACKUPS old copies)."""
    encoding = "utf-8"
    errors = "replace"

    def writable(self):
        return True

    def isatty(self):
        return False

    def fileno(self):
        f = _LOG["file"]
        if f is None:
            raise io.UnsupportedOperation("no log file")
        return f.fileno()

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        with _LOG_LOCK:
            f = _LOG["file"]
            if f is not None:
                try:
                    f.write(s)
                    f.flush()
                    _LOG["size"] += len(s.encode("utf-8", "replace"))
                    if _LOG["size"] > LOG_MAX_BYTES:
                        _rotate()
                except Exception:
                    pass
        return len(s)

    def flush(self):
        with _LOG_LOCK:
            f = _LOG["file"]
            if f is not None:
                try:
                    f.flush()
                except Exception:
                    pass


def _rotate():
    """Called with _LOG_LOCK held: polisher.log -> polisher.log.1 -> polisher.log.2."""
    try:
        _LOG["file"].close()
    except Exception:
        pass
    _LOG["file"] = None
    p = _LOG["path"]
    try:
        oldest = p.with_name(p.name + ".%d" % LOG_BACKUPS)
        if oldest.exists():
            oldest.unlink()
        for i in range(LOG_BACKUPS - 1, 0, -1):
            src = p.with_name(p.name + ".%d" % i)
            if src.exists():
                os.replace(src, p.with_name(p.name + ".%d" % (i + 1)))
        os.replace(p, p.with_name(p.name + ".1"))
    except OSError:
        pass
    try:
        _LOG["file"] = open(p, "a", encoding="utf-8", errors="replace")
        _LOG["size"] = p.stat().st_size
    except OSError:
        _LOG["file"] = None


def _setup_logging(home):
    """Send stdout/stderr to polisher.log next to the program. In a windowed .exe they are None."""
    path = home / LOG_NAME
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            _LOG["path"] = path
            _LOG["file"] = open(path, "a", encoding="utf-8")
            _rotate()
        else:
            _LOG["path"] = path
            _LOG["file"] = open(path, "a", encoding="utf-8", errors="replace")
            _LOG["size"] = path.stat().st_size
    except OSError:
        try:    # folder not writable: use the user's temp folder
            import tempfile
            path = Path(tempfile.gettempdir()) / LOG_NAME
            _LOG["path"] = path
            _LOG["file"] = open(path, "a", encoding="utf-8", errors="replace")
            _LOG["size"] = path.stat().st_size
        except OSError:
            _LOG["file"] = None
    stream = _LogStream()
    if FROZEN or sys.stdout is None:
        sys.stdout = stream
    if FROZEN or sys.stderr is None:
        sys.stderr = stream
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        import logging
        logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    except Exception:
        pass
    _say("")
    _say("==== %s started %s (pid %d) ====" % (APP_TITLE, time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()))


def _say(msg):
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(str(msg).encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def _message_box(text, error=True):
    """Show a Windows message box (there is no console to show errors in)."""
    if os.name != "nt":
        return
    try:
        flags = 0x10 if error else 0x40          # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, str(text), APP_TITLE, flags | 0x10000)   # MB_SETFOREGROUND
    except Exception:
        pass


def _log_hint():
    p = _LOG["path"]
    return "\n\nDetails are in %s" % (p if p else LOG_NAME)


# ---------------------------------------------------------------- one instance only
def _claim_single_instance(port):
    """Windows named mutex: True if this is the first instance, False if another one is already starting/running."""
    global _MUTEX
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        h = k32.CreateMutexW(None, False, "Local\\NovelPolisher-%d" % port)
        err = ctypes.get_last_error()
        if not h:
            return True
        _MUTEX = h
        return err != 183       # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _answers_as_polisher(port):
    """True if the program listening on the port is Novel Polisher (its start page has the title)."""
    try:
        req = urllib.request.Request("http://127.0.0.1:%d/" % port, headers={"User-Agent": "NovelPolisher-launcher"})
        with urllib.request.urlopen(req, timeout=3) as r:
            body = r.read(400000).decode("utf-8", "replace")
        return APP_TITLE in body
    except Exception:
        return False


def _open_page(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


# ---------------------------------------------------------------- tray icon
def _tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=12, fill=(62, 74, 160, 255))
    d.polygon([(12, 18), (30, 14), (30, 50), (12, 54)], fill=(250, 248, 240, 255))      # left page
    d.polygon([(52, 18), (34, 14), (34, 50), (52, 54)], fill=(250, 248, 240, 255))      # right page
    for y in (24, 31, 38):
        d.line((16, y + 1, 27, y - 1), fill=(120, 120, 150, 255), width=2)
        d.line((37, y - 1, 48, y + 1), fill=(120, 120, 150, 255), width=2)
    return img


def _run_tray(url, stop_server):
    """Show the tray icon until "Quit" is chosen. Returns False if the tray could not be started."""
    try:
        import pystray
    except Exception as e:
        _say("Tray icon not available (%s); running without it." % e)
        return False

    def on_open(icon, item):
        _open_page(url)

    def on_quit(icon, item):
        _say("Quit chosen from the tray icon.")
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open Novel Polisher", on_open, default=True),
        pystray.MenuItem("Quit", on_quit),
    )
    try:
        icon = pystray.Icon("NovelPolisher", _tray_image(), APP_TITLE + " - running (right-click to open or quit)", menu)
        icon.run()
    except Exception:
        _say("Tray icon failed:\n" + traceback.format_exc())
        return False
    stop_server()
    return True


def main():
    import polisher as P
    import app as A

    if FROZEN:
        home = Path(sys.executable).resolve().parent
    else:
        home = Path(__file__).resolve().parent
    _setup_logging(home)

    if FROZEN:
        P.APP_DIR = home
        P.PROJECTS_DIR = home / "projects"
        P.EXPORTS_DIR = home / "exports"
        P.UPLOADS_DIR = home / "uploads"
        P.PROMPTS_PATH = home / "prompts.json"
        A.app.template_folder = str(Path(sys._MEIPASS) / "templates")

        if not P.PROMPTS_PATH.exists():
            raise FileNotFoundError("prompts.json was not found next to NovelPolisher.exe (%s). "
                                    "Put the prompts.json file from the package in the same folder as the .exe." % home)

        # New books start with the preferred model instead of an empty choice.
        _orig_defaults = P.default_settings

        def _defaults_with_model():
            d = _orig_defaults()
            if not d.get("model") and DEFAULT_MODEL:
                d["model"] = DEFAULT_MODEL
            return d

        P.default_settings = _defaults_with_model

    port = int(os.environ.get("POLISHER_PORT", "5050"))
    url = "http://127.0.0.1:%d" % port

    # Already running? Then just show the page again and leave quietly.
    first = _claim_single_instance(port)
    if not first or _port_open(port):
        for _ in range(40):                      # the first instance may still be starting
            if _answers_as_polisher(port):
                _say("Novel Polisher is already running - opening %s in the browser." % url)
                _open_page(url)
                return 0
            if first and _port_open(port):
                break                            # something else is on the port
            if not _port_open(port) and first:
                break
            time.sleep(0.25)
        if _port_open(port):
            if _answers_as_polisher(port):
                _say("Novel Polisher is already running - opening %s in the browser." % url)
                _open_page(url)
                return 0
            raise OSError("Port %d is used by another program, so Novel Polisher cannot start. "
                          "Close that program and try again." % port)
        if not first:
            # another instance holds the mutex but never opened the port
            raise OSError("Novel Polisher seems to be starting already, but it does not answer on port %d. "
                          "Wait a moment and try again, or end NovelPolisher.exe in Task Manager." % port)

    for d in (P.PROJECTS_DIR, P.EXPORTS_DIR, P.UPLOADS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    from werkzeug.serving import make_server
    try:
        server = make_server("127.0.0.1", port, A.app, threaded=True)
    except OSError as e:
        if _answers_as_polisher(port):
            _say("Novel Polisher is already running - opening %s in the browser." % url)
            _open_page(url)
            return 0
        raise OSError("Novel Polisher could not open port %d (%s)." % (port, e))
    except SystemExit:
        # werkzeug calls sys.exit(1) when the port cannot be bound
        if _answers_as_polisher(port):
            _say("Novel Polisher is already running - opening %s in the browser." % url)
            _open_page(url)
            return 0
        raise OSError("Novel Polisher could not open port %d. Another program may be using it." % port)

    srv_thread = threading.Thread(target=server.serve_forever, name="polisher-server", daemon=True)
    srv_thread.start()
    _say("Novel Polisher is running at %s. It shows an icon by the clock; right-click it to open or quit." % url)

    if FROZEN and not os.environ.get("POLISHER_NO_BROWSER"):      # the launcher's setup page opens the browser itself
        threading.Timer(1.0, lambda: _open_page(url)).start()

    def stop_server():
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    if not _run_tray(url, stop_server):
        # no tray: keep serving until the process is ended
        try:
            while srv_thread.is_alive():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        stop_server()
    _say("Novel Polisher stopped %s." % time.strftime("%Y-%m-%d %H:%M:%S"))
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except BaseException as e:
        if isinstance(e, KeyboardInterrupt):
            sys.exit(0)
        if isinstance(e, SystemExit):
            raise
        try:
            _say(traceback.format_exc())
            _say("Novel Polisher could not start: %s" % e)
        except Exception:
            pass
        _message_box("Novel Polisher could not start.\n\n%s%s" % (e, _log_hint()))
        sys.exit(1)
    sys.exit(rc or 0)
