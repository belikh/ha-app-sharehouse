"""Centralised log scrubber masking credentials, tokens, and vaulted secret substrings."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Mapping
from typing import Any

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

    def _scrub_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrubber.scrub_text(value)
        if isinstance(value, (int, float, bool, type(None))):
            return value
        if isinstance(value, bytes):
            decoded = value.decode("utf-8", errors="replace")
            scrubbed = self.scrubber.scrub_text(decoded)
            return value if scrubbed == decoded else scrubbed.encode("utf-8")
        if isinstance(value, tuple):
            return tuple(self._scrub_value(item) for item in value)
        if isinstance(value, list):
            return [self._scrub_value(item) for item in value]
        if isinstance(value, Mapping):
            return {k: self._scrub_value(v) for k, v in value.items()}
        raw = str(value)
        scrubbed = self.scrubber.scrub_text(raw)
        return value if scrubbed == raw else scrubbed

    def _scrub_args(
        self,
        args: tuple[object, ...] | Mapping[str, object] | None,
    ) -> tuple[object, ...] | dict[str, object] | None:
        if args is None:
            return None
        if isinstance(args, Mapping):
            return {k: self._scrub_value(v) for k, v in args.items()}
        if isinstance(args, tuple):
            return tuple(self._scrub_value(item) for item in args)
        return (self._scrub_value(args),)

    def _scrub_access_tuple(self, args: tuple[object, ...]) -> tuple[object, ...]:
        """Scrub cross-boundary patterns on uvicorn.access 5-tuples without breaking unpacking."""
        if len(args) != 5:
            return args
        client_addr, method, full_path, http_version, status_code = args
        request_line = f"{method} {full_path}"
        scrubbed_line = self.scrubber.scrub_text(request_line)
        if scrubbed_line == request_line:
            return args
        parts = scrubbed_line.split(" ", 1)
        new_method = parts[0]
        new_path = parts[1] if len(parts) > 1 else "[REDACTED]"
        return (client_addr, new_method, new_path, http_version, status_code)

    def filter(self, record: logging.LogRecord) -> bool:
        raw_msg = record.msg if isinstance(record.msg, str) else str(record.msg)
        candidate_msg = self.scrubber.scrub_text(raw_msg)

        if "color_message" in record.__dict__ and isinstance(record.__dict__["color_message"], str):
            record.__dict__["color_message"] = self.scrubber.scrub_text(
                record.__dict__["color_message"]
            )

        if not record.args:
            record.msg = candidate_msg
        else:
            candidate_args = self._scrub_args(record.args)
            is_access_tuple = (
                record.name == "uvicorn.access"
                and isinstance(candidate_args, tuple)
                and len(candidate_args) == 5
            )
            if is_access_tuple and isinstance(candidate_args, tuple):
                candidate_args = self._scrub_access_tuple(candidate_args)

            preserve_structured = False
            if candidate_args is not None:
                try:
                    rendered = candidate_msg % candidate_args
                except Exception:
                    rendered = None
                if rendered is not None and self.scrubber.scrub_text(rendered) == rendered:
                    preserve_structured = True

            if preserve_structured or is_access_tuple:
                record.msg = candidate_msg
                record.args = candidate_args
                if "color_message" in record.__dict__ and isinstance(
                    record.__dict__["color_message"], str
                ):
                    try:
                        cm_rendered = record.__dict__["color_message"] % candidate_args
                    except Exception:
                        record.__dict__.pop("color_message", None)
                    else:
                        if self.scrubber.scrub_text(cm_rendered) != cm_rendered:
                            record.__dict__.pop("color_message", None)
            else:
                try:
                    original_rendered = record.getMessage()
                except Exception:
                    original_rendered = raw_msg
                record.msg = self.scrubber.scrub_text(original_rendered)
                record.args = ()
                record.__dict__.pop("color_message", None)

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
