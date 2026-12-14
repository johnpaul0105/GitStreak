"""Logging with secret redaction.

Every log record passes through :class:`RedactingFilter`, which removes any
registered secret value and anything that looks like a GitHub token, so a
token can never reach the console, the Actions log or a run-log file even if
it ends up inside an exception message.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Set

LOGGER_NAME = "gitstreak"

_SECRETS: Set[str] = set()
_TOKEN_PATTERN = re.compile(
    r"(github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|(?i:bearer)\s+[A-Za-z0-9_\-\.]{8,})"
)
REDACTED = "***"


def register_secret(value: str) -> None:
    """Remember a secret value so it is scrubbed from every log line."""
    if value and len(value) >= 4:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _TOKEN_PATTERN.sub(REDACTED, text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            # Render the traceback now so it can be redacted too.
            formatted = logging.Formatter().formatException(record.exc_info)
            record.msg = f"{record.msg}\n{redact(formatted)}"
            record.exc_info = None
            record.exc_text = None
        return True


def setup_logging(level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level.upper())
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%dT%H:%M:%S%z"))
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    return logger


def get_logger(name: str = "") -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{name}" if name else LOGGER_NAME)


def actions_annotation(level: str, message: str) -> str:
    """Format a GitHub Actions workflow command (``::warning::`` etc.)."""
    safe = redact(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level}::{safe}"
