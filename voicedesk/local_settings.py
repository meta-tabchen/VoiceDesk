"""Machine-local configuration shared by workers and the desktop app."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "data" / "setup.json"
DEFAULTS = dict(auto_enroll=False, models_dir="", auday_cli="", sync_python="", media_tags=["电视剧"])

def read():
    return {**DEFAULTS, **(json.loads(FILE.read_text("utf-8-sig")) if FILE.exists() else {})}

def resolve(options):
    def path(key, default):
        return ROOT / (options[key] or default)
    return (path("models_dir", "models"),
            path("auday_cli", "vendor/auday-skill/scripts/auday.py"),
            path("sync_python", ".sync-venv/Scripts/python.exe"))

MODELS, CLI, SYNC_PY = resolve(read())
