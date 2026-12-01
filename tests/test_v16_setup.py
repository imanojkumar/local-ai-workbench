import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import setup_api
from app.main import app
from app.services import hardware, model_advisor as advisor, prerequisite as prereq, setup_settings as settings
from app.services import ollama_service as ollama


GIB = 1024**3
ORIGIN = "http://127.0.0.1:8000"


def runtime(state="operational", models=(), **overrides):
    return {
        "state": state, "api": state, "version": "0.40.18" if state == "operational" else None,
        "models": list(models) if state == "operational" else None, "owned": False,
        "configured_model_path": None, "effective_model_path": None, "can_configure_model_path": True,
        "proposed_model_path": r"C:\Ollama\OllamaModels", "endpoint": prereq.DEFAULT_ENDPOINT,
        "executable": None, **overrides,
    }


@pytest.fixture
def setup_client(tmp_path, monkeypatch):
    config = tmp_path / "workbench-data"
    monkeypatch.setattr(settings, "user_data_dir", lambda: config)
    monkeypatch.setattr(setup_api, "user_data_dir", lambda: config)
    monkeypatch.setattr(setup_api, "installed_workbench", lambda: True)
    monkeypatch.setattr(prereq, "discover", AsyncMock(return_value=runtime()))
    monkeypatch.setattr(setup_api, "install", prereq.OllamaInstall())
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 42001)) as client:
        token = client.get("/api/local-session").json()["csrf_token"]
        yield client, {"Origin": ORIGIN, "X-CSRF-Token": token}, config


@pytest.mark.parametrize("route", ["state", "profile", "storage", "advice", "review", "complete", "install", "cancel"])
def test_setup_routes_require_same_origin_session(setup_client, route):
    client, headers, _ = setup_client
    assert client.post(f"/api/setup/{route}", json={}, headers={"Origin": ORIGIN}).status_code == 403
    assert client.post(f"/api/setup/{route}", json={}, headers={**headers, "Origin": "https://example.invalid"}).status_code == 403


def test_no_install_or_model_pull_from_selection(setup_client, monkeypatch):
    client, headers, config = setup_client
    monkeypatch.setattr(prereq, "discover", AsyncMock(return_value=runtime("absent")))
    begin = Mock()
    monkeypatch.setattr(setup_api.install, "begin", begin)
    payload = {"choice": "skip", "model": "qwen3:0.6b"}
    assert client.post("/api/setup/review", json=payload, headers=headers).status_code == 200
    assert not config.exists()
    result = client.post("/api/setup/complete", json=payload, headers=headers).json()
    assert result["completed"] and not result["first_run"]
    assert result["backend_ready"] and result["runtime"]["state"] == "absent"
    assert result["selected_model_state"] == "inventory_unavailable"
    assert settings.load_settings()["selected_model"] == "qwen3:0.6b"
    begin.assert_not_called()


def test_setup_completion_requires_prerequisite_if_selected(setup_client, monkeypatch):
    client, headers, config = setup_client
    monkeypatch.setattr(prereq, "discover", AsyncMock(return_value=runtime("absent")))
    result = client.post("/api/setup/complete", headers=headers, json={"choice": "install"})
    assert result.status_code == 422
    assert not config.exists()


def test_installed_model_alias_is_verified_by_inventory(setup_client, monkeypatch):
    client, headers, _ = setup_client
    monkeypatch.setattr(prereq, "discover", AsyncMock(return_value=runtime(models=["qwen3:0.6b"])))
    result = client.post("/api/setup/complete", headers=headers, json={"choice": "reuse", "model": "library/qwen3:0.6b"})
    assert result.json()["selected_model_state"] == "verified_installed"


