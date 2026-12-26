from __future__ import annotations

import logging
from collections.abc import MutableMapping
from typing import Any

import structlog

REDACTED_VALUE = "[REDACTED]"
SENSITIVE_KEY_MARKERS = (
    "authorization",
    "api_key",
    "webhook_secret",
    "x-signature",
    "x_signature",
    "password",
    "secret",
    "token",
)


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower()
    return any(marker in normalized for marker in SENSITIVE_KEY_MARKERS)


def _redact_value(value: Any) -> Any:
    if isinstance(value, MutableMapping):
        return {
            k: (REDACTED_VALUE if isinstance(k, str) and _is_sensitive_key(k) else _redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def redact_sensitive_fields(
    _logger: Any,
    _method_name: str,
    event_dict: MutableMapping[str, Any],
) -> dict[str, Any]:
    """Recursively redact sensitive keys across dicts and lists in structlog events."""
    redacted: dict[str, Any] = _redact_value(event_dict)
    return redacted


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structlog JSON logging with recursive secret redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_sensitive_fields,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
