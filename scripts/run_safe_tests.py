"""Run units without real process launches, process termination or socket connects."""
import logging
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def guard(event, _arguments):
    if event == "socket.connect":
        # Windows implements asyncio's private wakeup socketpair over loopback.
        # Permit only that exact stdlib function, not application HTTP traffic.
        pair = getattr(socket, "_fallback_socketpair", None)
        if pair is not None and sys._getframe(1).f_code is pair.__code__:
            return
    if event in {"subprocess.Popen", "os.system", "os.startfile", "os.startfile/2", "os.kill", "socket.connect"}:
        raise RuntimeError("Unit suite blocked external side effect: " + event)


def main():
    sys.addaudithook(guard)
    import pytest
    with tempfile.TemporaryDirectory(prefix="lai-g2-tests-") as temporary:
        try:
            return pytest.main([str(ROOT / "tests"), "-q", "-p", "no:cacheprovider", "--basetemp", str(Path(temporary) / "pytest")])
        finally:
            logging.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