def test_install_consent_and_version_pin(setup_client, monkeypatch):
    client, headers, _ = setup_client
    begin = Mock(return_value={"stage": "downloading"})
    monkeypatch.setattr(setup_api.install, "begin", begin)
    assert client.post("/api/setup/install", headers=headers, json={"version": prereq.PIN["version"]}).status_code == 422
    assert client.post("/api/setup/install", headers=headers, json={"version": "0.0.0", "confirmed": True}).status_code == 409
    begin.assert_not_called()
    assert client.post("/api/setup/install", headers=headers, json={"version": prereq.PIN["version"], "confirmed": True}).status_code == 200
    begin.assert_called_once()


@pytest.mark.parametrize("value", [
    "https://localhost:11434", "http://10.1.0.1:11434", "http://localhost:11434/api",
    "http://user@localhost:11434", "http://127.0.0.1:11434?evil=1", "http://127.0.0.1",
])
def test_custom_ollama_api_accepts_only_loopback_root(value):
    with pytest.raises(ValueError):
        settings.local_endpoint(value)


def test_selected_endpoint_requires_probe_and_restart(setup_client, monkeypatch):
    client, headers, _ = setup_client
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setattr(prereq, "probe_api", AsyncMock(return_value=runtime()))
    result = client.post("/api/setup/complete", headers=headers, json={
        "choice": "connect", "endpoint": "http://localhost:11435",
    })
    assert result.status_code == 200
    assert result.json()["pending_endpoint"] == "http://127.0.0.1:11435"
    prereq.probe_api.assert_awaited_once_with("http://127.0.0.1:11435")


def test_writable_unicode_storage_and_per_user_persistence(setup_client, tmp_path, monkeypatch):
    client, headers, config = setup_client
    destination = tmp_path / "Models Ω 空"
    inherited = tmp_path / "Existing"
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    monkeypatch.setattr(settings, "inherited_model_path", lambda: None)
    result = client.post("/api/setup/complete", headers=headers, json={"choice": "reuse", "model_path": str(destination)})
    assert result.status_code == 200
    assert config.is_dir() and not destination.exists()
    assert settings.load_settings()["model_path"] == str(destination)
    assert ollama._start_environment()["OLLAMA_MODELS"] == str(destination)
    monkeypatch.setenv("OLLAMA_MODELS", str(inherited))
    assert ollama._start_environment()["OLLAMA_MODELS"] == str(inherited)
    settings.save_settings({"completed": False})
    assert settings.load_settings()["model_path"] == str(destination)


@pytest.mark.parametrize("drive_type,removable,error", [
    (3, False, None),
    (2, True, None),
    (0, None, "unavailable"),
    (1, None, "unavailable"),
    (4, None, "fixed or removable"),
    (5, None, "fixed or removable"),
    (6, None, "fixed or removable"),
])
def test_model_storage_drive_policy(setup_client, tmp_path, monkeypatch, drive_type, removable, error):
    client, headers, config = setup_client
    monkeypatch.setattr(settings, "_windows_drive_type", lambda _: drive_type)
    usage = Mock(return_value=SimpleNamespace(free=2 * GIB, total=4 * GIB))
    monkeypatch.setattr(settings.shutil, "disk_usage", usage)

    response = client.post("/api/setup/storage", headers=headers, json={"path": str(tmp_path / "models")})

    assert not config.exists()
    if error:
        assert response.status_code == 422 and error in response.json()["detail"]
        usage.assert_not_called()
    else:
        assert response.status_code == 200
        result = response.json()
        assert result["removable"] is removable and not result["write_checked"]
        assert (result["free_bytes"], result["capacity_bytes"]) == (2 * GIB, 4 * GIB)
        usage.assert_called_once_with(tmp_path)


def test_restricted_path_rejected_without_writing_config(setup_client, tmp_path, monkeypatch):
    client, headers, config = setup_client
    guard = Mock(side_effect=PermissionError("restricted"))
    monkeypatch.setattr(settings.tempfile, "TemporaryFile", guard)
    result = client.post("/api/setup/complete", headers=headers, json={"choice": "reuse", "model_path": str(tmp_path / "restricted")})
    assert result.status_code == 422 and not config.exists()


