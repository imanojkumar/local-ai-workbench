import ctypes
import os


ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Local\\LocalAIWorkbench.Tray.v1"


class SingleInstance:
    def __init__(self, name=MUTEX_NAME, kernel32=None):
        self.name = name
        self.handle = None
        self._kernel32 = kernel32

    def acquire(self):
        if os.name != "nt":
            return True
        kernel32 = self._kernel32 or ctypes.windll.kernel32
        if self._kernel32 is None:
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            raise OSError(kernel32.GetLastError(), "Could not create the launcher mutex")
        self.handle = handle
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            self.release()
            return False
        return True

    def release(self):
        if self.handle and os.name == "nt":
            kernel32 = self._kernel32 or ctypes.windll.kernel32
            kernel32.CloseHandle(self.handle)
        self.handle = None


def show_duplicate_message():
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(
            None,
            "Local AI Workbench is already running in the system tray.",
            "Local AI Workbench",
            0x40,
        )
