"""Bounded in-process metrics with a strict, PII-safe label contract."""

import math
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class MetricSpec:
    kind: Literal["counter", "gauge", "summary"]
    labels: tuple[str, ...]
    help: str


@dataclass
class SummaryState:
    count: int = 0
    total: float = 0.0
    samples: deque[float] = field(default_factory=lambda: deque(maxlen=2048))


METRIC_SPECS: dict[str, MetricSpec] = {
    "aegis_http_requests_total": MetricSpec(
        "counter", ("method", "route", "status_class"), "HTTP requests by bounded route and status class."
    ),
    "aegis_http_request_duration_ms": MetricSpec(
        "summary", ("method", "route"), "HTTP request duration in milliseconds."
    ),
    "aegis_document_scans_total": MetricSpec(
        "counter", ("scanner_id", "outcome"), "Document scans by scanner and outcome."
    ),
    "aegis_verification_checks_total": MetricSpec(
        "counter", ("check_type", "provider_id", "status"), "Verification checks by domain and result."
    ),
    "aegis_evaluations_total": MetricSpec(
        "counter", ("policy_version", "recommendation"), "Completed case evaluations."
    ),
    "aegis_finalizations_total": MetricSpec(
        "counter", ("disposition",), "Completed case finalizations."
    ),
    "aegis_outbox_events_total": MetricSpec(
        "counter", ("event_type", "status"), "Outbox event delivery state transitions."
    ),
    "aegis_outbox_dead_letter_total": MetricSpec(
        "counter", ("event_type",), "Outbox events moved to dead letter."
    ),
    "aegis_retention_runs_total": MetricSpec(
        "counter", ("outcome",), "Retention and reconciliation runs."
    ),
    "aegis_retention_orphans_deleted_total": MetricSpec(
        "counter", (), "Unreferenced storage objects removed by reconciliation."
    ),
    "aegis_outbox_pending_events": MetricSpec(
        "gauge", (), "Current pending outbox event count."
    ),
    "aegis_outbox_dead_letter_backlog": MetricSpec(
        "gauge", (), "Current dead-letter outbox event count."
    ),
}

_LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9_./{}:-]{1,128}$")
_ROUTE_TEMPLATE_RE = re.compile(
    r"^/(?:(?:[a-z0-9._-]+|\{[a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*)?\})"
    r"(?:/(?:[a-z0-9._-]+|\{[a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*)?\}))*)?$"
)
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)
_AADHAAR_RE = re.compile(r"(?<!\d)(?:\d{4}[- ]?){2}\d{4}(?!\d)")
_EMAIL_RE = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")
_MAX_SERIES_PER_METRIC = 500
_SUMMARY_QUANTILES = (0.5, 0.9, 0.95, 0.99)
_LABEL_VALUES = {
    "method": {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"},
    "status_class": {"1xx", "2xx", "3xx", "4xx", "5xx"},
    "scanner_id": {
        "clamav", "builtin-heuristic", "unconfigured", "scanner-error", "other",
    },
    "outcome": {
        "CLEAN", "INFECTED", "SCAN_ERROR", "UNAVAILABLE", "success", "partial", "failure",
    },
    "check_type": {"kyc", "sanctions_pep", "fraud", "ubo"},
    "provider_id": {
        "local_kyc", "opensanctions", "local_watchlist", "external_fraud",
        "local_fraud", "external_ubo", "local_ubo", "other",
    },
    "status": {
        "NOT_STARTED", "PENDING", "CLEAR", "MATCH", "POTENTIAL_MATCH", "VERIFIED",
        "FAILED", "NEEDS_REVIEW", "UNAVAILABLE", "ERROR", "EXPIRED", "PROCESSING",
        "DELIVERED", "FAILED_RETRYABLE", "DEAD_LETTER",
    },
    "recommendation": {
        "APPROVE", "CONDITIONAL_APPROVAL", "MANUAL_REVIEW", "REJECT_CREDIT", "REJECT_FRAUD",
    },
    "disposition": {"APPROVE", "CONDITIONAL_APPROVAL", "REJECT", "FRAUD_REJECT"},
    "event_type": {
        "CASE_EVALUATED", "CASE_FINALIZED", "FRAUD_LOCK_TRIGGERED",
        "SANCTIONS_LOCK_TRIGGERED", "other",
    },
}


class MetricsRegistry:
    """Thread-safe metric store; labels are bounded to prevent PII and cardinality leaks."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._values: dict[str, dict[tuple[tuple[str, str], ...], float]] = {}
        self._summaries: dict[
            str, dict[tuple[tuple[str, str], ...], SummaryState]
        ] = {}

    @staticmethod
    def _series_key(
        metric: str, labels: dict[str, str] | None
    ) -> tuple[tuple[str, str], ...]:
        spec = METRIC_SPECS.get(metric)
        if spec is None:
            raise ValueError(f"Unregistered metric: {metric}")
        values = labels or {}
        if set(values) != set(spec.labels):
            raise ValueError(f"Metric {metric} requires labels {spec.labels}.")
        for key, value in values.items():
            if not isinstance(value, str) or not _LABEL_VALUE_RE.fullmatch(value):
                raise ValueError(f"Invalid value for metric label {key}.")
            if _PAN_RE.search(value) or _AADHAAR_RE.search(value) or _EMAIL_RE.search(value):
                raise ValueError(f"PII is not permitted in metric label {key}.")
            if key in _LABEL_VALUES and value not in _LABEL_VALUES[key]:
                raise ValueError(f"Unsupported value for metric label {key}.")
            if key == "route" and not _ROUTE_TEMPLATE_RE.fullmatch(value):
                raise ValueError("Route labels must be registered route templates.")
        return tuple(sorted(values.items()))

    def _check_capacity(
        self, metric: str, key: tuple[tuple[str, str], ...], current: dict
    ) -> None:
        if key not in current and len(current) >= _MAX_SERIES_PER_METRIC:
            raise ValueError(f"Metric {metric} reached its bounded series limit.")

    def inc_counter(
        self, metric: str, labels: dict[str, str] | None = None, amount: float = 1
    ) -> None:
        spec = METRIC_SPECS.get(metric)
        if spec is None or spec.kind != "counter":
            raise ValueError(f"{metric} is not a registered counter.")
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("Counter increments must be positive finite values.")
        key = self._series_key(metric, labels)
        with self._lock:
            values = self._values.setdefault(metric, {})
            self._check_capacity(metric, key, values)
            values[key] = values.get(key, 0.0) + amount

    def set_gauge(self, metric: str, value: float, labels: dict[str, str] | None = None) -> None:
        spec = METRIC_SPECS.get(metric)
        if spec is None or spec.kind != "gauge":
            raise ValueError(f"{metric} is not a registered gauge.")
        if not math.isfinite(value):
            raise ValueError("Gauge values must be finite.")
        key = self._series_key(metric, labels)
        with self._lock:
            values = self._values.setdefault(metric, {})
            self._check_capacity(metric, key, values)
            values[key] = value

    def observe(
        self, metric: str, value: float, labels: dict[str, str] | None = None
    ) -> None:
        spec = METRIC_SPECS.get(metric)
        if spec is None or spec.kind != "summary":
            raise ValueError(f"{metric} is not a registered summary.")
        if not math.isfinite(value) or value < 0:
            raise ValueError("Summary observations must be non-negative finite values.")
        key = self._series_key(metric, labels)
        with self._lock:
            summaries = self._summaries.setdefault(metric, {})
            self._check_capacity(metric, key, summaries)
            summary = summaries.setdefault(key, SummaryState())
            summary.count += 1
            summary.total += value
            summary.samples.append(value)

    def snapshot(self) -> dict[str, dict[str, list[dict[str, object]]]]:
        with self._lock:
            result: dict[str, dict[str, list[dict[str, object]]]] = {
                "counters": {},
                "gauges": {},
                "summaries": {},
            }
            for metric, value_series in self._values.items():
                category = {
                    "counter": "counters",
                    "gauge": "gauges",
                }[METRIC_SPECS[metric].kind]
                for key, value in value_series.items():
                    result[category].setdefault(metric, []).append({
                        "labels": dict(key),
                        "value": value,
                    })
            for metric, summary_series in self._summaries.items():
                for key, summary in summary_series.items():
                    result["summaries"].setdefault(metric, []).append({
                        "labels": dict(key),
                        "count": summary.count,
                        "sum": summary.total,
                        "quantiles": self._quantiles(summary.samples),
                    })
            return result

    @staticmethod
    def _quantiles(samples: deque[float]) -> dict[str, float]:
        if not samples:
            return {}
        ordered = sorted(samples)
        return {
            str(quantile): ordered[min(int((len(ordered) - 1) * quantile), len(ordered) - 1)]
            for quantile in _SUMMARY_QUANTILES
        }

    @staticmethod
    def _render_labels(labels: dict[str, str]) -> str:
        if not labels:
            return ""
        rendered = ",".join(
            f'{key}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
            for key, value in sorted(labels.items())
        )
        return "{" + rendered + "}"

    def prometheus_text(self) -> str:
        lines: list[str] = []
        with self._lock:
            for metric in sorted(METRIC_SPECS):
                spec = METRIC_SPECS[metric]
                values = self._values.get(metric, {})
                summaries = self._summaries.get(metric, {})
                if not values and not summaries:
                    continue
                lines.extend((f"# HELP {metric} {spec.help}", f"# TYPE {metric} {spec.kind}"))
                for key, value in sorted(values.items()):
                    lines.append(f"{metric}{self._render_labels(dict(key))} {value:g}")
                for key, summary in sorted(summaries.items()):
                    labels = dict(key)
                    for quantile, result in self._quantiles(summary.samples).items():
                        lines.append(
                            f'{metric}{self._render_labels({**labels, "quantile": quantile})} {result:g}'
                        )
                    lines.append(f"{metric}_sum{self._render_labels(labels)} {summary.total:g}")
                    lines.append(f"{metric}_count{self._render_labels(labels)} {summary.count}")
        return "\n".join(lines) + ("\n" if lines else "")

    def reset(self) -> None:
        with self._lock:
            self._values.clear()
            self._summaries.clear()


metrics_registry = MetricsRegistry()
