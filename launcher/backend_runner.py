"""Uvicorn entry point used only by the owned tray-controller subprocess."""

import logging

import uvicorn

from app.main import app
from launcher.logging_config import SafeAccessLogFilter
from app.runtime_paths import is_frozen, user_data_dir
from app.services.inference import log_event
from app.version import VERSION, BUILD_ID


def main():
    logging_options = {}
    if is_frozen():
        directory = user_data_dir() / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        logging_options["log_config"] = {
            "version": 1, "disable_existing_loggers": False,
            "formatters": {"standard": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
            "handlers": {"file": {"class": "logging.handlers.RotatingFileHandler",
                "filename": str(directory / "backend.log"), "maxBytes": 1_000_000,
                "backupCount": 5, "encoding": "utf-8", "formatter": "standard"}},
            "loggers": {name: {"handlers": ["file"], "level": "INFO", "propagate": False}
                        for name in ("uvicorn", "uvicorn.error", "uvicorn.access")},
        }
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=8000,
        log_level="info",
        access_log=True,
        loop="asyncio",
        http="h11",
        ws="none",
        proxy_headers=False,
        # Explicit True/False makes Uvicorn patch its own default/access
        # formatters. Our frozen file formatter is plain logging, already
        # colorless, and must not enter that default-formatter-only branch.
        use_colors=None if is_frozen() else False,
        **logging_options,
    )
    access_logger = logging.getLogger("uvicorn.access")
    for current_filter in list(access_logger.filters):
        if isinstance(current_filter, SafeAccessLogFilter):
            access_logger.removeFilter(current_filter)
    access_logger.addFilter(SafeAccessLogFilter())
    log_event("backend_start", version=VERSION, build=BUILD_ID)
    server = uvicorn.Server(config)
    app.state.controller_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
