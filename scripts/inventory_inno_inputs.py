"""Inventory an isolated official Inno payload without invoking its compiler."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.check_publication import link_like, safe_name
from scripts.finish_windows_build import digest

PIN = ROOT / "packaging/installer/toolchain.json"

REQUIRED_GROUPS = {
    "compiler": ("ISCC.exe", "ISCmplr.dll", "ISPP.dll", "ISPPBuiltins.iss"),
    "setup and uninstall engine": ("Setup.e32", "SetupCustomStyle.e32", "SetupLdr.e32", "SetupLdr.e64"),
    "English language": ("Default.isl",),
    "LZMA2 compression": ("islzma.dll", "islzma32.exe", "islzma64.exe"),
    "notices": ("license.txt",),
}


def publisher_for(binary):
    command = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "$s=Get-AuthenticodeSignature -LiteralPath $env:WORKBENCH_INNO_VERIFY; "
        "if($s.Status -ne 'Valid'){exit 2}; $s.SignerCertificate.GetNameInfo('SimpleName',$false)",
    ]
    environment = {**os.environ, "WORKBENCH_INNO_VERIFY": str(binary)}
    return subprocess.check_output(command, env=environment, text=True).strip()


def official_acquisition(installer):
    pin = json.loads(PIN.read_bytes())
    if digest(installer) != pin["official_installer_sha256"]:
        raise ValueError("Official Inno installer digest differs")
    if publisher_for(installer) != pin["publisher"]:
        raise ValueError("Unexpected official Inno publisher")
    return pin


def compiler_hashes(directory):
    if link_like(directory) or not directory.is_dir():
        raise ValueError("Use a compiler output directory without links or reparse entries")
    output = {}
    spelling = {}
    for path in sorted(directory.rglob("*")):
        name = path.relative_to(directory).as_posix()
        if not safe_name(name) or link_like(path) or name.casefold() in spelling:
            raise ValueError("Unsafe or duplicate path in the extracted compiler payload")
        spelling[name.casefold()] = name
        if path.is_file():
            output[name] = digest(path)
        elif not path.is_dir():
            raise ValueError("Unexpected file type in the extracted compiler payload")
    required = {name for group in REQUIRED_GROUPS.values() for name in group}
    if missing := required - output.keys():
        raise ValueError("Required compiler inputs are missing: " + ", ".join(sorted(missing)))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("official_installer", type=Path)
    parser.add_argument("extracted_compiler_directory", type=Path)
    parser.add_argument("output_inventory", type=Path)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Verify the official Authenticode signature on Windows")
    try:
        pin = official_acquisition(args.official_installer)
        files = compiler_hashes(args.extracted_compiler_directory)
        if publisher_for(args.extracted_compiler_directory / "ISCC.exe") != pin["publisher"]:
            raise ValueError("Unexpected compiler executable publisher")
        record = {
            "version": pin["version"], "upstream_installer_sha256": pin["official_installer_sha256"],
            "verified_publisher": pin["publisher"], "required_groups": REQUIRED_GROUPS,
            "files": files, "operator_decision": None,
            "generated_uninstaller": "Verify the actual uninstaller on a disposable Windows installation",
        }
        with args.output_inventory.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(record, output, indent=2)
            output.write("\n")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
