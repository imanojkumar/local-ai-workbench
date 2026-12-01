"""Reject contaminated or drifted build environments before packaging."""
import importlib.metadata as metadata
import json
import platform
import re
import sys
from pathlib import Path


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def main():
    root = Path(__file__).resolve().parents[1]
    provenance = json.loads((root / "packaging/dependency-provenance.json").read_text())
    if platform.python_version() != provenance["python"] or sys.platform != "win32" or platform.machine().lower() != "amd64":
        raise SystemExit("Use the pinned Windows AMD64 CPython in an isolated build environment.")
    expected = {normalized(item["name"]): item["version"] for item in provenance["wheels"]}
    found = {}
    for item in metadata.distributions():
        name = normalized(item.metadata["Name"])
        assert name not in found, f"Duplicate distribution metadata: {name}"
        found[name] = item.version
    assert found == expected, f"Environment differs from lock: {found.keys() ^ expected.keys()}"
    import uvicorn
    assert uvicorn.__version__ == found["uvicorn"], "Uvicorn module/metadata mismatch"
    print(f"Build environment verified: {len(found)} distributions; Uvicorn {uvicorn.__version__}; no duplicate metadata")


if __name__ == "__main__":
    main()
