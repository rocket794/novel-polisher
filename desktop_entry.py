"""desktop_entry.py - launcher for Novel Polisher without a console window (tray icon by the clock).

Used by the packaged NovelPolisher.exe (via portable_entry.py) and, since 1.3.5, by the source install
(app.py started with pythonw, or from run.bat / the launcher). Live app files are never touched.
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
import subprocess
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
    no_console = FROZEN or sys.stdout is None or os.environ.get("POLISHER_BACKGROUND") == "1"
    if no_console:
        sys.stdout = stream
    if FROZEN or sys.stderr is None or os.environ.get("POLISHER_BACKGROUND") == "1":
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
        # 1.3.9: no log line for every page refresh, and no phonemizer "words count mismatch" warnings
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        logging.getLogger("phonemizer").setLevel(logging.ERROR)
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


def _open_player(url):
    """1.4.0: the audiobook player in its own small window (Edge app window), else a browser tab."""
    try:
        import player
        if player.open_window(url.rstrip("/") + "/player"):
            return
    except Exception:
        pass
    _open_page(url.rstrip("/") + "/player")


# ---------------------------------------------------------------- tray icon (Windows, ctypes only - no extra packages needed)
# 1.3.5: was pystray + Pillow. The source install on the user's PC runs with listen_env, which has neither,
# so the tray is drawn and shown with the Windows API directly. Works the same in the .exe and the source install.
if os.name == "nt":
    import ctypes.wintypes as wt

    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                    ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR)]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                    ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", wt.WCHAR * 128),
                    ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", wt.WCHAR * 256),
                    ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64), ("dwInfoFlags", wt.DWORD),
                    ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wt.HICON)]

    class _ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
                    ("hbmMask", wt.HBITMAP), ("hbmColor", wt.HBITMAP)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                    ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                    ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD)]


def _icon_pixels(size=32):
    """Draw the small book icon: BGRA bytes, top-down rows."""
    bg = (160, 74, 62, 255)          # B, G, R, A
    page = (240, 248, 250, 255)
    line = (150, 120, 120, 255)
    clear = (0, 0, 0, 0)
    s = size / 64.0
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            fx, fy = (x + 0.5) / s, (y + 0.5) / s
            # rounded square background
            cx = min(max(fx, 16), 48)
            cy = min(max(fy, 16), 48)
            inside = 4 <= fx <= 60 and 4 <= fy <= 60 and (fx - cx) ** 2 + (fy - cy) ** 2 <= 12 ** 2
            col = bg if inside else clear
            if inside:
                # two pages, outer edge y from 18 to 54, spine at x=32
                if 12 <= fx <= 52 and 15 <= fy <= 53:
                    col = page
                if 31 <= fx <= 33 and 14 <= fy <= 51:
                    col = bg
                for ly in (24, 31, 38):
                    if abs(fy - ly) <= 1.2 and (16 <= fx <= 27 or 37 <= fx <= 48):
                        col = line
            row += bytes(col)
        rows.append(bytes(row))
    return b"".join(rows)


def _create_icon(size=32):
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = size
    bmi.biHeight = -size          # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0         # BI_RGB
    bits = ctypes.c_void_p()
    gdi32.CreateDIBSection.restype = wt.HBITMAP
    gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
    hbm_color = gdi32.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not hbm_color or not bits:
        return None
    px = _icon_pixels(size)
    ctypes.memmove(bits, px, len(px))
    gdi32.CreateBitmap.restype = wt.HBITMAP
    gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p]
    hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
    info = _ICONINFO(True, 0, 0, hbm_mask, hbm_color)
    user32.CreateIconIndirect.restype = wt.HICON
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
    hicon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteObject(hbm_color)
    gdi32.DeleteObject(hbm_mask)
    return hicon


class _WinTray:
    WM_TRAY = 0x8000 + 20          # WM_APP + 20
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202
    WM_COMMAND = 0x0111
    WM_CLOSE = 0x0010
    WM_DESTROY = 0x0002

    def __init__(self, url):
        self.url = url
        self.quit = False
        self.hwnd = None
        self.hicon = None
        self.nid = None
        self._proc = _WNDPROC(self._wndproc)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        user32 = ctypes.windll.user32
        try:
            if msg == self.WM_TRAY:
                ev = lparam & 0xFFFF
                if ev == self.WM_LBUTTONDBLCLK:
                    _open_page(self.url)
                elif ev in (self.WM_RBUTTONUP, 0x007B):
                    self._menu(hwnd)
                return 0
            if msg == self.WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == 1:
                    _open_page(self.url)
                elif cmd == 3:
                    _open_player(self.url)
                elif cmd == 2:
                    _say("Quit chosen from the tray icon.")
                    stop_jobs_for_quit()
                    self.quit = True
                    user32.DestroyWindow(hwnd)
                return 0
            if msg == self.WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == self.WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            try:
                _say("Tray message failed:\n" + traceback.format_exc())
            except Exception:
                pass
        user32.DefWindowProcW.restype = _LRESULT
        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _menu(self, hwnd):
        user32 = ctypes.windll.user32
        menu = user32.CreatePopupMenu()
        MF_STRING = 0x0
        user32.AppendMenuW(menu, MF_STRING, 1, "Open Novel Polisher")
        user32.AppendMenuW(menu, MF_STRING, 3, "Audiobook player")
        user32.AppendMenuW(menu, MF_STRING, 2, "Quit")
        user32.SetMenuDefaultItem(menu, 1, 0)
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        user32.TrackPopupMenu(menu, 0x0002, pt.x, pt.y, 0, hwnd, None)          # TPM_RIGHTBUTTON
        user32.PostMessageW(hwnd, 0, 0, 0)
        user32.DestroyMenu(menu)

    def run(self):
        user32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        k32.GetModuleHandleW.restype = wt.HINSTANCE
        hinst = k32.GetModuleHandleW(None)
        cls = _WNDCLASSW()
        cls.lpfnWndProc = self._proc
        cls.hInstance = hinst
        cls.lpszClassName = "NovelPolisherTrayWindow"
        user32.RegisterClassW.restype = wt.ATOM
        if not user32.RegisterClassW(ctypes.byref(cls)):
            err = ctypes.GetLastError()
            if err != 1410:     # ERROR_CLASS_ALREADY_EXISTS
                raise OSError("RegisterClassW failed (%d)" % err)
        user32.CreateWindowExW.restype = wt.HWND
        user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                           ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        # hidden top-level window (not message-only, so it gets the TaskbarCreated broadcast)
        self.hwnd = user32.CreateWindowExW(0, cls.lpszClassName, APP_TITLE, 0, 0, 0, 0, 0, None, None, hinst, None)
        if not self.hwnd:
            raise OSError("CreateWindowExW failed (%d)" % ctypes.GetLastError())
        self.hicon = _create_icon(32) or user32.LoadIconW(None, wt.LPCWSTR(32512))
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = 0x1 | 0x2 | 0x4       # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        nid.hIcon = self.hicon
        nid.szTip = (APP_TITLE + " - running (right-click to open or quit)")[:127]
        self.nid = nid
        if not ctypes.windll.shell32.Shell_NotifyIconW(0, ctypes.byref(nid)):    # NIM_ADD
            raise OSError("Shell_NotifyIconW failed")
        _say("Tray icon added.")
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(nid))            # NIM_DELETE


_TRAY = {"tray": None, "stop": None}


def stop_jobs_for_quit(wait=8.0):
    """1.3.9: before the program ends, stop a running polish job and review so their state is saved, then put any
    chapter still marked "working" back to "pending"."""
    try:
        import polisher as P
        import glossary_review as GR
        try:
            import audiobook as AB
        except Exception:
            AB = None
        ab_running = bool(AB and AB.JOB.get("running"))
        busy = bool(P.JOB.get("running") or GR.REVIEW.get("running") or ab_running)
        if P.JOB.get("running"):
            P.stop_job()
        if GR.REVIEW.get("running"):
            GR.stop()
        if ab_running:
            AB.stop()           # 1.4.0: finished chapters stay in the audiobook cache
        t0 = time.time()
        while (P.JOB.get("running") or GR.REVIEW.get("running") or (AB and AB.JOB.get("running"))) and time.time() - t0 < wait:
            time.sleep(0.2)
        if busy:
            _say("Jobs stopped before quit.")
        P.reset_working_chapters("quit")
    except Exception:
        _say("Could not stop jobs before quit:\n" + traceback.format_exc())


def request_quit(reason=""):
    """1.3.7: quit Novel Polisher cleanly from inside the app (the update button), the same way as tray "Quit":
    the tray icon is removed, the server stops and the process ends. Safe to call from a web request thread."""
    _say("Quit requested%s." % ((": " + reason) if reason else ""))
    stop_jobs_for_quit()
    tray = _TRAY.get("tray")
    if tray is not None and getattr(tray, "hwnd", None):
        try:
            ctypes.windll.user32.PostMessageW(tray.hwnd, 0x0010, 0, 0)      # WM_CLOSE: ends the tray loop
            return True
        except Exception:
            _say("Could not close the tray window:\n" + traceback.format_exc())
    stop = _TRAY.get("stop")
    if stop:
        try:
            stop()
        except Exception:
            pass
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return True


def _run_tray(url, stop_server):
    """Show the tray icon until "Quit" is chosen. Returns False if the tray could not be started."""
    _TRAY["stop"] = stop_server
    if os.name != "nt":
        return False
    try:
        tray = _WinTray(url)
        _TRAY["tray"] = tray
        tray.run()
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
        if home.name == "build_src":          # running _packaging/build_src/portable_entry.py directly
            home = home.parent.parent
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
    try:
        P.reset_working_chapters("startup")      # 1.3.9
    except Exception:
        _say("Could not reset chapters left 'working':\n" + traceback.format_exc())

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
    try:
        import update_check
        update_check.start_background()      # 1.3.7: update indicator in the top bar
        try:
            import lan_logs
            lan_logs.start_if_enabled()          # 1.3.8: "Receive logs from other PCs" (off unless turned on)
        except Exception as e:
            _say("Log receiver could not start: %s" % e)
        try:
            import player
            player.start_if_enabled()            # 1.4.0: "Listen on phone" (off unless turned on)
        except Exception as e:
            _say("Phone player could not start: %s" % e)
    except Exception:
        _say("Update check could not start:\n" + traceback.format_exc())
    _say("Novel Polisher is running at %s. It shows an icon by the clock; right-click it to open or quit." % url)

    background = FROZEN or os.environ.get("POLISHER_BACKGROUND") == "1" or sys.stdout is None or \
        Path(sys.executable).name.lower().startswith("pythonw")
    if background and not os.environ.get("POLISHER_NO_BROWSER"):      # the launcher's setup page opens the browser itself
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
    else:
        stop_jobs_for_quit()
    _say("Novel Polisher stopped %s." % time.strftime("%Y-%m-%d %H:%M:%S"))
    return 0


def _relaunch_without_console():
    """Source install started from a console (python app.py in a terminal or old run.bat):
    start the same program again with pythonw.exe, detached from that console, and let this process end,
    so closing the console window cannot stop the Polisher. Returns True if the relaunch was started."""
    if os.name != "nt" or FROZEN or os.environ.get("POLISHER_BACKGROUND") == "1":
        return False
    if Path(sys.executable).name.lower().startswith("pythonw"):
        return False
    try:
        if not ctypes.windll.kernel32.GetConsoleWindow():
            return False
    except Exception:
        return False
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    env = dict(os.environ)
    env["POLISHER_BACKGROUND"] = "1"
    script = str(Path(sys.argv[0]).resolve()) if sys.argv and sys.argv[0] else str(Path(__file__).resolve())
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen([str(pyw if pyw.exists() else exe), script] + sys.argv[1:], cwd=os.getcwd(), env=env,
                         creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def run():
    if _relaunch_without_console():
        return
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


if __name__ == "__main__":
    run()
