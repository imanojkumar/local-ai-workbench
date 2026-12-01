"""Seal a new build folder with source/file hashes, PE checks and a portable ZIP."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pefile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import CHANNEL, VERSION, WINDOWS_VERSION


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_snapshot():
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args):
        return subprocess.check_output(["git", "-c", "core.excludesfile=", *args], cwd=ROOT, env=environment, text=True).strip()

    source = {}
    for directory in ("app", "launcher", "frontend", "packaging", "scripts", "tests", "product-docs/quick-start"):
        for path in sorted((ROOT / directory).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in {
                ".py", ".ps1", ".bat", ".css", ".js", ".json", ".html", ".iss", ".md", ".txt", ".spec", ".lock", ".in",
            }:
                source[path.relative_to(ROOT).as_posix()] = digest(path)
    for name in ("README.md", "requirements.txt", "requirements-dev.txt", "run.bat", ".gitignore", ".gitattributes", "THIRD_PARTY_NOTICES.txt"):
        source[name] = digest(ROOT / name)
    return {"source_head": git("rev-parse", "HEAD"), "source_tree": git("rev-parse", "HEAD^{tree}"),
            "source_epoch": int(git("show", "-s", "--format=%ct", "HEAD")),
            "source_dirty": bool(git("status", "--porcelain", "--untracked-files=all")),
            "source_sha256": source}


def main():
    if sys.argv[1] == "--snapshot":
        Path(sys.argv[2]).write_text(json.dumps(source_snapshot(), indent=2) + "\n", encoding="utf-8")
        return
    distribution = Path(sys.argv[1]).resolve()
    assert distribution.is_relative_to(ROOT / "dist") and distribution.name == "LocalAIWorkbench"
    source = source_snapshot()
    if source != json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")):
        raise SystemExit("Build inputs changed during packaging. Start a new build.")
    shutil.copyfile(ROOT / "packaging/PORTABLE_README.md", distribution / "PORTABLE_README.md")
    executables = {}
    for name in ("LocalAIWorkbench.exe", "LocalAIWorkbenchBackend.exe"):
        path = distribution / name
        with pefile.PE(str(path), fast_load=True) as pe:
            assert pe.FILE_HEADER.Machine == 0x8664, "Requires AMD64 executable"
            assert pe.OPTIONAL_HEADER.Subsystem == 2, "Both executables must be windowless GUI programs"
        executables[name] = {"bytes": path.stat().st_size, "sha256": digest(path), "machine": "AMD64", "subsystem": "WINDOWS_GUI"}
    for path in distribution.rglob("*"):
        if path.is_dir() and path.name.lower() in {".venv", "venv", ".git", "node_modules", "models", "pip-cache", "__pycache__"}:
            raise SystemExit(f"Unexpected build/private directory in distribution: {path.name}")
        if path.is_file() and (path.name == ".env" or path.suffix.lower() in {".gguf", ".safetensors"}):
            raise SystemExit(f"Unexpected secret/model file: {path.name}")
    manifest = {"version": VERSION, "channel": CHANNEL, "windows_version": list(WINDOWS_VERSION),
                "build_id": "win-x64-" + source["source_head"][:12], **source, "executables": executables,
                "files": {p.relative_to(distribution).as_posix(): {"bytes": p.stat().st_size, "sha256": digest(p)}
                          for p in sorted(distribution.rglob("*")) if p.is_file()}}
    (distribution / "BUILD_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    archive = distribution.parent / f"LocalAIWorkbench-{VERSION}-win-x64.zip"
    when = datetime.fromtimestamp(max(315532800, source["source_epoch"]), timezone.utc).timetuple()[:6]
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as output:
        for path in sorted(distribution.rglob("*")):
            if path.is_file():
                entry = zipfile.ZipInfo(path.relative_to(distribution.parent).as_posix(), when)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                output.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    summary = {"distribution": distribution.name, "executables": executables,
               "distribution_bytes": sum(p.stat().st_size for p in distribution.rglob("*") if p.is_file()),
               "archive": archive.name, "archive_bytes": archive.stat().st_size, "archive_sha256": digest(archive)}
    (distribution.parent / "BUILD_SUMMARY.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (distribution.parent / "SHA256SUMS.txt").write_text(f"{summary['archive_sha256']}  {archive.name}\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
