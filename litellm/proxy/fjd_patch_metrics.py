"""Lightweight, low-cardinality Prometheus metrics for FJD enterprise patches.

Registers directly into `prometheus_client`'s default process registry (zero edits
to upstream `litellm/integrations/prometheus.py`), with graceful no-op fallback if
`prometheus_client` is absent or `FJD_PATCH_METRICS_ENABLED=false`.

Strict cardinality contract:
  - Labels are fixed small enums (`patch`, `stage`, `event`) ONLY.
  - NEVER pass user_id, request_id, model_id, or arbitrary strings as label values.
"""

from __future__ import annotations

import os
import threading
from typing import Any

_INIT_LOCK = threading.Lock()
_INITIALIZED = False
_DURATION_HIST: Any = None
_EVENTS_COUNTER: Any = None
_TOK_CACHE_GAUGE: Any = None
_IOLOG_PENDING_GAUGE: Any = None

_LATENCY_BUCKETS = (
    0.0005,
    0.001,
    0.0025,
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


def _metrics_enabled() -> bool:
    return os.getenv("FJD_PATCH_METRICS_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _get_or_create(factory: Any, name: str, doc: str, labelnames: tuple[str, ...], **kwargs: Any) -> Any:
    from prometheus_client import REGISTRY

    try:
        return factory(name, doc, labelnames=labelnames, **kwargs)
    except ValueError:
        # Handle test reloads where collector is already registered in REGISTRY
        existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name)
        if existing is not None:
            return existing
        return getattr(REGISTRY, "_names_to_collectors", {}).get(f"{name}_total")


def _ensure_init() -> None:
    global _INITIALIZED, _DURATION_HIST, _EVENTS_COUNTER, _TOK_CACHE_GAUGE, _IOLOG_PENDING_GAUGE
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        try:
            from prometheus_client import Counter, Gauge, Histogram

            _DURATION_HIST = _get_or_create(
                Histogram,
                "fjd_patch_duration_seconds",
                "Execution latency (seconds) of FJD enterprise patch hot-path stages",
                ("patch", "stage"),
                buckets=_LATENCY_BUCKETS,
            )
            _EVENTS_COUNTER = _get_or_create(
                Counter,
                "fjd_patch_events_total",
                "Event counts for FJD enterprise patches (fast-path hits, cache hits/misses, guards)",
                ("patch", "event"),
            )
            _TOK_CACHE_GAUGE = _get_or_create(
                Gauge,
                "fjd_tokenizer_cache_entries",
                "Current entry count in the bounded per-worker DeepSeek chunk-hash LRU cache",
                (),
                multiprocess_mode="livesum",
            )
            _IOLOG_PENDING_GAUGE = _get_or_create(
                Gauge,
                "fjd_iolog_queue_pending",
                "Number of io_log_callback records queued for the background writer thread",
                (),
                multiprocess_mode="livesum",
            )
        except Exception:
            _DURATION_HIST = None
            _EVENTS_COUNTER = None
            _TOK_CACHE_GAUGE = None
            _IOLOG_PENDING_GAUGE = None
        finally:
            _INITIALIZED = True


def observe_patch_duration(patch: str, stage: str, elapsed_seconds: float) -> None:
    if not _metrics_enabled():
        return
    _ensure_init()
    if _DURATION_HIST is not None and elapsed_seconds >= 0.0:
        try:
            _DURATION_HIST.labels(patch=patch, stage=stage).observe(elapsed_seconds)
        except Exception:
            pass


def inc_patch_event(patch: str, event: str, amount: int = 1) -> None:
    if not _metrics_enabled() or amount <= 0:
        return
    _ensure_init()
    if _EVENTS_COUNTER is not None:
        try:
            _EVENTS_COUNTER.labels(patch=patch, event=event).inc(amount)
        except Exception:
            pass


def set_tokenizer_cache_entries(count: int) -> None:
    if not _metrics_enabled():
        return
    _ensure_init()
    if _TOK_CACHE_GAUGE is not None:
        try:
            _TOK_CACHE_GAUGE.set(count)
        except Exception:
            pass


def set_iolog_queue_pending(count: int) -> None:
    if not _metrics_enabled():
        return
    _ensure_init()
    if _IOLOG_PENDING_GAUGE is not None:
        try:
            _IOLOG_PENDING_GAUGE.set(count)
        except Exception:
            pass


# Eagerly initialize collectors at module import time so the first live user request
# never pays the ~20ms prometheus_client import overhead on the hot path.
if _metrics_enabled():
    _ensure_init()
