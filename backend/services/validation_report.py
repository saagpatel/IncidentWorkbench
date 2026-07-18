"""Incident validation report: timestamp order and percent-range checks.

Federation port from IncidentReview (repository-renaissance
docs/INCIDENT-FEDERATION-DIFF.md, payload item 4). Mirrors
qir_core::validate: for each incident, verify the lifecycle timestamps are
monotonic (occurred <= detected <= it_aware <= acknowledged <= mitigated <=
resolved, when present) and that percent fields are in 0..=100 — surfacing a
typed warning rather than silently correcting.

Deviation from IncidentReview: it also emits VALIDATION_TS_RAW_PRESENT for a
"provided but non-canonical" raw value. IncidentWorkbench stores parsed
datetimes with no raw column, so that warning class cannot occur here.

The IncidentReview -> IncidentWorkbench field mapping (settled by the phase-2
metrics port): start_ts -> occurred_at, first_observed_ts -> detected_at,
it_awareness_ts -> it_aware_at, ack_ts -> acknowledged_at,
mitigate_ts -> mitigated_at, resolve_ts -> resolved_at.
"""

from datetime import datetime
from sqlite3 import Connection

from models.federation import IncidentValidationReportItem, ValidationWarning

# Lifecycle columns in required non-decreasing order.
_ORDERED_TS_COLUMNS = [
    "occurred_at",
    "detected_at",
    "it_aware_at",
    "acknowledged_at",
    "mitigated_at",
    "resolved_at",
]


def _parse_ts(field: str, raw: str | None, warnings: list[ValidationWarning]) -> datetime | None:
    if raw is None or raw == "":
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        warnings.append(
            ValidationWarning.new(
                "VALIDATION_TS_PARSE_FAILED",
                f"Failed to parse {field}",
                f"value={raw}; err={exc}",
            )
        )
        return None


def _order_check(
    a_field: str,
    a: datetime | None,
    b_field: str,
    b: datetime | None,
    warnings: list[ValidationWarning],
) -> None:
    if a is None or b is None:
        return
    if a > b:
        warnings.append(
            ValidationWarning.new(
                "VALIDATION_TS_ORDER_VIOLATION",
                f"Timestamp order violation: {a_field} must be <= {b_field}",
                f"{a_field}={a.isoformat()}; {b_field}={b.isoformat()}",
            )
        )


def validate_incident(row) -> list[ValidationWarning]:
    """Validate one incident row's timestamp order and percent ranges."""
    warnings: list[ValidationWarning] = []

    parsed = [_parse_ts(col, _get(row, col), warnings) for col in _ORDERED_TS_COLUMNS]
    for i in range(len(_ORDERED_TS_COLUMNS) - 1):
        _order_check(
            _ORDERED_TS_COLUMNS[i],
            parsed[i],
            _ORDERED_TS_COLUMNS[i + 1],
            parsed[i + 1],
            warnings,
        )

    for field in ("impact_pct", "service_health_pct"):
        value = _get(row, field)
        if value is None:
            continue
        try:
            numeric = int(value)
        except (ValueError, TypeError):
            warnings.append(
                ValidationWarning.new(
                    "VALIDATION_PCT_PARSE_FAILED", f"Failed to parse {field}", f"value={value}"
                )
            )
            continue
        if not (0 <= numeric <= 100):
            warnings.append(
                ValidationWarning.new(
                    "VALIDATION_PCT_OUT_OF_RANGE", f"{field} out of range", f"value={numeric}"
                )
            )

    return warnings


def validate_all_incidents(conn: Connection) -> list[IncidentValidationReportItem]:
    """Validate every incident, sorted deterministically by (external_id, title, id).

    Mirrors qir_core::validate::validate_all_incidents.
    """
    rows = conn.execute(
        "SELECT id, external_id, title, occurred_at, detected_at, it_aware_at, "
        "acknowledged_at, mitigated_at, resolved_at, impact_pct, service_health_pct "
        "FROM incidents"
    ).fetchall()

    items = [
        IncidentValidationReportItem(
            id=row["id"],
            external_id=row["external_id"],
            title=row["title"],
            warnings=validate_incident(row),
        )
        for row in rows
    ]
    items.sort(key=lambda it: (it.external_id or "", it.title, it.id))
    return items


def _get(row, column: str):
    """Column access tolerant of sqlite3.Row and plain dicts."""
    try:
        return row[column]
    except (IndexError, KeyError):
        return None
