import hashlib
import json
import zipfile

import pytest

from scripts.check_publication import main, safe_name


@pytest.mark.parametrize("name", ["../escape.txt", "a//b", "a/./b", "a/NUL.txt", "a/b. ", "a/b:stream"])
def test_ambiguous_publication_paths_are_rejected(name):
    assert not safe_name(name)


def test_exact_export_passes_and_findings_do_not_echo_sensitive_values(tmp_path, capsys):
    export = tmp_path / "export"
    export.mkdir()
    reviewed = b"approved release documentation"
    (export / "README.md").write_bytes(reviewed)
    manifest = tmp_path / "review.json"
    manifest.write_text(json.dumps({"README.md": hashlib.sha256(reviewed).hexdigest()}))
    assert main([str(manifest), str(export)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "PASS"

    synthetic = "example-sensitive-file-name"
    (export / synthetic).write_text("fixture")
    (export / "README.md").write_bytes(b"Build folder C:\\Users\\example")
    assert main([str(manifest), str(export)]) == 1
    output = capsys.readouterr().out
    assert synthetic not in output
    assert "Users" not in output
    assert {finding["category"] for finding in json.loads(output)["findings"]} == {
        "unexpected-path", "digest-mismatch", "workstation-path",
    }


def test_portable_zip_rejects_windows_aliases_without_extracting(tmp_path, capsys):
    archive = tmp_path / "fixture.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("README.md", b"test")
        stream.writestr("readme.md", b"test")
        stream.writestr("../escape.txt", b"test")
    manifest = tmp_path / "review.json"
    manifest.write_text(json.dumps({"README.md": hashlib.sha256(b"test").hexdigest()}))
    assert main([str(manifest), str(archive)]) == 1
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert {"duplicate-archive-name", "private-or-invalid-path"} <= {f["category"] for f in findings}
    assert not (tmp_path / "escape.txt").exists()
