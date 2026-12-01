"""Lightweight, dependency-free Prometheus text exposition metrics registry.

Exposes HTTP request counters, latency histograms, process uptime, and circuit
breaker health gauges at ``GET /metrics`` in Prometheus text exposition format
(``text/plain; version=0.0.4; charset=utf-8``).

Dynamic path segments (UUIDs, numeric IDs, long opaque tokens) are normalized
so metric label cardinality remains strictly bounded in production.
"""

from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from typing import Iterable

from app.core.circuit_breaker import CircuitBreakerRegistry, CircuitState

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_START_TIME = time.time()

_LATENCY_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_NUMERIC_RE = re.compile(r"^\d+$")
_PREFIXED_ID_RE = re.compile(r"^(?:ci-|clm_|ord_|evt_|deal_|sess_).+$")

_STATE_TO_NUMERIC = {
    CircuitState.CLOSED.value: 0,
    CircuitState.HALF_OPEN.value: 1,
    CircuitState.OPEN.value: 2,
}


def normalize_metric_path(path: str) -> str:
    """Collapse dynamic path identifiers to keep Prometheus label cardinality bounded."""
    if not path:
        return "/"
    parts = path.split("/")
    normalized: list[str] = []
    for part in parts:
        if not part:
            continue
        if (
            _UUID_RE.fullmatch(part)
            or _NUMERIC_RE.fullmatch(part)
            or _HEX_TOKEN_RE.fullmatch(part)
            or _PREFIXED_ID_RE.fullmatch(part)
            or len(part) > 40
        ):
            normalized.append(":id")
        else:
            normalized.append(part)
    return "/" + "/".join(normalized)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    pairs = [f'{k}="{_escape_label(str(v))}"' for k, v in labels.items()]
    return "{" + ",".join(pairs) + "}"


