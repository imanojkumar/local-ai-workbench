"""Launch frozen diagnostics from a new path with Python absent from PATH.

Leaves evidence and its disposable relocation copy for owner inspection.
Never terminates an existing Workbench/Ollama process.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def main():
    source = Path(sys.argv[1]).resolve()
    assert (source / "BUILD_MANIFEST.json").is_file()
    scratch = Path(tempfile.mkdtemp(prefix="Workbench portable Ω "))
    relocated = scratch / "Relocated application" / "LocalAIWorkbench"
    shutil.copytree(source, relocated)
    evidence = scratch / "evidence"
    evidence.mkdir()
    (scratch / "profile").mkdir()
    (scratch / "working directory").mkdir()
    environment = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "LAI_CONTROLLER_TOKEN"):
        environment.pop(key, None)
    system_root = Path(environment.get("SystemRoot", r"C:\Windows"))
    environment["PATH"] = os.pathsep.join([str(system_root / "System32"), str(system_root)])
    environment["LOCALAPPDATA"] = str(scratch / "profile")
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    before = hashes(relocated)
    results = []
    for name, mode, report_name in (
        ("LocalAIWorkbench.exe", "--check-resources", "tray.json"),
        ("LocalAIWorkbenchBackend.exe", "--check-resources", "backend.json"),
        ("LocalAIWorkbench.exe", "--verify-runtime", "runtime.json"),
    ):
        report = evidence / report_name
        process = subprocess.Popen([str(relocated / name), mode, str(report)],
            cwd=scratch / "working directory", env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW, shell=False)
        try:
            output, _ = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            # This exact disposable diagnostic child was created above, never a
            # discovered application process. No process-name enumeration/kills.
            process.terminate()
            process.communicate(timeout=5)
            raise RuntimeError(f"Diagnostic child timed out: {name}; inspect {scratch}")
        payload = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else {"error": "No diagnostic report", "output": output.decode(errors="replace")}
        results.append({"executable": name, "mode": mode, "exit_code": process.returncode, "report": payload})
        if mode == "--check-resources":
            assert process.returncode == 0, payload
            assert payload["frozen"] is True
            assert Path(payload["resource_root"]).is_relative_to(relocated)
        else:
            assert process.returncode in {0, 3}, payload
    after = hashes(relocated)
    assert before == after, "Application wrote into its relocated executable directory"
    result = {"relocated_directory": str(relocated), "evidence_directory": str(evidence),
              "python_removed_from_path": True, "source_directory_not_used_as_cwd": True,
              "application_files_unchanged": True, "results": results,
              "clean_machine_test": False, "tray_event_loop_test": False}
    destination = source.parent / "VERIFICATION.json"
    destination.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
