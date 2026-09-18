"""PII-safe JSON logger.

Every eventlex module imports ``get_logger()`` from here instead of stdlib ``logging``.
Structured payloads passed via ``extra={...}`` are walked before emit:

1. A dict containing a ``raw`` key raises :class:`PIILeakError`. Raw telemetry events must
   never reach a log sink, and the failure is deliberately loud rather than silently dropped.
2. Keys in :data:`PII_STRIP_KEYS` are replaced with ``***redacted***`` at any depth.
3. String values shaped like national-id or account numbers are redacted.

The guard runs as a handler *filter* so the exception propagates to the caller; a formatter-only
check would be swallowed by ``Handler.handleError`` and defeat the fail-closed guarantee.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from typing import Any

__all__ = ["get_logger", "PIILeakError", "PII_STRIP_KEYS", "PII_BANNED_KEYS"]


class PIILeakError(Exception):
    """Raised when a log payload contains a banned key (``raw``) or a value the guard refuses to emit."""


PII_STRIP_KEYS = frozenset(
    {
        "account_number",
        "accountNumber",
        "bank_account_number",
        "bankAccountNumber",
        "routing_number",
        "routingNumber",
        "ssn",
        "national_id",
        "taxId",
        "tax_id",
        "passcode",
        "password",
        "refresh_token",
        "access_token",
        "session_token",
        "api_key",
        "secret",
    }
)

PII_BANNED_KEYS = frozenset({"raw"})

SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
ACCOUNT_NUMBER_RE = re.compile(r"\b\d{8,17}\b")  # broad on purpose
REDACTED = "***redacted***"


def _sanitize(value: Any, _path: str = "$") -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in PII_BANNED_KEYS:
                raise PIILeakError(
                    f"Banned key {k!r} in log payload at {_path}.{k}; raw event JSON must never be logged."
                )
            if k in PII_STRIP_KEYS:
                out[k] = REDACTED
                continue
            out[k] = _sanitize(v, f"{_path}.{k}")
        return out
    if isinstance(value, list):
        return [_sanitize(v, f"{_path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, str):
        if SSN_RE.fullmatch(value) or ACCOUNT_NUMBER_RE.fullmatch(value):
            return REDACTED
        stripped = SSN_RE.sub(REDACTED, value)
        return ACCOUNT_NUMBER_RE.sub(REDACTED, stripped)
    return value


# Well-known context keys lifted to the top level of each record.
_PAYLOAD_KEYS = (
    "run_id",
    "asset_id",
    "source",
    "scope",
    "stage",
    "action",
    "consumer_id",
    "consumer_version",
)

_STANDARD_RECORD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys()) | {
    "taskName",
    "asctime",
    "message",
}


def _extract_extra(record: logging.LogRecord) -> dict[str, Any]:
    reserved = _STANDARD_RECORD_ATTRS | set(_PAYLOAD_KEYS)
    return {k: v for k, v in record.__dict__.items() if k not in reserved}


class _PIIGuardFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        extra = _extract_extra(record)
        if extra:
            _sanitize(extra)
        return True


class _JsonPIIFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "func": record.funcName,
            "line": record.lineno,
        }
        for key in _PAYLOAD_KEYS:
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val
        extra = _extract_extra(record)
        if extra:
            payload["extra"] = _sanitize(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


_configured = False


def _configure_root() -> None:
    global _configured
    if _configured:
        return
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonPIIFormatter())
    handler.addFilter(_PIIGuardFilter())
    root.addHandler(handler)
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    root.setLevel(getattr(logging, level_name, logging.INFO))
    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Return a logger that emits sanitized JSON. Import this instead of stdlib ``logging``."""
    _configure_root()
    return logging.getLogger(name)
