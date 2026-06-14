"""
Structured logging for live, demo, and backtest runs.

Long-running trading services stay observable through
clear module boundaries and local mirrors. This module provides the same idea in
a small project-native form: human-readable console logs plus JSONL logs that
the dashboard can tail from a shared Docker volume.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


DEFAULT_LOG_FILE = Path("state") / "logs" / "qf635.jsonl"


class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def get_log_file() -> Path:
    return Path(os.getenv("QF635_LOG_FILE", str(DEFAULT_LOG_FILE)))


def setup_logging(
    level: str | int = "INFO",
    log_file: str | Path | None = None,
    max_bytes: int = 5_000_000,
    backup_count: int = 5,
) -> Path:
    path = Path(log_file) if log_file is not None else get_log_file()
    path.parent.mkdir(parents=True, exist_ok=True)

    numeric_level = (
        level if isinstance(level, int) else getattr(logging, level.upper(), logging.INFO)
    )
    root = logging.getLogger()
    root.setLevel(numeric_level)
    root.handlers.clear()

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)-5.5s] %(name)s: %(message)s"
        )
    )
    console_handler.setLevel(numeric_level)

    file_handler = RotatingFileHandler(
        filename=path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonLineFormatter())
    file_handler.setLevel(numeric_level)

    root.addHandler(console_handler)
    root.addHandler(file_handler)
    logging.getLogger(__name__).info("logging initialized | file=%s", path)
    return path


def read_recent_jsonl(log_file: str | Path | None = None, limit: int = 80) -> list[dict[str, Any]]:
    path = Path(log_file) if log_file is not None else get_log_file()
    if not path.exists():
        return []

    rows: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as file:
            for line in file.readlines()[-limit:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    rows.append({"ts": "-", "level": "RAW", "message": line})
    except OSError:
        return []
    return rows
