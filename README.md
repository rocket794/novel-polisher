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

## Voice model (separate download)

The Listen tab needs two Kokoro files in a `tts_models` folder next to `app.py`:

- `kokoro-v1.0.onnx`
- `voices-v1.0.bin`

They are about 350 MB together, so they are not stored in this repository and are downloaded separately.

## Building the portable .exe

The scripts in `_packaging/` build the portable `NovelPolisher.exe` with PyInstaller:

- `build_exe.ps1` builds the plain version (no Listen tab).
- `build_listen_exe.ps1` builds the version with the Listen tab.

`portable_entry.py` is the launcher used inside the .exe. `helpers/` holds the setup script and instructions for the portable version.