def test_existing_configuration_and_application_payload_are_preserved(setup_client, tmp_path, monkeypatch):
    client, headers, config = setup_client
    settings.save_settings({"model_path": str(tmp_path / "keep")})
    monkeypatch.setattr(prereq, "discover", AsyncMock(return_value=runtime(can_configure_model_path=False)))
    result = client.post("/api/setup/complete", headers=headers, json={"choice": "reuse", "model_path": str(tmp_path / "new")})
    assert result.status_code == 422
    assert settings.load_settings()["model_path"] == str(tmp_path / "keep")
    assert client.post("/api/setup/storage", headers=headers, json={"path": str(config / "models")}).status_code == 422


def test_invalid_configuration_never_overwritten(setup_client):
    _, _, config = setup_client
    config.mkdir()
    file = config / "setup.json"
    file.write_text("malformed")
    with pytest.raises(ValueError):
        settings.save_settings({"completed": True})
    assert file.read_text() == "malformed"


@pytest.mark.parametrize("vendor", ["NVIDIA", "AMD", "Intel"])
def test_gpu_fixture_and_integrated_memory_are_distinct(vendor):
    gpus = [
        {"vendor": "Intel", "kind": "integrated", "dedicated_bytes": None, "shared_limit_bytes": 8 * GIB, "direct3d12": True},
        {"vendor": vendor, "kind": "discrete", "dedicated_bytes": 8 * GIB, "shared_limit_bytes": 8 * GIB, "direct3d12": True},
    ]
    profile = {"memory": {"available_bytes": 3 * GIB}, "gpus": gpus}
    answer = advisor.recommend(profile, installed=[], free_bytes=80 * GIB, context=4096)
    small = next(entry for entry in answer["models"] if entry["id"] == "qwen3:0.6b")
    assert small["suitability"] == "gpu_candidate"
    assert "excluded from dedicated capacity" in small["reason"]


def test_no_aggregation_of_multiple_gpus_unknown_and_shared_memory():
    gpus = [
        {"kind": "discrete", "dedicated_bytes": 4 * GIB, "direct3d12": True},
        {"kind": "discrete", "dedicated_bytes": 4 * GIB, "direct3d12": True},
        {"kind": "integrated", "dedicated_bytes": None, "direct3d12": True, "shared_limit_bytes": 16 * GIB},
        {"kind": None, "dedicated_bytes": None, "direct3d12": None},
    ]
    result = advisor.recommend({"memory": {"available_bytes": 3 * GIB}, "gpus": gpus}, installed=[], free_bytes=80 * GIB, context=8192)
    big = next(entry for entry in result["models"] if entry["id"] == "deepseek-r1:8b")
    assert big["suitability"] == "limited"


def test_cpu_only_constrained_ram_low_disk_and_installed_priority():
    profile = {"memory": {"available_bytes": 8 * GIB}, "gpus": []}
    result = advisor.recommend(profile, installed=["gemma3:4b"], free_bytes=600_000_000, context=2048)
    assert len(result["models"]) == 6 and result["models"][0]["installed"]
    assert result["models"][0]["id"] == "gemma3:4b"
    assert any(entry["suitability"] == "storage_blocked" for entry in result["models"])
    assert any(entry["suitability"] == "cpu_candidate" for entry in result["models"])
    result = advisor.recommend({"memory": {"available_bytes": None}, "gpus": None}, installed=None, free_bytes=None, context=8192)
    assert all(entry["installed"] is None and entry["suitability"] == "unknown" for entry in result["models"])


def test_invalid_catalogue_records_are_excluded():
    catalogue = {"version": "test", "source": "fixture", "models": [{"id": "../broken"}, {"id": "fake:cloud", "bytes": 1}]}
    result = advisor.recommend({"memory": {"available_bytes": None}}, installed=None, free_bytes=None, context=4096, catalogue=catalogue)
    assert result["models"] == []


