import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.version import CHANNEL, VERSION, WINDOWS_VERSION, release_version
from scripts.build_installer import toolchain
from scripts.prepare_windows_assets import collect_notices


def test_public_version_has_canonical_resource_metadata():
    assert VERSION == "1.0.0-rc.3"
    assert CHANNEL == "rc"
    assert WINDOWS_VERSION == (1, 0, 0, 10003)


def test_windows_order_tracks_approved_channels_and_patch_changes():
    ordered = ["1.0.0-beta.9", "1.0.0-rc.1", "1.0.0-rc.10", "1.0.0", "1.0.1-rc.1", "1.0.1"]
    values = [release_version(name)[1] for name in ordered]
    assert sorted(values) == values and len(set(values)) == len(values)


@pytest.mark.parametrize("value", ["1.0", "01.0.0", "1.0.0-rc.0", "1.0.0-rc.10000", "1.0.0-rc.1+local", "65536.0.0"])
def test_unrepresentable_windows_versions_fail_closed(value):
    with pytest.raises(ValueError):
        release_version(value)


def test_installer_requires_approved_compiler_input_record():
    with pytest.raises(ValueError, match="operator declaration"):
        toolchain(None)


def test_static_installer_source_guards_legacy_and_public_downgrade():
    script = (Path(__file__).resolve().parents[1] / "packaging/installer/Workbench.iss").read_text()
    assert "if not RegKeyExists" in script
    assert "PublicOrder" in script and "ParseVersionOrder(Previous" in script
    assert "CurrentOrder[Index] < PreviousOrder[Index]" in script
    assert script.count("CheckVersionTransition();") == 2
    assert "DriveType <> 3" in script


def test_nested_license_files_are_preserved_and_hashed(tmp_path):
    files = [Path("demo-1.dist-info/licenses/LICENSE"), Path("demo-1.dist-info/licenses/vendor/LICENSE")]
    source = tmp_path / "wheel"
    for i, name in enumerate(files):
        destination = source / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(f"notice {i}")
    dist = SimpleNamespace(metadata={"Name": "demo"}, version="1", files=files, locate_file=lambda file: source / file)
    result = collect_notices([dist], tmp_path / "notices")
    assert result[0]["path"] != result[1]["path"]
    assert result[0]["sha256"] != result[1]["sha256"]
    assert all((tmp_path / "notices" / row["path"]).is_file() for row in result)


def test_notice_windows_case_collision_is_rejected(tmp_path):
    files = [Path("demo-1.dist-info/licenses/LICENSE"), Path("demo-1.dist-info/licenses/License")]
    source = tmp_path / "wheel"
    (source / files[0]).parent.mkdir(parents=True)
    for path in files:
        (source / path).write_text("notice")
    dist = SimpleNamespace(metadata={"Name": "demo"}, version="1", files=files, locate_file=lambda file: source / file)
    with pytest.raises(ValueError, match="colliding"):
        collect_notices([dist], tmp_path / "notices")


def test_replaceable_tray_loads_from_exact_bundle_directory(tmp_path, monkeypatch):
    import sys
    from launcher.tray_library import load_package

    package = tmp_path / "replaceable" / "pystray"
    package.mkdir(parents=True)
    source = package / "__init__.py"
    source.write_text("sentinel = 'authorised-fixture'\n")
    monkeypatch.delitem(sys.modules, "pystray", raising=False)
    module = load_package(tmp_path)
    assert Path(module.__file__) == source
    assert module.sentinel == "authorised-fixture"
    assert not (package / "__pycache__").exists()
