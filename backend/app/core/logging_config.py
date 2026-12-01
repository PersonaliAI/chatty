"""Enterprise Structured JSON Logging and Sensitive Data Masking.

Provides:
  * request_id_var: ContextVar carrying the active request's X-Request-ID across
    async tasks, log records, and downstream service calls.
  * StructuredJsonFormatter: Formats log records into JSON with ISO timestamps,
    correlation IDs, and context metrics for Datadog, ELK, CloudWatch, Cloud Run.
  * PII and Secret Sanitizer: Automatic redactor preventing leak of API keys,
    bearer tokens, Luhn-validated payment card numbers, or passwords into logs.
  * EnterpriseLoggingMiddleware: Records request completion latency, status codes,
    Prometheus metrics, and consistent client IPs with zero secret leaks.
"""

from __future__ import annotations

from contextvars import ContextVar
import json
import logging
import re
import sys
import time
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

logger = logging.getLogger("chatty.logging")

# Correlation ID propagated across the full request lifecycle (including background/service logs)
request_id_var: ContextVar[str] = ContextVar("request_id", default="")

# Compiled redaction patterns for enterprise log security
_SECRET_PATTERNS = [
    # API keys and bearer tokens
    (re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{8,}", re.IGNORECASE), r"\1[REDACTED_BEARER]"),
    (re.compile(r"(chatty_sk_[a-zA-Z0-9_\-]{8,})", re.IGNORECASE), "[REDACTED_CHATTY_KEY]"),
    (re.compile(r"(ck_[a-zA-Z0-9]{20,})", re.IGNORECASE), "[REDACTED_WC_KEY]"),
    (re.compile(r"(cs_[a-zA-Z0-9]{20,})", re.IGNORECASE), "[REDACTED_WC_SECRET]"),
    (re.compile(r"(xoxb-[0-9]{10,}-[0-9]{10,}-[a-zA-Z0-9]{20,})", re.IGNORECASE), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"(sk-(?:live|test|ant|proj)?[A-Za-z0-9_\-]{20,})", re.IGNORECASE), "[REDACTED_AI_KEY]"),
    # Password parameters
    (re.compile(r"(password['\"]?\s*[:=]\s*['\"])[^'\"]+(['\"])", re.IGNORECASE), r"\1[REDACTED_PASSWORD]\2"),
]

# Candidate payment card numbers (13-19 digits, optionally grouped with spaces/dashes)
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _passes_luhn(digits: str) -> bool:
    """Return True if ``digits`` is a Luhn-valid payment card number (13-19 digits)."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # Reject trivial repeating digit runs (e.g. 0000000000000000)
    if len(set(digits)) == 1:
        return False
    # Payment card IINs start with 2, 3, 4, 5, or 6 (prevents Unix ms/us timestamps starting with 1)
    if digits[0] not in "23456":
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _redact_card_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = re.sub(r"[ -]", "", raw)
    if _passes_luhn(digits):
        return "[REDACTED_CARD_NUMBER]"
    return raw


def redact_sensitive_text(text: str) -> str:
    """Mask credentials, tokens, and Luhn-valid payment card numbers in string data."""
    if not text or not isinstance(text, str):
        return text
    clean = text
    for pattern, repl in _SECRET_PATTERNS:
        clean = pattern.sub(repl, clean)
    clean = _CARD_CANDIDATE_RE.sub(_redact_card_match, clean)
    return clean


class _RequestIDFilter(logging.Filter):
    """Ensure every LogRecord carries the active ContextVar request_id if not explicitly set."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            current = request_id_var.get("")
            if current:
                record.request_id = current
        return True


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON with security scrubbing."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj: dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_text(record.getMessage()),
        }

        # Attach request_id from record attribute or active ContextVar
        req_id = getattr(record, "request_id", None) or request_id_var.get("")
        if req_id:
            log_obj["request_id"] = req_id
        if hasattr(record, "duration_ms") and record.duration_ms is not None:
            log_obj["duration_ms"] = record.duration_ms
        if hasattr(record, "client_ip") and record.client_ip:
            log_obj["client_ip"] = record.client_ip
        if hasattr(record, "path") and record.path:
            log_obj["path"] = record.path
        if hasattr(record, "status_code") and record.status_code:
            log_obj["status_code"] = record.status_code

        if record.exc_info:
            log_obj["exception"] = redact_sensitive_text(self.formatException(record.exc_info))

        return json.dumps(log_obj, ensure_ascii=False)


def setup_structured_logging(level: int = logging.INFO, json_format: bool = True) -> None:
    """Configure root logger with structured JSON formatting, request_id context, and scrubbing."""
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_RequestIDFilter())
    if json_format:
        formatter: logging.Formatter = StructuredJsonFormatter()
    else:
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s (req=%(request_id)s): %(message)s",
            defaults={"request_id": "-"},
        )
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Avoid duplicate handlers
    if not any(isinstance(h.formatter, StructuredJsonFormatter) for h in root.handlers):
        root.handlers = [handler]
        root.setLevel(level)


class EnterpriseLoggingMiddleware(BaseHTTPMiddleware):
    """Logs incoming HTTP requests with latency, metrics, and correlation IDs without noise."""

    _SKIP_PATHS = frozenset({
        "/health",
        "/ready",
        "/readyz",
        "/health/live",
        "/health/ready",
        "/metrics",
        "/favicon.ico",
    })

    async def dispatch(self, request: Request, call_next):
        from app.core.metrics import observe_http_request
        from app.core.security import _client_ip

        start_time = time.perf_counter()
        req_id = (
            getattr(request.state, "request_id", "")
            or request_id_var.get("")
            or request.headers.get("x-request-id", "")
        )
        path = request.url.path
        client_ip = _client_ip(request)

        try:
            response = await call_next(request)
            elapsed_sec = time.perf_counter() - start_time
            duration_ms = round(elapsed_sec * 1000, 2)
            observe_http_request(request.method, path, response.status_code, elapsed_sec)

            if path not in self._SKIP_PATHS:
                logger.info(
                    "HTTP %s %s -> %d in %sms",
                    request.method,
                    path,
                    response.status_code,
                    duration_ms,
                    extra={
                        "request_id": req_id,
                        "path": path,
                        "method": request.method,
                        "status_code": response.status_code,
                        "duration_ms": duration_ms,
                        "client_ip": client_ip,
                    },
                )
            return response

        except Exception as exc:
            elapsed_sec = time.perf_counter() - start_time
            duration_ms = round(elapsed_sec * 1000, 2)
            observe_http_request(request.method, path, 500, elapsed_sec)
            logger.error(
                "HTTP %s %s failed in %sms: %s",
                request.method,
                path,
                duration_ms,
                exc,
                extra={
                    "request_id": req_id,
                    "path": path,
                    "method": request.method,
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "client_ip": client_ip,
                },
            )
            raise