class MetricsRegistry:
    """Thread-safe in-process Prometheus metrics collector."""

    def __init__(self, buckets: Iterable[float] = _LATENCY_BUCKETS, max_routes: int = 500) -> None:
        self._buckets = tuple(sorted(float(b) for b in buckets))
        self._max_routes = max_routes
        self._lock = threading.Lock()
        self._requests_total: dict[tuple[str, str, str], int] = defaultdict(int)
        self._errors_total: dict[tuple[str, str, str], int] = defaultdict(int)
        self._duration_buckets: dict[tuple[str, str], list[int]] = {}
        self._duration_sum: dict[tuple[str, str], float] = defaultdict(float)
        self._duration_count: dict[tuple[str, str], int] = defaultdict(int)

    def _bound_path(self, method: str, norm_path: str) -> str:
        if (method, norm_path) in self._duration_count:
            return norm_path
        if len(self._duration_count) >= self._max_routes:
            return "/_other"
        return norm_path

    def observe_request(
        self,
        method: str,
        path: str,
        status_code: int,
        duration_seconds: float,
    ) -> None:
        m = (method or "GET").upper()
        norm_path = normalize_metric_path(path)
        status_str = str(int(status_code))
        dur = max(0.0, float(duration_seconds))

        with self._lock:
            norm_path = self._bound_path(m, norm_path)
            self._requests_total[(m, norm_path, status_str)] += 1
            if status_code >= 500:
                self._errors_total[(m, norm_path, status_str)] += 1

            route_key = (m, norm_path)
            bucket_counts = self._duration_buckets.get(route_key)
            if bucket_counts is None:
                bucket_counts = [0] * len(self._buckets)
                self._duration_buckets[route_key] = bucket_counts
            for idx, upper in enumerate(self._buckets):
                if dur <= upper:
                    bucket_counts[idx] += 1
            self._duration_sum[route_key] += dur
            self._duration_count[route_key] += 1

    def render_prometheus(self) -> str:
        """Render all collected metrics in Prometheus text exposition format."""
        lines: list[str] = []

        # Process uptime gauge
        uptime = max(0.0, time.time() - _START_TIME)
        lines.append("# HELP chatty_process_uptime_seconds Process uptime in seconds.")
        lines.append("# TYPE chatty_process_uptime_seconds gauge")
        lines.append(f"chatty_process_uptime_seconds {uptime:.3f}")

        with self._lock:
            requests_snapshot = sorted(self._requests_total.items())
            errors_snapshot = sorted(self._errors_total.items())
            duration_keys = sorted(self._duration_count.keys())
            duration_buckets = {k: list(self._duration_buckets[k]) for k in duration_keys}
            duration_sums = {k: self._duration_sum[k] for k in duration_keys}
            duration_counts = {k: self._duration_count[k] for k in duration_keys}

        lines.append("# HELP chatty_http_requests_total Total HTTP requests processed.")
        lines.append("# TYPE chatty_http_requests_total counter")
        for (method, path, status), count in requests_snapshot:
            lbl = _format_labels({"method": method, "path": path, "status": status})
            lines.append(f"chatty_http_requests_total{lbl} {count}")

        lines.append("# HELP chatty_http_errors_total Total HTTP 5xx responses.")
        lines.append("# TYPE chatty_http_errors_total counter")
        for (method, path, status), count in errors_snapshot:
            lbl = _format_labels({"method": method, "path": path, "status": status})
            lines.append(f"chatty_http_errors_total{lbl} {count}")

        lines.append("# HELP chatty_http_request_duration_seconds HTTP request latency histogram.")
        lines.append("# TYPE chatty_http_request_duration_seconds histogram")
        for route_key in duration_keys:
            method, path = route_key
            counts = duration_buckets[route_key]
            for idx, upper in enumerate(self._buckets):
                lbl = _format_labels({"method": method, "path": path, "le": f"{upper:g}"})
                lines.append(f"chatty_http_request_duration_seconds_bucket{lbl} {counts[idx]}")
            inf_lbl = _format_labels({"method": method, "path": path, "le": "+Inf"})
            lines.append(f"chatty_http_request_duration_seconds_bucket{inf_lbl} {duration_counts[route_key]}")
            base_lbl = _format_labels({"method": method, "path": path})
            lines.append(f"chatty_http_request_duration_seconds_sum{base_lbl} {duration_sums[route_key]:.6f}")
            lines.append(f"chatty_http_request_duration_seconds_count{base_lbl} {duration_counts[route_key]}")

        # Circuit breaker gauges
        breakers = CircuitBreakerRegistry.get_instance().summary()
        lines.append("# HELP chatty_circuit_breaker_state Circuit breaker state (0=closed, 1=half_open, 2=open).")
        lines.append("# TYPE chatty_circuit_breaker_state gauge")
        for name, info in sorted((breakers.get("services") or {}).items()):
            state_num = _STATE_TO_NUMERIC.get(info.get("state", "closed"), 0)
            lbl = _format_labels({"service": name})
            lines.append(f"chatty_circuit_breaker_state{lbl} {state_num}")

        lines.append("# HELP chatty_circuit_breaker_open_total Number of currently open circuit breakers.")
        lines.append("# TYPE chatty_circuit_breaker_open_total gauge")
        lines.append(f"chatty_circuit_breaker_open_total {int(breakers.get('open_circuits', 0))}")

        lines.append("# HELP chatty_circuit_breaker_calls_total Circuit breaker call outcomes by service.")
        lines.append("# TYPE chatty_circuit_breaker_calls_total counter")
        for name, info in sorted((breakers.get("services") or {}).items()):
            for outcome, field in (
                ("success", "successful_calls"),
                ("failure", "failed_calls"),
                ("rejected", "rejected_calls"),
            ):
                lbl = _format_labels({"service": name, "outcome": outcome})
                lines.append(f"chatty_circuit_breaker_calls_total{lbl} {int(info.get(field, 0))}")

        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        """Reset all in-memory counters (primarily for tests)."""
        with self._lock:
            self._requests_total.clear()
            self._errors_total.clear()
            self._duration_buckets.clear()
            self._duration_sum.clear()
            self._duration_count.clear()


_global_metrics = MetricsRegistry()


def get_metrics_registry() -> MetricsRegistry:
    return _global_metrics


def observe_http_request(method: str, path: str, status_code: int, duration_seconds: float) -> None:
    _global_metrics.observe_request(method, path, status_code, duration_seconds)


def render_prometheus_metrics() -> str:
    return _global_metrics.render_prometheus()
