"""Sanitized dataset export and integrity inspection.

Federation port from IncidentReview (repository-renaissance
docs/INCIDENT-FEDERATION-DIFF.md, payload item 4). Produces a PII-stripped,
deterministically pseudonymized, hash-sealed dataset that can be shared for
review without leaking incident titles, vendor names, or free text. Mirrors
qir_core::sanitize (export) and qir_core::sanitize::import (inspect/verify).

Two deviations from IncidentReview, forced by IncidentWorkbench's schema:

1. IncidentReview also exports a `timeline_events.json` (per-incident Slack
   timeline). IncidentWorkbench has no timeline-event store, so the dataset is
   `incidents.json` + `warnings.json` + the manifest. `inspect` requires those
   two files, not three.
2. IncidentReview's `detection_source` is a column; in IncidentWorkbench it is
   carried inside `raw_data` (the Jira CSV import writes it there), so it is
   read from JSON and pseudonymized the same way.

The destructive re-import (loading a sanitized dataset back into a fresh DB)
is intentionally NOT ported: it round-trips through timeline_events/artifacts
tables IncidentWorkbench does not have. `inspect_sanitized_dataset` provides
the safe half — manifest + per-file hash/size verification.
"""

import hashlib
import json
from pathlib import Path
from sqlite3 import Connection

from models.federation import (
    SanitizedExportManifest,
    SanitizedExportResult,
    SanitizedFileInfo,
    SanitizedIncident,
    SanitizedMetrics,
    SanitizedWarning,
)
from services.interval_metrics import compute_incident_intervals
from services.validation_report import validate_all_incidents

_MANIFEST_NAME = "sanitized_manifest.json"
_REQUIRED_FILES = ("incidents.json", "warnings.json")


