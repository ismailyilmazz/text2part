# text2part

Text-to-CAD part generation for FreeCAD.

## Setup

Python 3.11, 3.12 or 3.13.

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev,server]"
```

On Linux and macOS activate the environment with `source .venv/bin/activate`.

Copy `.env.example` to `.env` and fill in `GEMINI_API_KEY` (and `HF_TOKEN` for the Space check). `.env` is never committed.

## Local backend

```bash
python scripts/run_server.py
python scripts/try_agent.py --suite scenarios
```

## FreeCAD add-on

FreeCAD 1.1. In FreeCAD's Python console run `App.getUserAppDataDir()`; the add-on belongs in the `Mod` folder inside the folder it prints. On Windows, from the repository folder, with that folder in place of `USERDIR`:

```bat
if not exist "USERDIR\Mod" mkdir "USERDIR\Mod"
mklink /J "USERDIR\Mod\text2part" "%CD%\freecad_addon\text2part"
```

Restart FreeCAD and choose the `text2part` workbench. The panel talks to the Hugging Face Space by default; choose "This computer" to use `python scripts/run_server.py`.

## Hugging Face Space

Upload `deploy/huggingface/*` to the Space. Add `GEMINI_API_KEY` as a secret and, optionally, `GEMINI_MODEL` as a variable.

## Checks

```bash
pytest
ruff check .
ruff format --check .
python -m text2part.envcheck
```
