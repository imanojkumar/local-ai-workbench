from unittest.mock import Mock
from dataclasses import replace

from launcher import tray_app
from launcher.single_instance import ERROR_ALREADY_EXISTS, SingleInstance


def test_generated_tray_icon_is_local_rgba_artwork():
    image = tray_app.create_tray_icon(64)

    assert image.mode == "RGBA"
    assert image.size == (64, 64)
    assert image.getbbox() is not None


def test_duplicate_launcher_exits_without_starting_backend(monkeypatch):
    duplicate_message = Mock()
    monkeypatch.setattr(tray_app, "show_duplicate_message", duplicate_message)
    application = tray_app.TrayApplication.__new__(tray_app.TrayApplication)
    application.instance_lock = Mock()
    application.instance_lock.acquire.return_value = False
    application.controller = Mock()

    assert application.run() == 2
    application.controller.start_backend.assert_not_called()
    duplicate_message.assert_called_once()


def test_windows_mutex_detects_duplicate_and_releases_handle():
    class FakeKernel:
        def __init__(self):
            self.closed = []

        def CreateMutexW(self, _security, _owner, _name):
            return 1234

        def GetLastError(self):
            return ERROR_ALREADY_EXISTS

        def CloseHandle(self, handle):
            self.closed.append(handle)
            return True

    kernel = FakeKernel()
    lock = SingleInstance(kernel32=kernel)

    assert lock.acquire() is False
    assert kernel.closed == [1234]
    assert lock.handle is None


def test_refresh_skips_overlapping_status_poll():
    application = tray_app.TrayApplication.__new__(tray_app.TrayApplication)
    application._refresh_lock = __import__("threading").Lock()
    application.controller = Mock()
    application._refresh_lock.acquire()
    try:
        application._refresh()
    finally:
        application._refresh_lock.release()

    application.controller.snapshot.assert_not_called()


def test_tray_menu_exposes_failure_detail_and_hides_empty_detail(monkeypatch):
    monkeypatch.setattr(tray_app.pystray, "Icon", Mock())
    application = tray_app.TrayApplication(Mock())
    detail = "Workbench backend exited during startup (exit code 1). Open View Logs."
    application.snapshot = replace(application.snapshot, detail=detail)
    item = next(item for item in application._menu().items if item.text == detail)
    assert item.visible is True
    assert item.enabled is False
    application.snapshot = replace(application.snapshot, detail="")
    assert item.visible is False
