"""Build the clean Windows portable candidate without launching either executable."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import CHANNEL, VERSION
from scripts.finish_windows_build import source_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Unique label for a new immutable output")
    args = parser.parse_args()
    if not args.run_id.isascii() or not args.run_id or not all(c.isalnum() or c in "-_" for c in args.run_id):
        parser.error("Use an ASCII alphanumeric run ID with only hyphens or underscores")
    source = source_snapshot()
    if source["source_dirty"] or CHANNEL == "stable":
        parser.error("Build a committed, clean prerelease source checkout")
    output = ROOT / "dist" / f"LocalAIWorkbench-{VERSION}-win-x64-{args.run_id}"
    work = ROOT / ".build" / "runs" / args.run_id
    output.mkdir(parents=True)
    work.mkdir(parents=True)
    environment = {
        **os.environ, "SOURCE_DATE_EPOCH": str(source["source_epoch"]), "PYTHONHASHSEED": "0",
        "PYINSTALLER_CONFIG_DIR": str(work / "pyinstaller-cache"), "PYTHONNOUSERSITE": "1",
        "PYTHONUSERBASE": str(work / "no-user-site"),
    }
    python = [sys.executable, "-B"]
    for script in ("check_build_environment.py", "prepare_windows_assets.py"):
        subprocess.run([*python, str(ROOT / "scripts" / script)], cwd=ROOT, env=environment, check=True)
    record = work / "SOURCE_SNAPSHOT.json"
    record.write_text(json.dumps(source, indent=2) + "\n", encoding="utf-8")
    subprocess.run([*python, "-m", "PyInstaller", "--noconfirm", "--distpath", str(output), "--workpath", str(work),
                    "packaging/LocalAIWorkbench.spec"], cwd=ROOT, env=environment, check=True)
    subprocess.run([*python, str(ROOT / "scripts" / "finish_windows_build.py"), str(output / "LocalAIWorkbench"),
                    str(record)], cwd=ROOT, env=environment, check=True)

if __name__ == "__main__":
    main()
