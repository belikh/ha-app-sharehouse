"""Centralized log scrubber masking credentials, tokens, and vaulted secret substrings."""

from __future__ import annotations

import logging
import re
import threading

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization|x-supervisor-token|x-up-authenticity-signature|"
    r"x-redbark-signature|x-sharehouse-signature|webhook-signature|"
    r"password|passphrase|secret|api_key|access_token|refresh_token)\s*[:=]\s*(?!Bearer\b)([^\s,;\"']+)"
)
_UP_PAT_RE = re.compile(r"\bup:yeah:[A-Za-z0-9_-]{6,}")
_WHSEC_RE = re.compile(r"\bwhsec_[A-Za-z0-9+/=_-]{6,}")


class LogScrubber:
    """Thread-safe registry of runtime secret values to redact from all log output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register_secret(self, value: str | None) -> None:
        if not value or len(value) < 6:
            return
        with self._lock:
            self._secrets.add(value)

    def clear(self) -> None:
        with self._lock:
            self._secrets.clear()

    def scrub_text(self, text: str) -> str:
        if not text:
            return text
        masked = _BEARER_RE.sub("Bearer [REDACTED]", text)
        masked = _AUTH_HEADER_RE.sub(r"\1: [REDACTED]", masked)
        masked = _UP_PAT_RE.sub("up:yeah:[REDACTED]", masked)
        masked = _WHSEC_RE.sub("whsec_[REDACTED]", masked)

        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            if secret in masked:
                masked = masked.replace(secret, "[REDACTED]")
        return masked


class LogScrubberFilter(logging.Filter):
    """logging.Filter scrubbing log messages, formatting arguments, and tracebacks."""

    def __init__(self, scrubber: LogScrubber) -> None:
        super().__init__()
        self.scrubber = scrubber

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = self.scrubber.scrub_text(rendered)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.scrubber.scrub_text(record.exc_text)
        record.exc_info = None
        return True


def install_log_scrubber(
    scrubber: LogScrubber,
    level: int = logging.INFO,
) -> LogScrubberFilter:
    """Attach LogScrubberFilter to the root logger and uvicorn loggers."""
    filt = LogScrubberFilter(scrubber)
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(f, LogScrubberFilter) for f in root.filters):
        root.addFilter(filt)
    for handler in root.handlers:
        if not any(isinstance(f, LogScrubberFilter) for f in handler.filters):
            handler.addFilter(filt)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sharehouse"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, LogScrubberFilter) for f in lg.filters):
            lg.addFilter(filt)
    return filt
