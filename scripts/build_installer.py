"""Compile a private installer from a sealed portable payload and approved Inno input."""
import argparse
import hashlib
import json
import math
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.version import CHANNEL, VERSION, WINDOWS_VERSION
from scripts.check_publication import link_like, safe_name
from scripts.finish_windows_build import digest, source_snapshot
from scripts.inventory_inno_inputs import compiler_hashes, official_acquisition, publisher_for

INSTALLER = ROOT / "packaging/installer"
PRIVATE_DEVELOPMENT = "private-development-approved"
CI_MARKERS = (
    "CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "JENKINS_URL", "TEAMCITY_VERSION",
    "BUILDKITE", "CIRCLECI", "APPVEYOR", "TRAVIS", "CODEBUILD_BUILD_ID",
)


def verified_payload(path):
    if not path.is_relative_to(ROOT / "dist") or path.name != "LocalAIWorkbench":
        raise ValueError("Select this checkout's sealed portable payload")
    manifest = json.loads((path / "BUILD_MANIFEST.json").read_bytes())
    source = source_snapshot()
    if source["source_dirty"] or manifest["version"] != VERSION or any(manifest[k] != v for k, v in source.items()):
        raise ValueError("Portable source, version or clean-checkout status changed")
    expected = manifest["files"]
    entries = {p.relative_to(path).as_posix(): p for p in path.rglob("*")}
    if any(not safe_name(name) or link_like(item) for name, item in entries.items()):
        raise ValueError("Unsafe or reparse entry in the portable payload")
    actual = {name: item for name, item in entries.items() if item.is_file()}
    if set(actual) != set(expected) | {"BUILD_MANIFEST.json"}:
        raise ValueError("Portable files changed after sealing")
    for name, item in expected.items():
        p = actual[name]
        if p.stat().st_size != item["bytes"] or digest(p) != item["sha256"]:
            raise ValueError(f"Portable file integrity check failed: {name}")
    return manifest


def private_workstation_id():
    identity = "workbench-private-inno:" + socket.gethostname().casefold()
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def validate_operator_record(record, version):
    if (not isinstance(record, dict) or record.get("version") != version
            or any(not isinstance(record.get(key), str) or not record[key].strip() for key in ("operator", "usage_scope"))):
        raise ValueError("Document the approved Inno operator, commercial classification and usage scope")
    decision = record.get("decision")
    if decision in ("noncommercial-confirmed", "licensed-commercial"):
        return
    if decision != PRIVATE_DEVELOPMENT:
        raise ValueError("Document the approved Inno operator, commercial classification and usage scope")
    if (record.get("commercial_classification") != "undetermined"
            or record.get("execution_scope") != "one-personal-workstation"
            or any(record.get(key) is not False for key in
                   ("hosted_ci_authorized", "public_distribution_authorized", "expenditure_authorized"))):
        raise ValueError("Private Inno approval requires an undetermined classification and explicit local-only scope")
    inactive = {"", "0", "false", "no", "off"}
    if any(os.environ.get(name, "").strip().casefold() not in inactive for name in CI_MARKERS):
        raise ValueError("Private Inno approval cannot be used in CI")
    if record.get("workstation_id") != private_workstation_id():
        raise ValueError("Private Inno approval is bound to the reviewed workstation")


def verify_reviewed_inventory(record, pin):
    manifest = Path(record["reviewed_inventory"]).read_bytes()
    if hashlib.sha256(manifest).hexdigest() != record["reviewed_inventory_sha256"]:
        raise ValueError("Reviewed Inno compiler inventory digest differs")
    reviewed = json.loads(manifest)
    if (reviewed["origin"]["sha256"] != pin["official_installer_sha256"]
            or reviewed["files"] != record["files"]):
        raise ValueError("The operator record does not match the reviewed Inno compiler inventory")


def toolchain(record_file):
    if record_file is None:
        raise ValueError("No reviewed Inno operator declaration and exact compiler input manifest were supplied")
    pin = json.loads((INSTALLER / "toolchain.json").read_bytes())
    record = json.loads(record_file.read_bytes())
    validate_operator_record(record, pin["version"])
    if record["decision"] == PRIVATE_DEVELOPMENT:
        verify_reviewed_inventory(record, pin)
    installer = Path(record["upstream_installer"]).resolve(strict=True)
    supplied_directory = Path(record["compiler_directory"])
    observed = compiler_hashes(supplied_directory)
    files = supplied_directory.resolve(strict=True)
    pin = official_acquisition(installer)
    if observed != record["files"]:
        raise ValueError("Exact compiler payload does not match the reviewed file manifest")
    if publisher_for(files / "ISCC.exe") != pin["publisher"]:
        raise ValueError("Unexpected compiler executable publisher")
    return pin, files, observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--operator-record", type=Path)
    args = parser.parse_args()
    if sys.platform != "win32" or CHANNEL == "stable":
        parser.error("Use a private Windows prerelease")
    try:
        pin, files, compiler_files = toolchain(args.operator_record)
        if link_like(args.payload):
            raise ValueError("Use the actual sealed portable payload directory")
        payload = args.payload.resolve(strict=True)
        manifest = verified_payload(payload)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    output = payload.parent / "installer"
    output.mkdir()
    setup = output / f"LocalAIWorkbench-{VERSION}-win-x64-Setup.exe"
    size = sum(item["bytes"] for item in manifest["files"].values())
    with (output / "COMPILER_OUTPUT.txt").open("x", encoding="utf-8") as log:
        subprocess.run([
            str(files / "ISCC.exe"), f"/DPayloadDir={payload}", f"/DCandidateVersion={VERSION}",
            f"/DCandidateOutput={output}", "/DFileVersion=" + ".".join(map(str, WINDOWS_VERSION)),
            f"/DPayloadMiB={math.ceil(size / 1024**2)}", f"/DInnoLicense={files / 'license.txt'}",
            str(INSTALLER / "Workbench.iss"),
        ], stdout=log, stderr=subprocess.STDOUT, check=True)
    verified_payload(payload)
    if compiler_hashes(files) != compiler_files:
        raise ValueError("Compiler payload changed during the build")
    import pefile
    with pefile.PE(str(setup), fast_load=True) as pe:
        signature_present = bool(pe.OPTIONAL_HEADER.DATA_DIRECTORY[4].Size)
    record = {"version": VERSION, "status": "private-candidate", "source_head": manifest["source_head"],
              "inno": pin, "inno_compiler_input_sha256": compiler_files, "name": setup.name,
              "bytes": setup.stat().st_size, "sha256": digest(setup), "signature_present": signature_present,
              "publisher_verified": False, "portable_build_manifest_sha256": digest(payload / "BUILD_MANIFEST.json")}
    (output / "INSTALLER_MANIFEST.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
