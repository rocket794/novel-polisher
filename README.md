# Novel Polisher

A small local web app that polishes machine-translated (MTL) web novels into natural English with a local language model running in [Ollama](https://ollama.com). It keeps a per-book glossary, lets you review and edit chapters, and exports the result as an EPUB.

The **Listen** tab reads polished chapters aloud with offline text-to-speech (Kokoro, running on the CPU), and remembers where you stopped in each book.

## Requirements

- Windows with Python 3.10 or newer
- Ollama running locally (default `http://127.0.0.1:11434`) with a model pulled
- For the Listen tab: the `kokoro-onnx` package and its dependencies, plus the voice model (see below)

## Running

Double-click `run.bat`, or run:

```
python app.py
```

Then open <http://127.0.0.1:5050> in your browser. If `listen_env` exists next to `app.py`, `run.bat` uses that Python.

Books, progress, glossaries and settings are saved in `projects/`, uploaded EPUBs in `uploads/`, and exported EPUBs in `exports/`. These folders are created automatically and are not part of this repository. Prompts and default settings live in `prompts.json`.

## Updates and the launcher

Start the app with **update_and_run.bat** (or **Updater.exe** for the portable version) instead of run.bat. It opens a small setup page in your browser that goes through these steps, ticking each one off (steps that already pass take no time):

1. **Ollama**: checks that Ollama is running. If it is not installed, the page links to the [Ollama download](https://ollama.com/download) and continues by itself once it is running. If it is installed but not running, a button starts it.
2. **Language model**: finds the model the polisher is set up to use (the model of your most recent book, otherwise the default for new books) and, if Ollama does not have it, shows its download size and downloads it with a progress bar when you click Download.
3. **Voice files** (Listen tab only): if `tts_models/kokoro-v1.0.onnx` and `voices-v1.0.bin` are missing, they are downloaded from the official [kokoro-onnx release](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0) (about 350 MB).
4. **Update**: checks this repository for a newer version (no login needed; if you are offline it simply continues), shows what is new, and installs it.
5. **Start**: starts Novel Polisher and sends the page to it.

If the browser cannot be opened, or you start the updater with `--console`, it works in the console window instead (update and start only).

- Only the program's code files are replaced. Books, progress, glossaries and settings (projects/, uploads/, exports/), the voice model (tts_models/) and listen_env/ are never touched.
- The old files are backed up first in `_backups/update_<version>_<time>/`.
- Your own edits to `prompts.json` are kept: the updater compares it with the copy that shipped with your version (kept in `_update_base/`) and only takes over text you never changed, plus new sections.
- `update_settings.json` (created on first start): `"mode": "ask"` asks first (default), `"auto"` installs without asking, `"off"` never checks. Optional: `"model"` (the model to check for), `"auto_download_model": true` (download a missing model without the click).
- Everything is logged in `updater.log`.

For maintainers: bump `VERSION` and `version.json` (version, tag, notes), commit, tag `v<version>`, and push both the branch and the tag.

## Voice model (separate download)

The Listen tab needs two Kokoro files in a `tts_models` folder next to `app.py`:

- `kokoro-v1.0.onnx`
- `voices-v1.0.bin`

They are about 350 MB together, so they are not stored in this repository and are downloaded separately.

## Building the portable .exe

Since 1.3.4 the portable `NovelPolisher.exe` is built without a console window (`--windowed`). It runs in the background with a tray icon by the clock ("Open Novel Polisher", "Quit"; pystray + Pillow are bundled), writes its output to `polisher.log` next to the .exe, shows a message box for fatal startup errors, and a second start while it is already running just opens the page in the browser. `Updater.exe` is windowless too; `--console` and the fallback when the browser cannot be opened attach to the parent console or open one. Since 1.3.5 the source install behaves the same: `run.bat` and `update_and_run.bat` start it with `pythonw.exe` without a console window, and `app.py` hands over to `desktop_entry.py` (the same launcher the .exe uses, `portable_entry.py` only calls it). `python app.py` from a terminal restarts itself in the background without that terminal. The tray icon is drawn with the Windows API (ctypes), so no extra packages are needed.

The scripts in `_packaging/` build the portable `NovelPolisher.exe` with PyInstaller:

- `build_exe.ps1` builds the plain version (no Listen tab).
- `build_listen_exe.ps1` builds the version with the Listen tab.

`portable_entry.py` is the launcher used inside the .exe. `helpers/` holds the setup script and instructions for the portable version.