def test_native_hardware_inventory_is_independent(monkeypatch):
    if hardware.os.name != "nt":
        pytest.skip("Windows native hardware APIs")
    monkeypatch.setattr(hardware, "windows_adapters", Mock(side_effect=OSError("No adapter access")))
    monkeypatch.setattr(hardware, "registry_text", lambda _key, name: "26300" if name == "CurrentBuildNumber" else None)
    profile = hardware.inventory()
    assert profile["windows"]["build"] == 26300 and profile["cpu"]["physical_cores"]
    assert profile["memory"]["available_bytes"] and profile["gpus"] is None


@pytest.mark.parametrize(("state", "executable", "present", "expected"), [
    ("operational", None, False, "operational"),
    ("offline", r"D:\Apps\Ollama\ollama.exe", True, "installed_offline"),
    ("offline", None, False, "absent"),
    ("offline", None, True, "inaccessible"),
    ("incompatible", None, False, "incompatible"),
])
def test_discovery_distinguishes_prerequisite_states(monkeypatch, state, executable, present, expected):
    monkeypatch.setattr(prereq, "discovered_installation", lambda: (executable, present))
    monkeypatch.setattr(prereq, "probe_api", AsyncMock(return_value={"api": state, "version": None, "models": None}))
    monkeypatch.setattr(settings, "inherited_model_path", lambda: r"R:\Existing Models")
    result = asyncio.run(prereq.discover(prereq.DEFAULT_ENDPOINT))
    assert result["state"] == expected
    assert result["configured_model_path"] == r"R:\Existing Models"
    assert result["effective_model_path"] is None and not result["can_configure_model_path"]


@pytest.mark.parametrize(("port_is_free", "expected"), [(True, "offline"), (False, "inaccessible")])
def test_windows_generic_connect_error_checks_local_port(monkeypatch, port_is_free, expected):
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        Mock(side_effect=httpx.ConnectError("All connection attempts failed"))
    ))
    monkeypatch.setattr(prereq.httpx, "AsyncClient", lambda **_options: client)
    monkeypatch.setattr(prereq, "loopback_port_unused", Mock(return_value=port_is_free))
    result = asyncio.run(prereq.probe_api(prereq.DEFAULT_ENDPOINT))
    assert result["api"] == expected
    prereq.loopback_port_unused.assert_called_once_with(prereq.DEFAULT_ENDPOINT)


def test_download_validates_pinned_hash_and_https_redirect(tmp_path, monkeypatch):
    data = b"vendor-test"
    original_client = httpx.AsyncClient
    requests = []

    def transport(request):
        requests.append(request.url.host)
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"Location": "https://release-assets.githubusercontent.com/test"})
        return httpx.Response(200, content=data)

    monkeypatch.setattr(prereq.httpx, "AsyncClient", lambda **options:
                        original_client(transport=httpx.MockTransport(transport), **options))
    monkeypatch.setitem(prereq.PIN, "bytes", len(data))
    monkeypatch.setitem(prereq.PIN, "sha256", hashlib.sha256(data).hexdigest())
    path = tmp_path / "OllamaSetup.exe"
    asyncio.run(prereq.download_installer(path, prereq.OllamaInstall()))
    assert path.read_bytes() == data and requests == ["github.com", "release-assets.githubusercontent.com"]
    monkeypatch.setitem(prereq.PIN, "sha256", "wrong")
    with pytest.raises(prereq.PrerequisiteError, match="does not match"):
        asyncio.run(prereq.download_installer(tmp_path / "wrong.exe", prereq.OllamaInstall()))
    with pytest.raises(prereq.PrerequisiteError):
        prereq.verify_url("https://github.com.example.invalid/OllamaSetup.exe")


