"""Generate icon/version information and third-party notices from the clean env."""
import importlib.metadata as metadata
import hashlib
import json
import shutil
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import CHANNEL, VERSION, WINDOWS_VERSION
from scripts.finish_windows_build import source_snapshot
from launcher.tray_app import create_tray_icon


def collect_notices(distributions, target):
    notices = []
    seen = set()
    for dist in distributions:
        name = dist.metadata["Name"]
        for file in dist.files or []:
            path = PurePosixPath(str(file).replace("\\", "/"))
            if not any(part.endswith(".dist-info") for part in path.parts):
                continue
            if "licenses" not in path.parts and not any(word in path.name.lower() for word in ("license", "copying", "notice")):
                continue
            relative = PurePosixPath(name) / path
            key = relative.as_posix().casefold()
            if path.is_absolute() or ".." in relative.parts or ":" in key or key in seen:
                raise ValueError("Unsafe or colliding notice path")
            seen.add(key)
            upstream = Path(dist.locate_file(file))
            if upstream.is_symlink() or not upstream.is_file():
                raise ValueError("Notice must be a regular file")
            contents = upstream.read_bytes()
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(contents)
            notices.append({"component": name, "version": dist.version, "original": path.as_posix(),
                            "path": relative.as_posix(), "sha256": hashlib.sha256(contents).hexdigest()})
    return notices


def main():
    target = ROOT / ".build/assets"
    target.mkdir(parents=True, exist_ok=True)
    snapshot = source_snapshot()
    guide = target / "quick-start"
    shutil.copytree(ROOT / "product-docs/quick-start", guide, dirs_exist_ok=True)
    guide_index = guide / "index.html"
    text = guide_index.read_text(encoding="utf-8")
    label = "<p>Windows x64</p>"
    if text.count(label) != 1:
        raise ValueError("Quick Start version label is missing or ambiguous")
    guide_index.write_text(text.replace(label, f"<p>Version {VERSION} · Windows x64</p>"),
                           encoding="utf-8", newline="\n")
    (target / "build-identity.json").write_text(json.dumps({
        "version": VERSION, "channel": CHANNEL, "build_id": "win-x64-" + snapshot["source_head"][:12],
    }) + "\n", encoding="utf-8")
    create_tray_icon(256).save(target / "workbench.ico", sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])
    for executable in ("LocalAIWorkbench", "LocalAIWorkbenchBackend"):
        fields = {"FileDescription": "Local AI Workbench",
                  "FileVersion": VERSION, "ProductName": "Local AI Workbench",
                  "ProductVersion": VERSION, "OriginalFilename": executable + ".exe"}
        values = ",\n".join(f"StringStruct({key!r}, {value!r})" for key, value in fields.items())
        text = f'''VSVersionInfo(ffi=FixedFileInfo(filevers={WINDOWS_VERSION!r}, prodvers={WINDOWS_VERSION!r},
mask=0x3f, flags=0x2, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)),
kids=[StringFileInfo([StringTable('040904B0', [{values}])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])])'''
        (target / (executable + ".version.txt")).write_text(text, encoding="utf-8")
    notices = target / "third-party"
    notices.mkdir(exist_ok=True)
    inventory = []
    distributions = sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].lower())
    for dist in distributions:
        name = dist.metadata["Name"]
        inventory.append({"name": name, "version": dist.version,
                          "license": dist.metadata.get("License-Expression") or dist.metadata.get("License", "See included license files")})
    manifest = collect_notices(distributions, notices)
    (notices / "notice-inventory.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (notices / "build-environment.json").write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    # CPython is redistributed by PyInstaller; include its license as well.
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not python_license.is_file():
        raise SystemExit("CPython LICENSE.txt is required")
    (notices / "CPython-LICENSE.txt").write_bytes(python_license.read_bytes())
    tray = metadata.distribution("pystray")
    for file in tray.files or []:
        path = PurePosixPath(str(file).replace("\\", "/"))
        if path.parts[0] == "pystray" and path.suffix == ".py" and ".." not in path.parts:
            destination = target / "replaceable" / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tray.locate_file(file), destination)
    if not (target / "replaceable/pystray/__init__.py").is_file():
        raise SystemExit("Original pystray sources were not available")


if __name__ == "__main__":
    main()
