"""Frozen executable dispatch; diagnostic modes never start Ollama or downloads."""
import logging
import os
import sys


def main(role):
    for stream in ("stdout", "stderr"):
        if getattr(sys, stream) is None:
            setattr(sys, stream, open(os.devnull, "w", encoding="utf-8"))
    try:
        if len(sys.argv) > 1:
            from launcher.portable_diagnostics import command
            return command(role, sys.argv[1:])
        if role == "tray":
            from launcher.tray_app import main as run
        else:
            from launcher.backend_runner import main as run
        return run() or 0
    except Exception:
        from launcher.logging_config import configure_logging
        logger, _ = configure_logging()
        logger.exception("%s executable startup failed", role)
        if role == "tray":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                "Workbench could not start. See %LOCALAPPDATA%\\LocalAIWorkbench\\logs\\launcher.log.",
                "Local AI Workbench", 0x10)
        return 1