class SanitizeError(Exception):
    """A sanitized export/inspect failure with a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _filename_safe(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text)


def _alpha_label(idx: int) -> str:
    """Deterministic base-26 label: A..Z, AA, AB, ... (no overflow past Z)."""
    label = ""
    idx += 1
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        label = chr(ord("A") + rem) + label
    return label


def _sha256_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(64 * 1024):
                total += len(chunk)
                hasher.update(chunk)
    except FileNotFoundError as exc:
        # Closes the look-before-you-leap window in inspect_sanitized_dataset:
        # a file removed between the is_file() check and this open surfaces as
        # a typed SanitizeError, not a raw FileNotFoundError -> 500.
        raise SanitizeError(
            "INGEST_SANITIZED_FILE_MISSING", f"File disappeared while hashing: {path.name}"
        ) from exc
    return hasher.hexdigest(), total


def _pseudo_map(prefix: str, values: list[str], numeric: bool) -> dict[str, str]:
    unique = sorted({v for v in values if v and v.strip()})
    if numeric:
        return {v: f"{prefix}_{i + 1:03d}" for i, v in enumerate(unique)}
    return {v: f"{prefix}_{_alpha_label(i)}" for i, v in enumerate(unique)}


def _detection_source(raw_data: str | None) -> str | None:
    if not raw_data:
        return None
    try:
        data = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError):
        return None
    value = data.get("detection_source") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def export_sanitized_dataset(
    conn: Connection, destination_dir: Path, export_time: str, app_version: str
) -> SanitizedExportResult:
    """Write a PII-stripped dataset under destination_dir; return where it landed.

    Mirrors qir_core::sanitize::export_sanitized_dataset: deterministic
    incident keys (INC_001..), pseudonymized vendor/service/detection_source,
    codes-only warnings, per-file sha256 in a versioned manifest.
    """
    if not destination_dir.is_dir():
        raise SanitizeError(
            "EXPORT_SANITIZED_DEST_NOT_DIR",
            f"Destination must be an existing directory: {destination_dir}",
        )

    export_dir = destination_dir / f"IncidentWorkbenchSanitized_{_filename_safe(export_time)}"
    try:
        # exist_ok=False closes the exists()/mkdir race: a concurrent export
        # creating the same folder surfaces as a typed conflict, not a raw
        # FileExistsError -> 500.
        export_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise SanitizeError(
            "EXPORT_SANITIZED_DEST_EXISTS",
            f"Export folder already exists: {export_dir}",
        ) from exc

    rows = conn.execute("SELECT * FROM incidents").fetchall()
    key_by_id = {
        row_id: f"INC_{i + 1:03d}" for i, row_id in enumerate(sorted(r["id"] for r in rows))
    }

    detection_by_id = {r["id"]: _detection_source(r["raw_data"]) for r in rows}
    vendor_map = _pseudo_map("VENDOR", [r["vendor"] for r in rows], numeric=False)
    service_map = _pseudo_map("SERVICE", [r["service"] for r in rows], numeric=True)
    detection_map = _pseudo_map("DETECT", list(detection_by_id.values()), numeric=True)

    report = validate_all_incidents(conn)
    warning_count_by_id = {item.id: len(item.warnings) for item in report}
    warnings_flat = [
        SanitizedWarning(incident_key=key_by_id[item.id], code=warning.code)
        for item in report
        for warning in item.warnings
    ]

    sanitized: list[SanitizedIncident] = []
    for row in rows:
        intervals = compute_incident_intervals(
            occurred_at=row["occurred_at"],
            detected_at=row["detected_at"],
            it_aware_at=row["it_aware_at"],
            acknowledged_at=row["acknowledged_at"],
            mitigated_at=row["mitigated_at"],
            resolved_at=row["resolved_at"],
        )
        sanitized.append(
            SanitizedIncident(
                incident_key=key_by_id[row["id"]],
                severity=row["severity"],
                detection_source=detection_map.get(detection_by_id[row["id"]]),
                vendor=vendor_map.get(row["vendor"]),
                service=service_map.get(row["service"]),
                impact_pct=row["impact_pct"],
                service_health_pct=row["service_health_pct"],
                occurred_at=row["occurred_at"],
                detected_at=row["detected_at"],
                it_aware_at=row["it_aware_at"],
                acknowledged_at=row["acknowledged_at"],
                mitigated_at=row["mitigated_at"],
                resolved_at=row["resolved_at"],
                metrics=SanitizedMetrics(
                    mttd_seconds=intervals.mttd_seconds,
                    it_awareness_lag_seconds=intervals.it_awareness_lag_seconds,
                    mtta_seconds=intervals.mtta_seconds,
                    time_to_mitigation_seconds=intervals.time_to_mitigation_seconds,
                    mttr_seconds=intervals.mttr_seconds,
                ),
                warning_count=warning_count_by_id.get(row["id"], 0),
            )
        )
    sanitized.sort(key=lambda inc: inc.incident_key)

    _write_json(export_dir / "incidents.json", [inc.model_dump() for inc in sanitized])
    _write_json(export_dir / "warnings.json", [w.model_dump() for w in warnings_flat])

    files = []
    for name in sorted(_REQUIRED_FILES):
        sha, size = _sha256_file(export_dir / name)
        files.append(SanitizedFileInfo(filename=name, bytes=size, sha256=sha))

    manifest = SanitizedExportManifest(
        manifest_version=1,
        app_version=app_version,
        export_time=export_time,
        incident_count=len(sanitized),
        files=files,
    )
    _write_json(export_dir / _MANIFEST_NAME, manifest.model_dump())

    return SanitizedExportResult(export_dir=str(export_dir), incident_count=len(sanitized))


def read_sanitized_manifest(dataset_dir: Path) -> SanitizedExportManifest:
    if not dataset_dir.is_dir():
        raise SanitizeError(
            "INGEST_SANITIZED_NOT_DIR", f"Dataset path must be a directory: {dataset_dir}"
        )
    manifest_path = dataset_dir / _MANIFEST_NAME
    try:
        return SanitizedExportManifest.model_validate_json(
            manifest_path.read_text(encoding="utf-8")
        )
    except FileNotFoundError as exc:
        raise SanitizeError(
            "INGEST_SANITIZED_READ_FAILED", f"Manifest not found: {manifest_path}"
        ) from exc
    except ValueError as exc:
        raise SanitizeError(
            "INGEST_SANITIZED_DECODE_FAILED", f"Invalid manifest JSON: {exc}"
        ) from exc


def inspect_sanitized_dataset(dataset_dir: Path) -> SanitizedExportManifest:
    """Verify a sanitized dataset: manifest version, required files, hashes, sizes.

    Mirrors qir_core::sanitize::import::inspect_sanitized_dataset. Read-only;
    raises SanitizeError on any integrity failure.
    """
    manifest = read_sanitized_manifest(dataset_dir)

    if manifest.manifest_version != 1:
        raise SanitizeError(
            "INGEST_SANITIZED_MANIFEST_VERSION_MISMATCH",
            f"Expected manifest version 1, got {manifest.manifest_version}",
        )

    listed = {f.filename for f in manifest.files}
    for required in _REQUIRED_FILES:
        if required not in listed:
            raise SanitizeError(
                "INGEST_SANITIZED_MANIFEST_MISSING_FILE",
                f"Manifest missing required file entry: {required}",
            )
        if not (dataset_dir / required).is_file():
            raise SanitizeError(
                "INGEST_SANITIZED_FILE_MISSING", f"Required file missing: {required}"
            )

    for info in manifest.files:
        path = dataset_dir / info.filename
        if not path.is_file():
            raise SanitizeError(
                "INGEST_SANITIZED_FILE_MISSING",
                f"File listed in manifest is missing: {info.filename}",
            )
        sha, size = _sha256_file(path)
        if sha != info.sha256:
            raise SanitizeError(
                "INGEST_SANITIZED_MANIFEST_HASH_MISMATCH",
                f"Hash mismatch for {info.filename}",
            )
        if size != info.bytes:
            raise SanitizeError(
                "INGEST_SANITIZED_MANIFEST_BYTES_MISMATCH",
                f"Size mismatch for {info.filename}",
            )

    return manifest
