import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from app.runtime_paths import user_data_dir


LOGGER_NAME = "local_ai_workbench.launcher"


class SafeAccessLogFilter(logging.Filter):
    """Remove query strings and omit only successful routine health probes."""

    def filter(self, record):
        arguments = record.args
        if not isinstance(arguments, tuple) or len(arguments) < 5:
            return True

        client, method, path, http_version, status_code, *remainder = arguments
        safe_path = str(path).partition("?")[0]
        record.args = (
            client,
            method,
            safe_path,
            http_version,
            status_code,
            *remainder,
        )
        return not (
            str(method).upper() == "GET"
            and safe_path in {"/api/health", "/api/ready"}
            and int(status_code) == 200
        )


def default_log_dir(environment=None):
    if environment is None:
        return user_data_dir() / "logs"
    environment = environment or os.environ
    local_app_data = environment.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "LocalAIWorkbench" / "logs"


def configure_logging(log_dir=None):
    directory = Path(log_dir) if log_dir else default_log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "launcher.log"

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    handler = RotatingFileHandler(
        log_path,
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(threadName)s %(message)s"
    ))
    logger.addHandler(handler)
    return logger, log_path
