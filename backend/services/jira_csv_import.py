"""Offline Jira CSV ingestion with a user-supplied column mapping.

Federation port from IncidentReview (repository-renaissance
docs/INCIDENT-FEDERATION-DIFF.md, payload item 3). IncidentWorkbench is
connector-only; this adds the offline-export path a team without live Jira API
credentials needs, and it is the first ingest path that populates the
five-interval lifecycle timestamps and pain-scoring attribution columns.

Ported faithfully from qir_core::ingest::jira_csv, with three deviations forced
by IncidentWorkbench's narrower schema (documented, not silent):

1. IncidentReview stores per-timestamp `*_raw` columns to preserve a
   non-canonical value alongside the parsed one. IncidentWorkbench has no raw
   columns, so an unparseable timestamp is warned and dropped (canonical only).
2. IncidentReview keys incidents on a `fingerprint` column with an optional
   `external_id`. IncidentWorkbench requires `external_id` (part of its
   UNIQUE(external_id, source) key), so a row without a mapped external id gets
   a deterministic synthetic id `csv:<fingerprint[:16]>` — stable across
   re-imports, so the same row updates rather than duplicates.
3. `occurred_at` is NOT NULL in IncidentWorkbench, so a row whose mapped
   start timestamp is absent or unparseable is skipped with a warning rather
   than stored with a null start (IncidentReview allows a null start_ts).

Timestamp normalization follows qir_core::normalize::timestamps' deterministic
allowlist (RFC3339 -> canonical UTC silently; four timezone-less ISO forms ->
assume UTC; anything else -> INGEST_TS_UNPARSEABLE). No fuzzy parsing. The one
difference: qir_core emits two codes for the timezone-less case
(INGEST_TS_TZ_ASSUMED_UTC then INGEST_TS_NORMALIZED); this consolidates them
into a single INGEST_TS_NORMALIZED warning carrying the same information.
"""

import csv
import hashlib
import io
import json
from datetime import datetime, timezone
from sqlite3 import Connection, IntegrityError

from models.federation import (
    JiraCsvMapping,
    JiraCsvPreview,
    JiraImportConflict,
    JiraImportSummary,
    ValidationWarning,
)

# The five lifecycle timestamps plus resolve, in IncidentReview field order,
# each paired with the IncidentWorkbench column it lands in.
_TS_FIELDS: list[tuple[str, str]] = [
    ("start_ts", "occurred_at"),
    ("first_observed_ts", "detected_at"),
    ("it_awareness_ts", "it_aware_at"),
    ("ack_ts", "acknowledged_at"),
    ("mitigate_ts", "mitigated_at"),
    ("resolve_ts", "resolved_at"),
]

_SEVERITY_ALIASES = {
    "SEV1": "SEV1",
    "SEV2": "SEV2",
    "SEV3": "SEV3",
    "SEV4": "SEV4",
    "UNKNOWN": "UNKNOWN",
    "1": "SEV1",
    "2": "SEV2",
    "3": "SEV3",
    "4": "SEV4",
    "P1": "SEV1",
    "P2": "SEV2",
    "P3": "SEV3",
    "P4": "SEV4",
    "CRITICAL": "SEV1",
    "HIGH": "SEV2",
    "MEDIUM": "SEV3",
    "LOW": "SEV4",
}

_NO_TZ_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
)


def _read_rows(csv_text: str) -> tuple[list[str], list[list[str]]]:
    """Return (headers, data_rows). Empty text yields empty headers/rows."""
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _cell(headers: list[str], row: list[str], header_name: str | None) -> str | None:
    """Resolve a column value by header name; trim, empty -> None.

    Mirrors qir_core's `get`: first matching header wins, whitespace-only is
    treated as absent.
    """
    if not header_name:
        return None
    try:
        idx = headers.index(header_name)
    except ValueError:
        return None
    if idx >= len(row):
        return None
    value = row[idx].strip()
    return value or None


def _map_severity(raw: str | None) -> str | None:
    """Map a severity cell to a Severity enum value.

    Returns None when the cell is absent (so preserve-on-empty can keep a
    stored severity on update, mirroring qir_core's
    `incoming.severity.or_else(existing)`); a present-but-unrecognized value
    maps to UNKNOWN. INSERT coalesces None -> UNKNOWN to satisfy NOT NULL.
    """
    if raw is None:
        return None
    return _SEVERITY_ALIASES.get(raw.strip().upper(), "UNKNOWN")


def _parse_pct(raw: str | None, field: str, warnings: list[ValidationWarning]) -> int | None:
    """Parse an integer percent in 0..=100; warn (typed) otherwise."""
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        warnings.append(
            ValidationWarning.new(
                "VALIDATION_PCT_PARSE_FAILED", f"Failed to parse {field}", f"value={raw}"
            )
        )
        return None
    if not (0 <= value <= 100):
        warnings.append(
            ValidationWarning.new(
                "VALIDATION_PCT_OUT_OF_RANGE", f"{field} out of range", f"value={value}"
            )
        )
        return None
    return value


