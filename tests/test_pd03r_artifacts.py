"""Release-blocker regression fixtures. These tests do not invoke the native compiler."""

import json

import pytest

from scripts import build_installer, inventory_inno_inputs, seal_release_evidence


def test_inventory_rejects_missing_setup_engine(tmp_path):
    root = tmp_path / "compiler"
    root.mkdir()
    inputs = {name for group in inventory_inno_inputs.REQUIRED_GROUPS.values() for name in group}
    for name in inputs - {"Setup.e32"}:
        (root / name).write_bytes(name.encode())
    with pytest.raises(ValueError, match="Setup.e32"):
        inventory_inno_inputs.compiler_hashes(root)
    (root / "Setup.e32").write_bytes(b"isolated fictional engine")
    assert set(inventory_inno_inputs.compiler_hashes(root)) == inputs


def test_digest_inventory_is_not_an_operator_declaration(tmp_path):
    record = tmp_path / "inventory.json"
    record.write_text(json.dumps({"version": "6.7.4", "files": {"ISCC.exe": "fixture"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="operator, commercial classification and usage scope"):
        build_installer.toolchain(record)


def test_release_pair_refuses_missing_and_wrong_source_installer(tmp_path, monkeypatch):
    root = tmp_path / "candidate"
    root.mkdir()
    portable = {"version": "1.0.0-rc.4", "windows_version": [1, 0, 0, 10004], "source_head": "expected-ref"}
    assert seal_release_evidence.verified_installer(root, portable) is None
    with pytest.raises(ValueError, match="before sealing a complete candidate"):
        seal_release_evidence.verified_installer(root, portable, required=True)

    payload = root / "LocalAIWorkbench"
    payload.mkdir()
    build_manifest = payload / "BUILD_MANIFEST.json"
    build_manifest.write_bytes(b"fixture payload")
    folder = root / "installer"
    folder.mkdir()
    setup = folder / "LocalAIWorkbench-1.0.0-rc.4-win-x64-Setup.exe"
    setup.write_bytes(b"fictional fixture")
    pin = seal_release_evidence.load(seal_release_evidence.ROOT / "packaging/installer/toolchain.json")
    record = {"name": setup.name, "version": portable["version"], "status": "private-candidate",
              "source_head": "foreign-ref", "inno": pin, "bytes": setup.stat().st_size,
              "sha256": seal_release_evidence.digest(setup), "signature_present": False, "publisher_verified": False,
              "portable_build_manifest_sha256": seal_release_evidence.digest(build_manifest),
              "inno_compiler_input_sha256":
                  {name: "a" * 64 for group in inventory_inno_inputs.REQUIRED_GROUPS.values() for name in group}}
    receipt = folder / "INSTALLER_MANIFEST.json"
    receipt.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match the sealed portable"):
        seal_release_evidence.verified_installer(root, portable, required=True)

    record["source_head"] = portable["source_head"]
    receipt.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(seal_release_evidence, "pe_metadata",
                        lambda file: {"signature_present": False, "file_version": portable["windows_version"]})
    assert seal_release_evidence.verified_installer(root, portable, required=True)[0] == record
    setup.write_bytes(b"changed fictional fixture")
    with pytest.raises(ValueError, match="does not match the sealed portable"):
        seal_release_evidence.verified_installer(root, portable, required=True)


@pytest.fixture
def private_inno_record(tmp_path):
    pin = json.loads((build_installer.INSTALLER / "toolchain.json").read_bytes())
    files = {"ISCC.exe": "synthetic compiler digest"}
    inventory = tmp_path / "reviewed-inventory.json"
    inventory.write_text(json.dumps({"origin": {"sha256": pin["official_installer_sha256"]},
                                     "files": files}), encoding="utf-8")
    return {
        "version": pin["version"], "operator": "Fixture owner",
        "usage_scope": "Private development, packaging and controlled qualification",
        "decision": build_installer.PRIVATE_DEVELOPMENT, "commercial_classification": "undetermined",
        "execution_scope": "one-personal-workstation", "workstation_id": build_installer.private_workstation_id(),
        "hosted_ci_authorized": False, "public_distribution_authorized": False, "expenditure_authorized": False,
        "reviewed_inventory": str(inventory), "reviewed_inventory_sha256": build_installer.digest(inventory),
        "files": files,
    }


def test_local_private_inno_approval_is_distinct_from_commercial_status(private_inno_record, monkeypatch):
    for marker in build_installer.CI_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("CI", "false")
    build_installer.validate_operator_record(private_inno_record, "6.7.4")
    pin = json.loads((build_installer.INSTALLER / "toolchain.json").read_bytes())
    build_installer.verify_reviewed_inventory(private_inno_record, pin)


@pytest.mark.parametrize("field,value", [
    ("commercial_classification", "noncommercial"),
    ("execution_scope", "hosted-runner"),
    ("hosted_ci_authorized", True),
    ("public_distribution_authorized", True),
    ("expenditure_authorized", True),
    ("hosted_ci_authorized", "false"),
])
def test_private_inno_approval_rejects_expanded_scope(private_inno_record, field, value):
    private_inno_record[field] = value
    with pytest.raises(ValueError, match="explicit local-only scope"):
        build_installer.validate_operator_record(private_inno_record, "6.7.4")


def test_private_inno_approval_cannot_authorize_ci(private_inno_record, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(ValueError, match="cannot be used in CI"):
        build_installer.validate_operator_record(private_inno_record, "6.7.4")


def test_private_inno_approval_is_bound_to_one_workstation(private_inno_record, monkeypatch):
    for marker in build_installer.CI_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setattr(build_installer, "private_workstation_id", lambda: "different-workstation")
    with pytest.raises(ValueError, match="bound to the reviewed workstation"):
        build_installer.validate_operator_record(private_inno_record, "6.7.4")


def test_private_inno_approval_rejects_drift_in_inventory(private_inno_record):
    pin = json.loads((build_installer.INSTALLER / "toolchain.json").read_bytes())
    private_inno_record["reviewed_inventory_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="inventory digest differs"):
        build_installer.verify_reviewed_inventory(private_inno_record, pin)


def test_private_inno_approval_rejects_drift_in_reported_input_files(private_inno_record):
    pin = json.loads((build_installer.INSTALLER / "toolchain.json").read_bytes())
    private_inno_record["files"] = {"ISCC.exe": "different compiler digest"}
    with pytest.raises(ValueError, match="does not match the reviewed"):
        build_installer.verify_reviewed_inventory(private_inno_record, pin)
