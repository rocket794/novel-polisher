"""portable_entry.py - frozen-aware launcher for the portable Novel Polisher.

Used only for the packaged NovelPolisher.exe. Live app files are never touched.
When frozen, user data (projects, uploads, exports) and prompts.json live NEXT TO the .exe,
while templates are bundled inside the .exe.
"""
import os
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

DEFAULT_MODEL = os.environ.get("POLISHER_DEFAULT_MODEL") or "hf.co/mradermacher/Huihui-Mistral-Small-3.2-24B-Instruct-2506-abliterated-llamacppfixed-i1-GGUF:i1-Q4_K_S"
FROZEN = getattr(sys, "frozen", False)


def _say(msg):
    try:
        print(msg)
    except Exception:
        print(msg.encode("ascii", "replace").decode("ascii"))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    import polisher as P
    import app as A

    if FROZEN:
        home = Path(sys.executable).resolve().parent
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
    for d in (P.PROJECTS_DIR, P.EXPORTS_DIR, P.UPLOADS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    url = "http://127.0.0.1:%d" % port
    if FROZEN and not os.environ.get("POLISHER_NO_BROWSER"):      # the launcher's setup page opens the browser itself
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    _say("Novel Polisher is running at %s \u2014 keep this window open while polishing. Close this window to stop." % url)
    A.app.run(host="127.0.0.1", port=port, debug=False, threaded=True)


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        traceback.print_exc()
        _say("\nNovel Polisher could not start: %s" % e)
        if isinstance(e, OSError):
            _say("(Is Novel Polisher already open in another window? Close it and try again.)")
        try:
            input("\nPress Enter to close this window...")
        except Exception:
            pass
        sys.exit(1)
