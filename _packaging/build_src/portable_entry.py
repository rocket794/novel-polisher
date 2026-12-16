"""portable_entry.py - entry script of the packaged NovelPolisher.exe.

The launcher itself (no console window, tray icon by the clock, one instance, polisher.log, error message boxes)
lives in desktop_entry.py next to app.py, so the source install gets exactly the same behaviour (since 1.3.5).
"""
import os
import sys

if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import desktop_entry

if __name__ == "__main__":
    desktop_entry.run()
