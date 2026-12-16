import json
import logging
import logging.handlers
import os
import time
from typing import Any, Dict


# x-provider-api-key carries the caller's live OpenRouter key. It was absent
# from this set, so every request line wrote the key to the container log in
# plaintext (visible in `docker logs`).
REDACT_KEYS = {
    "authorization",
    "x-api-key",
    "x-provider-api-key",
    "x-signature",
    "openrouter_api_key",
}


# Durable log destination. `docker logs` is the only place gateway activity used
# to land, which is a ring buffer the daemon truncates on its own schedule and
# loses entirely on container recreation - so any incident older than the
# current container was unreconstructable. The repo root is bind-mounted into
# the container, so a file under it survives both.
LOG_DIR = os.getenv("GATEWAY_LOG_DIR", "logs")
LOG_FILE = os.getenv("GATEWAY_LOG_FILE", "gateway.jsonl")
LOG_MAX_BYTES = int(os.getenv("GATEWAY_LOG_MAX_BYTES", str(64 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("GATEWAY_LOG_BACKUP_COUNT", "10"))


class _UTCJsonFormatter(logging.Formatter):
    """Emit the record message as-is, stamped with a UTC timestamp and level.

    Callers hand `log_json` a dict that is already the event; wrapping it in a
    second JSON object would force every consumer to unwrap twice. Records that
    did not come through `log_json` are wrapped in a minimal envelope so a stray
    `logger.info("text")` is still parseable by the same reader.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
        stamp = f"{stamp}.{int(record.msecs):03d}Z"
        try:
            payload = json.loads(message)
            if not isinstance(payload, dict):
                raise ValueError
        except Exception:
            payload = {"event": "log", "message": message}
        enveloped = {"ts": stamp, "level": record.levelname, **payload}
        if record.exc_info:
            enveloped["exc_info"] = self.formatException(record.exc_info)
        try:
            return json.dumps(enveloped, default=str)
        except Exception:
            return json.dumps({"ts": stamp, "level": record.levelname, "message": str(payload)})


def _file_handler() -> logging.Handler | None:
    """A size-rolled file handler, or None if the path is not writable.

    Losing file logging must never take the process down, and must never take
    stderr logging down with it, so every failure here degrades to stderr-only.
    """
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(LOG_DIR, LOG_FILE),
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(_UTCJsonFormatter())
        return handler
    except Exception:
        return None


def get_logger() -> logging.Logger:
    logger = logging.getLogger("genai-gateway")
    if not logger.handlers:
        stream = logging.StreamHandler()
        stream.setFormatter(_UTCJsonFormatter())
        logger.addHandler(stream)
        file_handler = _file_handler()
        if file_handler is not None:
            logger.addHandler(file_handler)
        logger.setLevel(os.getenv("GATEWAY_LOG_LEVEL", "INFO").upper())
        # The root logger already has a handler in most deployments (uvicorn
        # installs one), and propagating would duplicate every line into it.
        logger.propagate = False
    return logger


def redact_headers(headers: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk in REDACT_KEYS:
            out[k] = "***"
        else:
            out[k] = v
    return out


def log_json(logger: logging.Logger, data: Dict[str, Any]):
    try:
        logger.info(json.dumps(data, default=str))
    except Exception:
        logger.info(str(data))