def _canonicalize_ts(field: str, raw: str | None, warnings: list[ValidationWarning]) -> str | None:
    """Deterministic-allowlist timestamp normalization to canonical UTC ISO.

    Mirrors qir_core::normalize::normalize_timestamp. Returns the canonical
    UTC ISO string, or None (with a warning) when the value is present but not
    on the allowlist.
    """
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None

    # RFC3339 / ISO with an explicit timezone -> canonical UTC, no warning.
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        dt = None

    # Timezone-less ISO forms -> assume UTC, warn explicitly.
    for fmt in _NO_TZ_FORMATS:
        try:
            parsed = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        canonical = parsed.isoformat()
        warnings.append(
            ValidationWarning.new(
                "INGEST_TS_NORMALIZED",
                f"Normalized non-RFC3339 timestamp for {field}",
                f"raw={s}; canonical={canonical}",
            )
        )
        return canonical

    warnings.append(
        ValidationWarning.new(
            "INGEST_TS_UNPARSEABLE",
            f"Unparseable timestamp for {field}; not stored",
            f"raw={s}",
        )
    )
    return None


def _normalize_title(title: str) -> str:
    return " ".join(title.split()).strip().lower()


def _fingerprint(title: str, occurred_at: str) -> str:
    """Stable fingerprint from normalized title + the incident start time.

    Deviates deliberately from qir_core::ingest::jira_csv::fingerprint, which
    also folds in the downstream timestamps (first_observed/ack/mitigate/
    resolve). Those change between quarterly exports as an incident progresses,
    so using them here would break the synthetic-external_id stability this
    fingerprint underpins: a now-resolved incident would hash differently on
    re-import and silently duplicate. title + occurred_at are both fixed for a
    given incident, so the synthetic id stays stable across re-imports and the
    row updates in place.
    """
    payload = f"title={_normalize_title(title)}|start={occurred_at}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def preview_jira_csv(csv_text: str, max_rows: int = 20) -> JiraCsvPreview:
    """Return headers and a bounded row sample for the mapping UI.

    Mirrors qir_core::ingest::jira_csv::preview_jira_csv.
    """
    headers, rows = _read_rows(csv_text)
    return JiraCsvPreview(headers=headers, rows=rows[:max_rows])


