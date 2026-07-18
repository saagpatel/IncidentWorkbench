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

The destructive re-import IS ported (`import_sanitized_dataset`), with a third
schema-forced deviation. IncidentReview round-trips timeline_events/artifacts
tables IncidentWorkbench does not have; because deviation 1 already removes
timeline events from the *export*, the import needs no such round-trip and the
symmetry holds. Two consequences:

3. Emptiness is defined over the incident-derived stores IncidentWorkbench
   actually has (`incidents`, `embeddings`, `cluster_runs`) rather than
   IncidentReview's (`incidents`, `timeline_events`, `artifacts`). The intent
   is identical: refuse to import when existing rows would be silently
   orphaned or left referencing incidents that no longer exist.
4. IncidentWorkbench's `incidents.source` is NOT NULL and has no
   IncidentReview counterpart, so imported rows carry the literal
   `sanitized`. That records provenance and keeps the
   `UNIQUE(external_id, source)` constraint meaningful — a sanitized INC_001
   cannot collide with a Jira-imported incident of the same key.
"""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from sqlite3 import Connection

from pydantic import BaseModel, ValidationError

from models.federation import (
    SanitizedExportManifest,
    SanitizedExportResult,
    SanitizedFileInfo,
    SanitizedImportSummary,
    SanitizedIncident,
    SanitizedMetrics,
    SanitizedWarning,
    ValidationWarning,
)
from services.interval_metrics import compute_incident_intervals
from services.validation_report import validate_all_incidents

_MANIFEST_NAME = "sanitized_manifest.json"
_REQUIRED_FILES = ("incidents.json", "warnings.json")

# Provenance marker for imported rows (deviation 4).
_SANITIZED_SOURCE = "sanitized"

# Incident-derived stores that must be empty before a destructive import
# (deviation 3). Module-level constant, never caller-supplied — these names are
# interpolated into COUNT queries, which SQLite cannot parameterize.
#
# clusters/cluster_members/reports cascade-delete from incidents/cluster_runs,
# so under app-only usage they cannot outlive their parents. They are checked
# anyway rather than assumed: an out-of-band write (sqlite3 CLI defaults
# foreign_keys OFF, restored backups, maintenance scripts) can strand rows whose
# foreign keys would then collide with the fresh AUTOINCREMENT ids this import
# assigns, silently binding imported incidents to unrelated prior analysis.
_EMPTINESS_TABLES = (
    "incidents",
    "embeddings",
    "cluster_runs",
    "clusters",
    "cluster_members",
    "reports",
)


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
    """Map raw category values to stable pseudonyms, preserving existing ones.

    Values already carrying this prefix's pseudonym shape map to themselves.
    That idempotence is what makes export -> import -> export stable: without
    it, a second pass re-sorts the prior labels lexicographically
    ("VENDOR_AA" sorts before "VENDOR_B") and silently renames 26 of 27
    vendors once the set exceeds a single letter.
    """
    unique = sorted({v for v in values if v and v.strip()})
    already = re.compile(rf"^{re.escape(prefix)}_(?:\d+|[A-Z]+)$")
    mapping = {v: v for v in unique if already.match(v)}
    taken = set(mapping.values())

    idx = 0
    for value in unique:
        if value in mapping:
            continue
        while True:
            label = f"{prefix}_{idx + 1:03d}" if numeric else f"{prefix}_{_alpha_label(idx)}"
            idx += 1
            if label not in taken:
                break
        mapping[value] = label
        taken.add(label)
    return mapping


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


def _db_is_empty(conn: Connection) -> tuple[bool, str]:
    counts = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in _EMPTINESS_TABLES
    }
    detail = "; ".join(f"{table}={count}" for table, count in counts.items())
    return all(count == 0 for count in counts.values()), detail


def _verified_payload(dataset_dir: Path, manifest: SanitizedExportManifest, filename: str) -> bytes:
    """Read a dataset file and re-verify those exact bytes against the manifest.

    `inspect_sanitized_dataset` hashes each file and closes it; re-opening the
    path to parse would leave a window in which the bytes parsed are not the
    bytes verified. Since this dataset format exists to be handed between
    systems, a concurrent write or an in-progress file sync into the export root
    can land in that window. Hashing precisely the buffer we go on to parse
    closes it.
    """
    path = dataset_dir / filename
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise SanitizeError(
            "INGEST_SANITIZED_FILE_MISSING", f"Required file missing: {filename}"
        ) from exc

    expected = next((f for f in manifest.files if f.filename == filename), None)
    if expected is None:
        raise SanitizeError(
            "INGEST_SANITIZED_MANIFEST_MISSING_FILE",
            f"Manifest missing required file entry: {filename}",
        )
    if len(raw) != expected.bytes:
        raise SanitizeError(
            "INGEST_SANITIZED_MANIFEST_BYTES_MISMATCH",
            f"Size mismatch for {filename} (changed after verification)",
        )
    if hashlib.sha256(raw).hexdigest() != expected.sha256:
        raise SanitizeError(
            "INGEST_SANITIZED_MANIFEST_HASH_MISMATCH",
            f"Hash mismatch for {filename} (changed after verification)",
        )
    return raw


def _read_json_list[T: BaseModel](raw: bytes, filename: str, model: type[T]) -> list[T]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SanitizeError(
            "INGEST_SANITIZED_DECODE_FAILED", f"Invalid JSON in {filename}: {exc}"
        ) from exc
    if not isinstance(payload, list):
        raise SanitizeError(
            "INGEST_SANITIZED_DECODE_FAILED", f"Expected a JSON array in {filename}"
        )
    try:
        return [model.model_validate(item) for item in payload]
    except ValidationError as exc:
        raise SanitizeError(
            "INGEST_SANITIZED_DECODE_FAILED", f"Malformed record in {filename}: {exc}"
        ) from exc


def _recomputed_metrics(inc: SanitizedIncident) -> SanitizedMetrics:
    intervals = compute_incident_intervals(
        occurred_at=inc.occurred_at,
        detected_at=inc.detected_at,
        it_aware_at=inc.it_aware_at,
        acknowledged_at=inc.acknowledged_at,
        mitigated_at=inc.mitigated_at,
        resolved_at=inc.resolved_at,
    )
    return SanitizedMetrics(
        mttd_seconds=intervals.mttd_seconds,
        it_awareness_lag_seconds=intervals.it_awareness_lag_seconds,
        mtta_seconds=intervals.mtta_seconds,
        time_to_mitigation_seconds=intervals.time_to_mitigation_seconds,
        mttr_seconds=intervals.mttr_seconds,
    )


def _warning_codes_by_key(conn: Connection) -> dict[str, Counter]:
    """Validator output after import, keyed by the incident_key we wrote as external_id."""
    actual: dict[str, Counter] = {}
    for item in validate_all_incidents(conn):
        key = item.external_id or "INC_UNKNOWN"
        actual[key] = Counter(warning.code for warning in item.warnings)
    return actual


def _warnings_mismatch(
    expected: dict[str, Counter], actual: dict[str, Counter]
) -> ValidationWarning | None:
    """Compare per-incident warning-code multisets; describe any divergence."""
    missing: Counter = Counter()
    extra: Counter = Counter()
    expected_total = sum(sum(c.values()) for c in expected.values())
    actual_total = sum(sum(c.values()) for c in actual.values())

    for key in sorted(set(expected) | set(actual)):
        exp = expected.get(key, Counter())
        act = actual.get(key, Counter())
        missing.update(exp - act)
        extra.update(act - exp)

    if not missing and not extra:
        # Equal multisets per key imply equal totals, so totals need no separate check.
        return None

    def top(counter: Counter) -> str:
        ranked = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        return ",".join(f"{code}x{n}" for code, n in ranked)

    return ValidationWarning(
        code="INGEST_SANITIZED_WARNINGS_MISMATCH",
        message="Sanitized warnings do not match validator output after import",
        details=(
            f"expected_total={expected_total}; actual_total={actual_total}; "
            f"missing_top=[{top(missing)}]; extra_top=[{top(extra)}]"
        ),
    )


def import_sanitized_dataset(conn: Connection, dataset_dir: Path) -> SanitizedImportSummary:
    """Load a verified sanitized dataset into an EMPTY database.

    Mirrors qir_core::sanitize::import::import_sanitized_dataset. Destructive by
    nature, so it is gated four ways: the bytes parsed must match the sealed
    manifest, the incident-derived tables must be empty, incident keys must be
    unique, and every incident's carried metrics must match deterministic
    recomputation.

    Everything fallible happens before the single COMMIT. Dataset validation
    runs first, outside the write lock; the emptiness check, the inserts, and
    the post-import warning comparison then run inside one BEGIN IMMEDIATE
    transaction, so a concurrent writer cannot slip rows in behind the emptiness
    check and any failure rolls the whole import back. IncidentReview validates
    per-incident mid-loop and can leave earlier rows behind.
    """
    manifest = inspect_sanitized_dataset(dataset_dir)

    # Parse and validate the dataset before taking the write lock — none of this
    # touches the database, and holding a lock across file I/O would stall every
    # other writer for the duration.
    incidents = _read_json_list(
        _verified_payload(dataset_dir, manifest, "incidents.json"),
        "incidents.json",
        SanitizedIncident,
    )
    warnings_flat = _read_json_list(
        _verified_payload(dataset_dir, manifest, "warnings.json"),
        "warnings.json",
        SanitizedWarning,
    )

    if len(incidents) != manifest.incident_count:
        # No silent defaults: a manifest that disagrees with its payload is a
        # contract breach, not a recoverable rounding difference.
        raise SanitizeError(
            "INGEST_SANITIZED_INCIDENT_COUNT_MISMATCH",
            f"Manifest incident_count={manifest.incident_count} but "
            f"incidents.json has {len(incidents)} records",
        )

    duplicates = sorted(
        key for key, n in Counter(inc.incident_key for inc in incidents).items() if n > 1
    )
    if duplicates:
        # Caught here so it surfaces as a typed dataset error rather than a raw
        # IntegrityError from the UNIQUE(external_id, source) constraint.
        raise SanitizeError(
            "INGEST_SANITIZED_DUPLICATE_INCIDENT_KEY",
            f"Dataset repeats incident_key(s): {', '.join(duplicates)}",
        )

    incidents.sort(key=lambda inc: inc.incident_key)

    for inc in incidents:
        computed = _recomputed_metrics(inc)
        if computed != inc.metrics:
            raise SanitizeError(
                "INGEST_SANITIZED_METRICS_MISMATCH",
                f"Metrics for {inc.incident_key} do not match deterministic "
                f"recomputation: carried={inc.metrics.model_dump()}, "
                f"computed={computed.model_dump()}",
            )

    # BEGIN IMMEDIATE takes the write lock up front, so the emptiness check and
    # the inserts it guards are one atomic unit.
    conn.execute("BEGIN IMMEDIATE")
    try:
        empty, detail = _db_is_empty(conn)
        if not empty:
            raise SanitizeError(
                "INGEST_SANITIZED_DB_NOT_EMPTY",
                f"Refusing to import sanitized dataset into a non-empty database ({detail})",
            )

        for inc in incidents:
            conn.execute(
                """
                INSERT INTO incidents(
                  external_id, source, severity, title, description,
                  occurred_at, detected_at, it_aware_at, acknowledged_at,
                  mitigated_at, resolved_at, vendor, service,
                  impact_pct, service_health_pct, raw_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inc.incident_key,
                    _SANITIZED_SOURCE,
                    inc.severity or "UNKNOWN",
                    f"Incident {inc.incident_key}",
                    None,
                    inc.occurred_at,
                    inc.detected_at,
                    inc.it_aware_at,
                    inc.acknowledged_at,
                    inc.mitigated_at,
                    inc.resolved_at,
                    inc.vendor,
                    inc.service,
                    inc.impact_pct,
                    inc.service_health_pct,
                    # detection_source round-trips through raw_data because that
                    # is where the export reads it from (deviation 2) — writing
                    # it back is what makes export -> import -> export stable.
                    json.dumps({"detection_source": inc.detection_source}),
                ),
            )

        import_warnings = [
            ValidationWarning(
                code="INGEST_SANITIZED_TITLE_REDACTED",
                message="Incident titles were deterministically replaced during sanitized import",
                details=f"incidents={len(incidents)}",
            )
        ]

        # Computed pre-commit so a failure here rolls the import back instead of
        # reporting an error over an already-durable write.
        expected: dict[str, Counter] = {}
        for warning in warnings_flat:
            expected.setdefault(warning.incident_key, Counter())[warning.code] += 1
        mismatch = _warnings_mismatch(expected, _warning_codes_by_key(conn))
        if mismatch is not None:
            import_warnings.append(mismatch)
    except BaseException:
        conn.rollback()
        raise

    conn.commit()
    return SanitizedImportSummary(
        inserted_incidents=len(incidents), import_warnings=import_warnings
    )
