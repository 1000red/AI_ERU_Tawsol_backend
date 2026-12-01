"""Lightweight thread-safe in-memory API latency and error-rate telemetry collector."""

from collections import deque
from threading import Lock
from typing import Any, Dict, List


_MAX_SAMPLES = 500
_lock = Lock()
_samples: deque = deque(maxlen=_MAX_SAMPLES)
_total_requests = 0
_error_4xx = 0
_error_5xx = 0
_csat_ratings: deque = deque(maxlen=500)


def record_csat(stars: int, source: str = "checkin") -> Dict[str, Any]:
    """Record a student CSAT rating (1-5 stars) for closed-loop UX monitoring."""
    clamped = max(1, min(5, int(stars)))
    with _lock:
        _csat_ratings.append((clamped, source))
        count = len(_csat_ratings)
        avg = round(sum(r[0] for r in _csat_ratings) / count, 2) if count else 0.0
    return {"stars": clamped, "total_ratings": count, "avg_stars": avg}


def record_request(method: str, path: str, status_code: int, duration_ms: float) -> None:
    """Record a single HTTP request's latency and status code."""
    global _total_requests, _error_4xx, _error_5xx
    clean_ms = max(0.0, round(float(duration_ms), 2))
    with _lock:
        _total_requests += 1
        if 400 <= status_code < 500:
            _error_4xx += 1
        elif status_code >= 500:
            _error_5xx += 1
        _samples.append((method.upper(), path, int(status_code), clean_ms))


def get_telemetry_summary() -> Dict[str, Any]:
    """Return rolling P50/P95 latency, error rate, and slowest recent endpoints."""
    with _lock:
        durations = sorted(item[3] for item in _samples)
        total = _total_requests
        err_4xx = _error_4xx
        err_5xx = _error_5xx
        recent = list(_samples)
        csat_list = [r[0] for r in _csat_ratings]

    count = len(durations)
    if count == 0:
        p50 = p95 = avg = 0.0
    else:
        p50 = durations[int(0.50 * (count - 1))]
        p95 = durations[int(0.95 * (count - 1))]
        avg = round(sum(durations) / count, 2)

    err_total = err_4xx + err_5xx
    error_rate_pct = round((err_total / total) * 100, 2) if total > 0 else 0.0

    csat_count = len(csat_list)
    csat_avg = round(sum(csat_list) / csat_count, 2) if csat_count else None

    sla_alerts: List[str] = []
    if p95 > 400.0:
        sla_alerts.append(f"HIGH_P95_LATENCY:{p95}ms")
    if error_rate_pct > 1.0 and total >= 10:
        sla_alerts.append(f"HIGH_ERROR_RATE:{error_rate_pct}%")
    if csat_avg is not None and csat_avg < 4.5:
        sla_alerts.append(f"LOW_CSAT:{csat_avg}/5")

    # Aggregate slowest endpoints by max observed duration in window
    slow_map: Dict[str, float] = {}
    for method, path, _status, dur in recent:
        key = f"{method} {path}"
        if dur > slow_map.get(key, -1.0):
            slow_map[key] = dur
    slow_endpoints: List[Dict[str, Any]] = [
        {"endpoint": k, "max_ms": v}
        for k, v in sorted(slow_map.items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]

    return {
        "total_requests": total,
        "window_samples": count,
        "error_4xx": err_4xx,
        "error_5xx": err_5xx,
        "error_rate_pct": error_rate_pct,
        "p50_ms": p50,
        "p95_ms": p95,
        "avg_ms": avg,
        "csat": {"total_ratings": csat_count, "avg_stars": csat_avg},
        "sla_alerts": sla_alerts,
        "slow_endpoints": slow_endpoints,
    }
