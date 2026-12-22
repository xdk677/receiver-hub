"""Bounded rotating file logging for unattended bridge runs."""

from __future__ import annotations

import logging
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path


def log_path_for_config(config_path: Path) -> Path:
    return config_path.parent / "logs" / "bridge.log"


class RuntimeFileLogger:
    """A small, independently owned rotating logger safe for worker threads."""

    def __init__(
        self,
        path: str | Path,
        *,
        max_bytes: int = 1024 * 1024,
        backup_count: int = 3,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._logger = logging.getLogger(f"serial_lan_bridge.runtime.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        handler = RotatingFileHandler(
            self.path,
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        self._handler = handler
        self._logger.addHandler(handler)
        self._lock = threading.Lock()
        self._closed = False

    def write(self, level: str, message: str) -> None:
        normalized = level.upper()
        if normalized == "DEBUG":
            return
        method = {
            "WARNING": self._logger.warning,
            "WARN": self._logger.warning,
            "ERROR": self._logger.error,
            "CRITICAL": self._logger.critical,
        }.get(normalized, self._logger.info)
        with self._lock:
            if not self._closed:
                method(message)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._logger.removeHandler(self._handler)
            self._handler.flush()
            self._handler.close()
