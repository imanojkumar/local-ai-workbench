import threading
from pathlib import Path

from PIL import Image, ImageDraw

from .controller import ControllerError, RuntimeSnapshot, WorkbenchController
from .logging_config import configure_logging
from .single_instance import SingleInstance, show_duplicate_message
from .tray_library import tray_library
from app.version import VERSION
from app.runtime_paths import application_dir, is_frozen, resource_root

pystray = tray_library()


def create_tray_icon(size=64):
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    margin = max(2, size // 16)
    draw.ellipse(
        (margin, margin, size - margin, size - margin),
        fill=(20, 24, 32, 255),
    )
    ring = max(2, size // 12)
    draw.ellipse(
        (size * 0.22, size * 0.22, size * 0.78, size * 0.78),
        outline=(245, 247, 250, 255),
        width=ring,
    )
    dot = size * 0.13
    draw.ellipse(
        (size * 0.68, size * 0.68, size * 0.68 + dot, size * 0.68 + dot),
        fill=(34, 197, 94, 255),
    )
    return image


class TrayApplication:
    def __init__(self, controller, instance_lock=None, poll_seconds=2.0):
        self.controller = controller
        self.instance_lock = instance_lock or SingleInstance()
        self.poll_seconds = poll_seconds
        self.stop_event = threading.Event()
        self._refresh_lock = threading.Lock()
        self.snapshot = RuntimeSnapshot(
            "stopped", "Workbench: Stopped", "unknown", "Ollama: Unknown",
            False, False, False, True, False, False, False,
        )
        self.icon = pystray.Icon(
            "LocalAIWorkbench",
            (Image.open(resource_root() / "assets/workbench.ico").convert("RGBA")
             if is_frozen() else create_tray_icon()),
            f"Local AI Workbench {VERSION}",
            self._menu(),
        )

    def _menu(self):
        return pystray.Menu(
            pystray.MenuItem("Local AI Workbench", None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(lambda _item: self.snapshot.workbench_label, None, enabled=False),
            pystray.MenuItem(lambda _item: self.snapshot.ollama_label, None, enabled=False),
            pystray.MenuItem(
                lambda _item: self.snapshot.detail or " ", None, enabled=False,
                visible=lambda _item: bool(self.snapshot.detail),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Open Workbench", self._action(self.controller.open_workbench),
                enabled=lambda _item: self.snapshot.can_open,
                default=True,
            ),
            pystray.MenuItem(
                "Start Ollama", self._action(self.controller.start_ollama),
                enabled=lambda _item: self.snapshot.can_start_ollama,
            ),
            pystray.MenuItem(
                "Restart Ollama", self._action(self.controller.restart_ollama),
                enabled=lambda _item: self.snapshot.can_restart_ollama,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Start Workbench", self._action(self.controller.start_backend),
                enabled=lambda _item: self.snapshot.can_start_backend,
            ),
            pystray.MenuItem(
                "Stop Workbench", self._action(self.controller.stop_backend),
                enabled=lambda _item: self.snapshot.can_stop_backend,
            ),
            pystray.MenuItem("View Logs", self._action(self.controller.view_logs)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", self._exit),
        )

    def _action(self, operation):
        def callback(_icon=None, _item=None):
            def run_operation():
                try:
                    operation()
                except ControllerError as exc:
                    self.controller.logger.warning("Tray action was unavailable: %s", exc)
                except Exception:
                    self.controller.logger.exception("Tray action failed")
                finally:
                    self._refresh()

            threading.Thread(target=run_operation, name="TrayAction", daemon=True).start()
        return callback

    def _refresh(self):
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            previous = self.snapshot
            self.snapshot = self.controller.snapshot()
            if (
                previous.workbench_state != self.snapshot.workbench_state
                or previous.ollama_state != self.snapshot.ollama_state
            ):
                self.controller.logger.info(
                    "Status changed: %s; %s",
                    self.snapshot.workbench_label,
                    self.snapshot.ollama_label,
                )
            self.icon.update_menu()
        except Exception:
            self.controller.logger.exception("Tray status refresh failed")
        finally:
            self._refresh_lock.release()

    def _poll(self):
        while not self.stop_event.wait(self.poll_seconds):
            self._refresh()

    def _exit(self, _icon=None, _item=None):
        self.stop_event.set()
        try:
            self.controller.close()
        except Exception:
            self.controller.logger.exception("Tray shutdown failed")
        finally:
            self.instance_lock.release()
            self.icon.stop()

    def run(self):
        if not self.instance_lock.acquire():
            show_duplicate_message()
            return 2

        from app.services.inference import SESSION
        from app.version import BUILD_ID, VERSION
        self.controller.logger.info("Tray launcher started version=%s build=%s session=%s", VERSION, BUILD_ID, SESSION)
        try:
            self.controller.start_backend(open_browser=True)
        except ControllerError as exc:
            self.controller.logger.error("Initial backend startup failed: %s", exc)
        self._refresh()
        threading.Thread(target=self._poll, name="TrayStatusPoll", daemon=True).start()
        try:
            self.icon.run()
        finally:
            if not self.stop_event.is_set():
                self._exit()
            self.controller.logger.info("Tray launcher exited")
        return 0


def main():
    root = application_dir()
    logger, log_path = configure_logging()
    controller = WorkbenchController(root, logger, log_path)
    return TrayApplication(controller).run()
