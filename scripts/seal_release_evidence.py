"""Verify a sealed portable candidate and record honest, artifact-derived private evidence."""
import argparse
import importlib.metadata as metadata
import json
import re
import ssl
import sys
import zipfile
from pathlib import Path

import pefile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.finish_windows_build import digest
from scripts.check_publication import link_like, safe_name
from scripts.inventory_inno_inputs import REQUIRED_GROUPS


def load(path):
    return json.loads(path.read_bytes())


def put(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(value, indent=2) + "\n")


def pe_metadata(file):
    with pefile.PE(str(file), fast_load=True) as image:
        image.parse_data_directories([pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        version = getattr(image, "VS_FIXEDFILEINFO", [])
        numeric = None
        if version:
            a, b = version[0].FileVersionMS, version[0].FileVersionLS
            numeric = [a >> 16, a & 65535, b >> 16, b & 65535]
        labels = {}
        for group in getattr(image, "FileInfo", []):
            for entry in group:
                for table in getattr(entry, "StringTable", []):
                    labels.update({k.decode(errors="replace"): v.decode(errors="replace") for k, v in table.entries.items()})
        return {"machine": image.FILE_HEADER.Machine, "subsystem": image.OPTIONAL_HEADER.Subsystem,
                "file_version": numeric, "product_version": labels.get("ProductVersion"),
                "company": labels.get("CompanyName"), "signature_present": bool(image.OPTIONAL_HEADER.DATA_DIRECTORY[4].Size)}


def verify_bundle_bytes(folder, archive):
    manifest = load(folder / "BUILD_MANIFEST.json")
    expected = manifest["files"]
    if any(not safe_name(name) for name in expected):
        raise ValueError("Unsafe path in the build manifest")
    actual = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*") if p.is_file()}
    if set(actual) != set(expected) | {"BUILD_MANIFEST.json"}:
        raise ValueError("Build manifest file list differs from the portable folder")
    for name, item in expected.items():
        file = actual[name]
        if file.is_symlink() or file.stat().st_size != item["bytes"] or digest(file) != item["sha256"]:
            raise ValueError(f"Build manifest integrity differs for {name}")
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        if len(names) != len(set(names)) or set(names) != {f"{folder.name}/{x}" for x in actual}:
            raise ValueError("Archive member set differs from the sealed payload")
        for name, file in actual.items():
            with bundle.open(f"{folder.name}/{name}") as stream:
                import hashlib
                if hashlib.file_digest(stream,"sha256").hexdigest() != digest(file):
                    raise ValueError(f"Archive member integrity differs for {name}")
    return manifest


def normalized(name):
    return re.sub(r"[-_.]+","-",name.lower())


def component(name, version, kind, **fields):
    return {"type": "library", "name": name, "version": version, "properties": [
        {"name": "workbench:scope", "value": kind},
        *({"name": "workbench:" + key, "value": json.dumps(value, sort_keys=True)}
          for key, value in fields.items()),
    ]}


def bom(version, parts):
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
            "metadata": {"component": {"type": "application", "name": "Local AI Workbench", "version": version}},
            "components": parts}


def verified_installer(root, portable_manifest, required=False):
    folder = root / "installer"
    if not folder.exists() and not folder.is_symlink():
        if required:
            raise ValueError("Build and verify the native installer before sealing a complete candidate")
        return None
    if link_like(folder) or not folder.is_dir():
        raise ValueError("Use the candidate's actual installer directory")
    receipt_path = folder / "INSTALLER_MANIFEST.json"
    expected_name = f"LocalAIWorkbench-{portable_manifest['version']}-win-x64-Setup.exe"
    setup = folder / expected_name
    if any(not item.is_file() or link_like(item) for item in (receipt_path, setup)):
        raise ValueError("Installer output is incomplete or linked")
    installer = load(receipt_path)
    pin = load(ROOT / "packaging/installer/toolchain.json")
    expected = {
        "name": expected_name, "version": portable_manifest["version"],
        "status": "private-candidate", "source_head": portable_manifest["source_head"],
        "inno": pin, "bytes": setup.stat().st_size, "sha256": digest(setup),
        "portable_build_manifest_sha256": digest(root / "LocalAIWorkbench/BUILD_MANIFEST.json"),
        "signature_present": False, "publisher_verified": False,
    }
    if any(installer.get(key) != value for key, value in expected.items()):
        raise ValueError("Installer output does not match the sealed portable and build receipt")
    inputs = installer.get("inno_compiler_input_sha256")
    required_files = {name for group in REQUIRED_GROUPS.values() for name in group}
    if (not isinstance(inputs, dict) or not required_files <= inputs.keys()
            or any(not safe_name(name) or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for name, value in inputs.items())):
        raise ValueError("Installer receipt lacks the exact compiler input inventory")
    image = pe_metadata(setup)
    if image["signature_present"] or image["file_version"] != portable_manifest["windows_version"]:
        raise ValueError("Installer PE version or signature state differs")
    return installer, image


def main():
    from PyInstaller.archive.readers import CArchiveReader

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--require-installer", action="store_true", help="Require the completed installer output")
    args = parser.parse_args()
    root = args.candidate.resolve(strict=True)
    marker = root / "RELEASE_MANIFEST.json"
    if marker.exists() or marker.is_symlink():
        raise ValueError("This candidate already has sealed release evidence. Use a fresh output directory.")
    folder = root / "LocalAIWorkbench"
    summary = load(root/"BUILD_SUMMARY.json")
    archive = root / summary["archive"]
    if digest(archive) != summary["archive_sha256"]:
        raise ValueError("Sealed portable archive hash changed")
    m = verify_bundle_bytes(folder, archive)
    installer_evidence = verified_installer(root, m, args.require_installer)
    internal = folder / "_internal"
    provenance = load(internal/"build-info/dependency-provenance.json")
    executables = {}
    native = {}
    modules = set()
    forbidden = {"pytest","_pytest","iniconfig","pluggy","setuptools","pkg_resources","pip","pystray","watchfiles"}
    for name in m["executables"]:
        image = folder / name
        pe = pe_metadata(image)
        if pe["file_version"] != m["windows_version"] or pe["product_version"] != m["version"] or pe["machine"] != 0x8664:
            raise ValueError(f"Windows resource mismatch: {name}")
        if pe["signature_present"]:
            raise ValueError("Private pipeline requires a separate signed artifact seal")
        reader = CArchiveReader(str(image))
        pyz_name = next(key for key in reader.toc if key.lower().endswith(".pyz"))
        members = sorted(reader.open_embedded_archive(pyz_name).toc)
        tops = {name.split(".")[0] for name in members}
        if forbidden & tops:
            raise ValueError(f"Unexpected embedded modules: {sorted(forbidden & tops)}")
        executables[name] = {"pe": pe, "sha256": digest(image), "pyz_modules": members}
        modules.update(tops)
    if any(Path(path).name.lower() == "ucrtbase.dll" or Path(path).name.lower().startswith(
            ("api-ms-win-crt-", "api-ms-win-core-")) for path in m["files"]):
        raise ValueError("The portable payload includes Windows-provided system runtime files")
    unused_extensions = {"_imagingft", "_imagingtk", "_imagingcms", "_avif", "_webp"}
    if any(p.name.partition(".")[0] in unused_extensions for p in (internal / "PIL").glob("*.pyd")):
        raise ValueError("The portable payload includes an unused Pillow native extension")
    if (internal / "watchfiles").exists():
        raise ValueError("The portable payload contains the source-only file watcher")
    for path in sorted(internal.rglob("*")):
        if path.is_file() and path.suffix.lower() in {".pyd", ".dll", ".exe", ".ttf", ".otf", ".fon"}:
            native[path.relative_to(folder).as_posix()] = pe_metadata(path) if path.suffix.lower() in {".pyd", ".dll", ".exe"} else {"needs_font_rights_review": True}
    notices = load(internal/"third-party/notice-inventory.json")
    for notice in notices:
        if digest(internal/"third-party"/notice["path"]) != notice["sha256"]:
            raise ValueError("A package notice differs from its source")
    providers = metadata.packages_distributions()
    selected = {normalized(name) for module in modules for name in providers.get(module, [])}
    selected.add("pystray")
    tray = internal/"replaceable/pystray"
    dist = metadata.distribution("pystray")
    for file in dist.files or []:
        name = Path(file)
        if name.parts[0] == "pystray" and name.suffix == ".py":
            if digest(Path(dist.locate_file(file))) != digest(tray / Path(*name.parts[1:])):
                raise ValueError("Replaceable tray library source differs from its input wheel")
    runtime = []
    build = []
    for w in provenance["wheels"]:
        record = metadata.metadata(w["name"])
        fields = {"input_url": w["url"], "input_sha256": w["sha256"],
                  "license_expression": record.get("License-Expression") or "review exact notices",
                  "notice_paths": [n["path"] for n in notices if normalized(n["component"]) == normalized(w["name"])]}
        build.append(component(w["name"], w["version"], "build or test environment", **fields))
        if normalized(w["name"]) in selected:
            runtime.append(component(w["name"], w["version"], "external replaceable source" if w["name"] == "pystray" else "observed Python modules", **fields))
    runtime += [component("CPython", provenance["python"], "frozen native runtime", **provenance["python_distribution"]),
                component("OpenSSL", ssl.OPENSSL_VERSION, "native input; inspect DLL resource records", advisory_status="independent native applicability review required"),
                component("PyInstaller Windows bootloader", metadata.version("pyinstaller"), "embedded in both executables",
                          files=list(executables))]
    for path, detail in native.items():
        runtime.append(component(Path(path).name, ".".join(map(str, detail["file_version"])) if detail.get("file_version") else "unresolved",
                                 "observed native or font file", path=path, sha256=m["files"][path]["sha256"],
                                 pe=detail, redistribution="review binary mapping and nested obligations"))
    for item in load(internal/"frontend/vendor/PROVENANCE.json"):
        runtime.append(component(item["package"], item["version"], "observed browser asset",
                                 source=item["source"], sha256=item["sha256"], license=item["license"]))
        for nested in item.get("browser_bundle_dependencies", []):
            runtime.append(component(nested["name"], nested["tag_lock_version"], "browser bundle source-map match",
                                     source=nested["source"], license=nested["license"]))
    if installer_evidence is not None:
        installer, installer_pe = installer_evidence
        engine = installer["inno"]
        runtime.append(component("Inno Setup engine", engine["version"], "observed Setup.exe",
                                 path="installer/" + installer["name"], sha256=installer["sha256"],
                                 upstream_url=engine["official_installer_url"], pe=installer_pe,
                                 uninstaller_status="separate installed-byte verification required"))
        build.append(component("Inno Setup compiler", engine["version"], "verified installer build inputs",
                               input_files=installer["inno_compiler_input_sha256"],
                               upstream_url=engine["official_installer_url"],
                               upstream_sha256=engine["official_installer_sha256"]))
    put(root/"SBOM-RUNTIME.cdx.json", bom(m["version"], runtime))
    put(root/"SBOM-BUILD.cdx.json", bom(m["version"], [
        component("CPython", provenance["python"], "build interpreter", **provenance["python_distribution"]), *build]))
    put(root/"BUILD-PROVENANCE.json", {
        "commit": m["source_head"], "tree": m["source_tree"], "input_sha256": m["source_sha256"],
        "python": provenance["python_distribution"], "wheels": provenance["wheels"],
        "source_epoch": m["source_epoch"], "executables": executables, "native_payload": native,
        "installer": installer_evidence[0] if installer_evidence else None,
        "scope": "actual unsigned private candidate; native nested code, fonts and redistribution require review",
    })
    (root/"BUILD_MANIFEST.json").write_bytes((folder/"BUILD_MANIFEST.json").read_bytes())
    (root/"THIRD_PARTY_NOTICES.txt").write_text(
        (ROOT/"THIRD_PARTY_NOTICES.txt").read_text()
        +"\nVerified package notice paths inside _internal/third-party:\n"
        +"\n".join(f"{n['path']}  sha256:{n['sha256']}" for n in notices)+"\n", encoding="utf-8", newline="\n")
    status = "private-unsigned-installer-and-portable" if installer_evidence else "private-unsigned-portable"
    notes = ("Installer compilation completed. Native installation, generated uninstaller and publisher verification are open."
             if installer_evidence else "Installer compilation and publisher verification are open.")
    (root/"RELEASE-NOTES.md").write_text(
        f"# Local AI Workbench {m['version']}\n\n{status}. Public distribution requires separate approval.\n{notes}\n",
        encoding="utf-8",newline="\n")
    described = ["BUILD_MANIFEST.json","SBOM-RUNTIME.cdx.json","SBOM-BUILD.cdx.json",
                 "BUILD-PROVENANCE.json","THIRD_PARTY_NOTICES.txt","RELEASE-NOTES.md",archive.name]
    if installer_evidence is not None:
        described.extend(["installer/" + installer_evidence[0]["name"], "installer/INSTALLER_MANIFEST.json"])
    put(root/"RELEASE_MANIFEST.json", {
        "status":status,"version":m["version"],"channel":m["channel"],
        "windows_version":m["windows_version"],"build_id":m["build_id"],"source_head":m["source_head"],
        "ollama_source_qualified":["0.40.18","0.40.19"],
        "installer":installer_evidence[0] if installer_evidence else None,
        "installer_gate":("Native lifecycle and generated uninstaller qualification required" if installer_evidence
                          else "Inno operator classification and verified compiler payload required"),
        "artifacts":[{"path":name,"bytes":(root/name).stat().st_size,"sha256":digest(root/name)} for name in described],
    })
    (root/"SHA256SUMS.txt").write_text(
        "".join(f"{digest(root/name)}  {name}\n" for name in (*described,"RELEASE_MANIFEST.json")),
        encoding="ascii",newline="\n")
    print(json.dumps({"version":m["version"],"payload_files":len(m["files"]),"native_or_font_files":len(native),
                      "runtime_sbom_components":len(runtime),"build_sbom_components":len(build) + 1,
                      "verified_notices":len(notices),"archive":archive.name,"archive_sha256":digest(archive)}))


if __name__ == "__main__":
    main()
