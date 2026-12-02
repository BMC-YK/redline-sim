"""JSON-lines logging on stderr (stdout is reserved for the telemetry stdout fallback)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            line["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(line)


def configure_logging(service: str) -> None:
    """Install one JSON stderr handler on the root logger (idempotent)."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = next((h for h in root.handlers if getattr(h, "redline_json", False)), None)
    if handler is None:
        handler = logging.StreamHandler(sys.stderr)
        handler.redline_json = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    handler.setFormatter(JsonFormatter(service))
    # httpx logs every request at INFO, which drowns out the lines a responder needs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