@pytest.mark.parametrize("error", [httpx.ReadError("offline"), httpx.RemoteProtocolError("interrupted")])
def test_prerequisite_failure_removes_partial_file_and_never_launches(tmp_path, monkeypatch, error):
    monkeypatch.setattr(prereq, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(prereq.shutil, "disk_usage", lambda _: SimpleNamespace(free=5 * GIB))

    async def fail(path, job):
        path.write_bytes(b"partial")
        raise error

    job = prereq.OllamaInstall()
    monkeypatch.setattr(job, "require_absent", AsyncMock())
    monkeypatch.setattr(prereq, "download_installer", fail)
    launch = Mock()
    monkeypatch.setattr(prereq, "launch_installer", launch)
    asyncio.run(job.run())
    assert job.status()["stage"] == "failed" and not list(tmp_path.iterdir())
    launch.assert_not_called()


@pytest.mark.parametrize("hazard", ["low-space", "unsupported-drive", "reparse-parent"])
def test_prerequisite_rejects_unsafe_staging_before_download(tmp_path, monkeypatch, hazard):
    import stat

    monkeypatch.setattr(prereq, "user_data_dir", lambda: tmp_path / "staging")
    monkeypatch.setattr(settings, "_windows_drive_type", lambda _: 4 if hazard == "unsupported-drive" else 3)
    monkeypatch.setattr(prereq.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    if hazard == "reparse-parent":
        lstat = Path.lstat

        def reparse(path):
            if path == tmp_path:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", reparse)
    download = AsyncMock()
    launch = Mock()
    monkeypatch.setattr(prereq, "download_installer", download)
    monkeypatch.setattr(prereq, "launch_installer", launch)
    job = prereq.OllamaInstall()
    job.require_absent = AsyncMock()

    asyncio.run(job.run())

    assert job.stage == "failed"
    assert "staging drive" in job.message
    download.assert_not_awaited()
    launch.assert_not_called()
    assert not list(tmp_path.glob("staging/ollama-setup-*"))


def test_prerequisite_rechecks_existing_install_after_download(tmp_path, monkeypatch):
    monkeypatch.setattr(prereq, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(prereq.shutil, "disk_usage", lambda _: SimpleNamespace(free=5 * GIB))
    monkeypatch.setattr(prereq, "download_installer", AsyncMock())
    monkeypatch.setattr(prereq, "verify_publisher", Mock())
    launch = Mock()
    monkeypatch.setattr(prereq, "launch_installer", launch)
    job = prereq.OllamaInstall()
    monkeypatch.setattr(job, "require_absent", AsyncMock(side_effect=[None, prereq.PrerequisiteError("Existing Ollama")]))
    asyncio.run(job.run())
    assert job.status()["stage"] == "failed"
    launch.assert_not_called()


@pytest.mark.parametrize("reply", ["NotSigned", "Wrong publisher"])
def test_publisher_verification_rejects_non_valid_result(tmp_path, monkeypatch, reply):
    monkeypatch.setattr(hardware, "powershell", Mock(return_value=reply))
    with pytest.raises(prereq.PrerequisiteError, match="publisher signature"):
        prereq.verify_publisher(tmp_path / "OllamaSetup.exe")


def test_cancel_download_does_not_launch_or_delete_existing_models(tmp_path, monkeypatch):
    keep = tmp_path / "existing-model"
    keep.write_bytes(b"keep")
    monkeypatch.setattr(prereq, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(prereq.shutil, "disk_usage", lambda _: SimpleNamespace(free=5 * GIB))
    launch = Mock()
    monkeypatch.setattr(prereq, "launch_installer", launch)

    async def scenario():
        started = asyncio.Event()
        job = prereq.OllamaInstall()
        monkeypatch.setattr(job, "require_absent", AsyncMock())

        async def wait(path, _job):
            path.write_bytes(b"partial")
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(prereq, "download_installer", wait)
        job.stage = "downloading"
        job.task = asyncio.create_task(job.run())
        await started.wait()
        job.cancel()
        await job.task
        assert job.status()["stage"] == "cancelled"

    asyncio.run(scenario())
    assert list(tmp_path.iterdir()) == [keep] and keep.read_bytes() == b"keep"
    launch.assert_not_called()
