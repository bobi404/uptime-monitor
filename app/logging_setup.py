"""Log terstruktur (JSON) ke stdout, dipakai oleh app maupun worker."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime

HANDLER_NAME = "uptime-json"

# Atribut bawaan sebuah LogRecord; selain itu dianggap field tambahan.
_RESERVED = set(vars(logging.LogRecord("x", logging.INFO, "path", 1, "msg", None, None)))
_RESERVED |= {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    """Format log satu baris JSON: waktu, level, logger, pesan, dan field tambahan."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Access log uvicorn menyimpan datanya di record.args: ubah jadi field terpisah.
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            client, method, path, http_version, status = record.args
            payload.update(
                client=client, method=method, path=path, http_version=http_version, status=status
            )
            payload["message"] = f"{method} {path} {status}"
        for key, value in record.__dict__.items():
            if key not in _RESERVED:
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str) -> None:
    """Arahkan semua log (termasuk log uvicorn) ke satu handler JSON di stdout.

    Aman dipanggil berulang (misalnya saat test membuat aplikasi berkali-kali):
    hanya handler JSON milik modul ini yang diganti; handler lain dibiarkan.
    """
    handler = next((h for h in logging.getLogger().handlers if h.name == HANDLER_NAME), None)
    if handler is None:
        handler = logging.StreamHandler(sys.stdout)
        handler.name = HANDLER_NAME
        logging.getLogger().addHandler(handler)
    handler.setFormatter(JsonFormatter())
    logging.getLogger().setLevel(level.upper())

    # uvicorn memasang handler-nya sendiri; biarkan record-nya naik ke root logger.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        for old in logger.handlers:
            logger.removeHandler(old)
            old.close()
        logger.propagate = True

    # Log library pihak ketiga sangat ramai (satu baris atau lebih per request), jadi
    # hanya peringatan ke atas yang dicetak, meskipun LOG_LEVEL=DEBUG.
    for name in ("httpx", "httpcore", "sqlalchemy"):
        logging.getLogger(name).setLevel(logging.WARNING)