def import_jira_csv(conn: Connection, csv_text: str, mapping: JiraCsvMapping) -> JiraImportSummary:
    """Import incidents from a Jira CSV export under a column mapping.

    Deterministic: rows are processed in file order; a duplicate external id
    within one import is surfaced as a conflict, never merged blindly. Updates
    preserve existing values for columns whose CSV cell is empty
    (preserve-on-empty), mirroring qir_core's merge semantics.
    """
    warnings: list[ValidationWarning] = []
    conflicts: list[JiraImportConflict] = []
    inserted = updated = skipped = 0
    seen_external_ids: set[str] = set()

    headers, rows = _read_rows(csv_text)

    for row_idx, row in enumerate(rows):
        title = _cell(headers, row, mapping.title)
        if title is None:
            warnings.append(
                ValidationWarning.new(
                    "INGEST_JIRA_CSV_MISSING_TITLE",
                    "Row skipped: mapped title column is empty",
                    f"row={row_idx}",
                )
            )
            skipped += 1
            continue

        timestamps = {
            ir_field: _canonicalize_ts(
                ir_field, _cell(headers, row, getattr(mapping, ir_field)), warnings
            )
            for ir_field, _ in _TS_FIELDS
        }

        occurred_at = timestamps["start_ts"]
        if occurred_at is None:
            warnings.append(
                ValidationWarning.new(
                    "INGEST_JIRA_CSV_MISSING_OCCURRED_AT",
                    "Row skipped: no parseable start timestamp (occurred_at is required)",
                    f"row={row_idx}",
                )
            )
            skipped += 1
            continue

        fingerprint = _fingerprint(title, occurred_at)
        mapped_external_id = _cell(headers, row, mapping.external_id)
        external_id = mapped_external_id or f"csv:{fingerprint[:16]}"

        if external_id in seen_external_ids:
            conflicts.append(
                JiraImportConflict(
                    row=row_idx,
                    reason="duplicate external_id within import",
                    external_id=external_id,
                    fingerprint=fingerprint,
                )
            )
            skipped += 1
            continue
        seen_external_ids.add(external_id)

        record = {
            "external_id": external_id,
            "severity": _map_severity(_cell(headers, row, mapping.severity)),
            "title": title,
            "description": _cell(headers, row, mapping.description) or "",
            "occurred_at": occurred_at,
            "resolved_at": timestamps["resolve_ts"],
            "detected_at": timestamps["first_observed_ts"],
            "it_aware_at": timestamps["it_awareness_ts"],
            "acknowledged_at": timestamps["ack_ts"],
            "mitigated_at": timestamps["mitigate_ts"],
            "vendor": _cell(headers, row, mapping.vendor),
            "service": _cell(headers, row, mapping.service),
            "impact_pct": _parse_pct(
                _cell(headers, row, mapping.impact_pct), "impact_pct", warnings
            ),
            "service_health_pct": _parse_pct(
                _cell(headers, row, mapping.service_health_pct), "service_health_pct", warnings
            ),
        }
        detection_source = _cell(headers, row, mapping.detection_source)

        existing = conn.execute(
            "SELECT * FROM incidents WHERE external_id = ? AND source = 'jira'",
            (external_id,),
        ).fetchone()

        if existing is None:
            raw_data = json.dumps({"import": "jira_csv", "detection_source": detection_source})
            try:
                conn.execute(
                    """
                    INSERT INTO incidents (
                        external_id, source, severity, title, description,
                        occurred_at, resolved_at, raw_data,
                        detected_at, it_aware_at, acknowledged_at, mitigated_at,
                        vendor, service, impact_pct, service_health_pct
                    ) VALUES (?, 'jira', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["external_id"],
                        record["severity"] or "UNKNOWN",
                        record["title"],
                        record["description"],
                        record["occurred_at"],
                        record["resolved_at"],
                        raw_data,
                        record["detected_at"],
                        record["it_aware_at"],
                        record["acknowledged_at"],
                        record["mitigated_at"],
                        record["vendor"],
                        record["service"],
                        record["impact_pct"],
                        record["service_health_pct"],
                    ),
                )
            except IntegrityError:
                # Another writer inserted this (external_id, 'jira') between the
                # SELECT above and here. Surface it as a conflict instead of
                # crashing the batch, mirroring qir_core's unique-violation
                # handling (jira_csv.rs is_unique_constraint_error).
                conflicts.append(
                    JiraImportConflict(
                        row=row_idx,
                        reason="unique constraint violation on insert (concurrent write)",
                        external_id=external_id,
                        fingerprint=fingerprint,
                    )
                )
                skipped += 1
                continue
            inserted += 1
        else:
            merged = _merge_preserve_on_empty(existing, record)
            raw_data = _merge_raw_data(existing["raw_data"], detection_source)
            conn.execute(
                """
                UPDATE incidents SET
                    severity = ?, title = ?, description = ?,
                    occurred_at = ?, resolved_at = ?, raw_data = ?,
                    detected_at = ?, it_aware_at = ?, acknowledged_at = ?,
                    mitigated_at = ?, vendor = ?, service = ?,
                    impact_pct = ?, service_health_pct = ?
                WHERE external_id = ? AND source = 'jira'
                """,
                (
                    merged["severity"],
                    merged["title"],
                    merged["description"],
                    merged["occurred_at"],
                    merged["resolved_at"],
                    raw_data,
                    merged["detected_at"],
                    merged["it_aware_at"],
                    merged["acknowledged_at"],
                    merged["mitigated_at"],
                    merged["vendor"],
                    merged["service"],
                    merged["impact_pct"],
                    merged["service_health_pct"],
                    external_id,
                ),
            )
            updated += 1

    conn.commit()
    return JiraImportSummary(
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        conflicts=conflicts,
        warnings=warnings,
    )


def _merge_preserve_on_empty(existing, incoming: dict) -> dict:
    """Keep the existing value wherever the incoming (CSV) value is empty.

    Mirrors qir_core::ingest::jira_csv::merge_preserve_on_empty: a missing CSV
    cell must never overwrite a stored value with null. `title` and
    `occurred_at` are always present by construction. `severity` is preserved
    on empty too (it is None when the cell is absent), matching qir_core's
    `incoming.severity.or_else(existing)` — a blank severity column must not
    downgrade a stored SEV1 to UNKNOWN.
    """
    merged = dict(incoming)
    for key in (
        "severity",
        "description",
        "resolved_at",
        "detected_at",
        "it_aware_at",
        "acknowledged_at",
        "mitigated_at",
        "vendor",
        "service",
        "impact_pct",
        "service_health_pct",
    ):
        if incoming[key] in (None, ""):
            merged[key] = existing[key]
    return merged


def _merge_raw_data(existing_raw: str | None, detection_source: str | None) -> str:
    try:
        data = json.loads(existing_raw) if existing_raw else {}
    except (json.JSONDecodeError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["import"] = "jira_csv"
    if detection_source is not None:
        data["detection_source"] = detection_source
    return json.dumps(data)
