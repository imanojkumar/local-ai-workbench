"""Read-only bundle resources and writable per-user locations stay separate."""
import json
import os
import sys
from pathlib import Path


def is_frozen():
    return bool(getattr(sys, "frozen", False))


def resource_root():
    return Path(sys._MEIPASS) if is_frozen() else Path(__file__).resolve().parents[1]


def application_dir():
    return Path(sys.executable).resolve().parent if is_frozen() else resource_root()


def user_data_dir():
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    # A relative environment path must never redirect writes into the bundle.
    if not base.is_absolute():
        base = Path.home() / "AppData" / "Local"
    return base / "LocalAIWorkbench"


def configuration_defaults():
    location = "config/defaults.json" if is_frozen() else "packaging/defaults.json"
    return json.loads((resource_root() / location).read_text(encoding="utf-8"))
