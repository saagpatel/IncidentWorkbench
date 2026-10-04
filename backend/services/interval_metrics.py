"""Per-incident interval metrics and pain scoring.

Ported from IncidentReview's audited deterministic logic
(qir_core::metrics + qir_core::analytics) as federation phase 2.
Semantics preserved exactly:

- Each interval is computed only when both endpoints are present and
  parseable; an ordering violation yields None plus a warning — never a
  silent correction.
- Pain units = impact_pct * (100 - service_health_pct) * duration_seconds,
  all-or-None, range-validated, non-positive products clamp to 0.
- Top-N rollups use stable deterministic ordering: by (-pain_sum, -count,
  key) for pain, by (-count, key) for counts.

Timestamp mapping from IncidentReview's schema onto Workbench's:
occurred_at = start_ts, detected_at = first_observed_ts,
it_aware_at = it_awareness_ts, acknowledged_at = ack_ts,
mitigated_at = mitigate_ts, resolved_at = resolve_ts.
"""

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class IncidentIntervals:
    """Five-interval metric result for one incident (seconds)."""

    mttd_seconds: int | None = None
    it_awareness_lag_seconds: int | None = None
    mtta_seconds: int | None = None
    time_to_mitigation_seconds: int | None = None
    mttr_seconds: int | None = None
    warnings: list[str] = field(default_factory=list)


def _parse_ts(field_name: str, raw: str | None, warnings: list[str]) -> datetime | None:
    if raw is None or raw == "":
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError) as e:
        warnings.append(
            f"METRICS_TS_PARSE_FAILED: failed to parse {field_name} (value={raw!r}; err={e})"
        )
        return None


def _compute_pair(
    a_field: str,
    a: datetime | None,
    b_field: str,
    b: datetime | None,
    warnings: list[str],
) -> int | None:
    if a is None or b is None:
        return None
    secs = int((b - a).total_seconds())
    if secs < 0:
        warnings.append(
            f"METRICS_TS_ORDER_VIOLATION: cannot compute metric: {a_field} must be <= {b_field} "
            f"({a_field}={a.isoformat()}; {b_field}={b.isoformat()})"
        )
        return None
    return secs


def compute_incident_intervals(
    occurred_at: str | None,
    detected_at: str | None,
    it_aware_at: str | None,
    acknowledged_at: str | None,
    mitigated_at: str | None,
    resolved_at: str | None,
) -> IncidentIntervals:
    """Compute the five deterministic per-incident interval metrics.

    Metrics are computed only when the relevant timestamps are present and
    parseable. Ordering violations produce warnings and yield None (no
    silent correction). MTTR is occurred_at -> resolved_at, falling back to
    detected_at -> resolved_at when occurred_at is absent.
    """
    warnings: list[str] = []

    start = _parse_ts("occurred_at", occurred_at, warnings)
    observed = _parse_ts("detected_at", detected_at, warnings)
    aware = _parse_ts("it_aware_at", it_aware_at, warnings)
    ack = _parse_ts("acknowledged_at", acknowledged_at, warnings)
    mitigate = _parse_ts("mitigated_at", mitigated_at, warnings)
    resolve = _parse_ts("resolved_at", resolved_at, warnings)

    mttd = _compute_pair("occurred_at", start, "detected_at", observed, warnings)
    awareness_lag = _compute_pair("detected_at", observed, "it_aware_at", aware, warnings)
    mtta = _compute_pair("it_aware_at", aware, "acknowledged_at", ack, warnings)
    ttm = _compute_pair("acknowledged_at", ack, "mitigated_at", mitigate, warnings)

    if start is not None and resolve is not None:
        mttr = _compute_pair("occurred_at", start, "resolved_at", resolve, warnings)
    elif start is None and observed is not None and resolve is not None:
        mttr = _compute_pair("detected_at", observed, "resolved_at", resolve, warnings)
    else:
        mttr = None

    return IncidentIntervals(
        mttd_seconds=mttd,
        it_awareness_lag_seconds=awareness_lag,
        mtta_seconds=mtta,
        time_to_mitigation_seconds=ttm,
        mttr_seconds=mttr,
        warnings=warnings,
    )


def compute_pain_units(
    impact_pct: int | None,
    service_health_pct: int | None,
    duration_seconds: int | None,
) -> int | None:
    """Pain units = impact * degradation * duration; all-or-None.

    impact_pct and service_health_pct must be in 0..=100 and duration
    non-negative, else None. degradation = 100 - service_health_pct.
    Non-positive products clamp to 0.
    """
    if impact_pct is None or service_health_pct is None or duration_seconds is None:
        return None
    if not (0 <= impact_pct <= 100) or not (0 <= service_health_pct <= 100) or duration_seconds < 0:
        return None
    degradation = 100 - service_health_pct
    p = impact_pct * degradation * duration_seconds
    return max(p, 0)


def top_n_by_count(counts: dict[str, int], n: int) -> dict[str, int]:
    """Deterministic top-N: descending count, then ascending key."""
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return dict(items[:n])


def top_n_by_pain(buckets: dict[str, tuple[int, int]], n: int) -> dict[str, int]:
    """Deterministic top-N over {key: (pain_sum, count)}.

    Ordered by descending pain_sum, then descending count, then ascending
    key; returns {key: pain_sum} preserving that order.
    """
    items = sorted(buckets.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
    return {k: v[0] for k, v in items[:n]}
