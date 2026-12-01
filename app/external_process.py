"""Avoid leaking frozen DLL search paths or controller secrets to external apps."""
import ctypes
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

_dll_lock = threading.RLock()


def external_environment(environment=None):
    result = dict(os.environ if environment is None else environment)
    result.pop("LAI_CONTROLLER_TOKEN", None)
    if getattr(sys, "frozen", False):
        for key in list(result):
            if key.startswith("_PYI_") or key in {"_MEIPASS2", "PYINSTALLER_RESET_ENVIRONMENT"}:
                result.pop(key, None)
        root = Path(sys._MEIPASS).resolve()
        result["PATH"] = os.pathsep.join(
            part for part in result.get("PATH", "").split(os.pathsep)
            if part and not Path(part).resolve().is_relative_to(root)
        )
    return result


@contextmanager
def external_dll_search():
    if os.name != "nt" or not getattr(sys, "frozen", False):
        yield
        return
    # SetDllDirectory is process-local. Restore even when launching fails.
    with _dll_lock:
        kernel = ctypes.windll.kernel32
        kernel.GetDllDirectoryW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p]
        kernel.GetDllDirectoryW.restype = ctypes.c_uint32
        kernel.SetDllDirectoryW.argtypes = [ctypes.c_wchar_p]
        kernel.SetDllDirectoryW.restype = ctypes.c_bool
        size = kernel.GetDllDirectoryW(0, None)
        buffer = ctypes.create_unicode_buffer(size + 1)
        kernel.GetDllDirectoryW(len(buffer), buffer)
        previous = buffer.value
        if not kernel.SetDllDirectoryW(None):
            raise ctypes.WinError()
        try:
            yield
        finally:
            if not kernel.SetDllDirectoryW(previous or None):
                raise ctypes.WinError()


def open_external(operation, argument):
    with external_dll_search():
        return operation(argument)
