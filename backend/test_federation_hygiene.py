"""Tests for the federation-ported validation report and sanitized export.

Semantics ported from IncidentReview's qir_core::validate and
qir_core::sanitize, adapted to IncidentWorkbench's schema.
Run in isolation: `pytest test_federation_hygiene.py` (sibling test_* files
are live-DB scripts, not pytest suites).
"""

import hashlib
import json

import pytest

from database import Database
from services.sanitize import (
    SanitizeError,
    export_sanitized_dataset,
    import_sanitized_dataset,
    inspect_sanitized_dataset,
)
from services.validation_report import validate_all_incidents


@pytest.fixture
def conn(tmp_path):
    db = Database(db_path=tmp_path / "test.db")
    db.run_migrations()
    connection = db.get_connection()
    yield connection
    connection.close()


def _insert(conn, external_id, **fields):
    base = {
        "external_id": external_id,
        "source": "jira",
        "severity": "SEV2",
        "title": f"Incident {external_id}",
        "description": "",
        "occurred_at": "2026-01-01T00:00:00+00:00",
        "resolved_at": None,
        "raw_data": "{}",
        "detected_at": None,
        "it_aware_at": None,
        "acknowledged_at": None,
        "mitigated_at": None,
        "vendor": None,
        "service": None,
        "impact_pct": None,
        "service_health_pct": None,
    }
    base.update(fields)
    cols = ", ".join(base)
    marks = ", ".join("?" * len(base))
    conn.execute(f"INSERT INTO incidents ({cols}) VALUES ({marks})", tuple(base.values()))
    conn.commit()


class TestValidationReport:
    def test_clean_incident_has_no_warnings(self, conn):
        _insert(
            conn,
            "INC-1",
            occurred_at="2026-01-01T00:00:00+00:00",
            detected_at="2026-01-01T00:05:00+00:00",
            resolved_at="2026-01-01T01:00:00+00:00",
            impact_pct=50,
        )
        report = validate_all_incidents(conn)
        assert len(report) == 1
        assert report[0].warnings == []

    def test_order_violation_flagged(self, conn):
        _insert(
            conn,
            "INC-2",
            occurred_at="2026-01-01T00:10:00+00:00",
            detected_at="2026-01-01T00:05:00+00:00",  # before occurred
        )
        codes = [w.code for w in validate_all_incidents(conn)[0].warnings]
        assert "VALIDATION_TS_ORDER_VIOLATION" in codes

    def test_pct_out_of_range_flagged(self, conn):
        _insert(conn, "INC-3", impact_pct=150)
        codes = [w.code for w in validate_all_incidents(conn)[0].warnings]
        assert "VALIDATION_PCT_OUT_OF_RANGE" in codes

    def test_unparseable_timestamp_flagged(self, conn):
        _insert(conn, "INC-4", detected_at="not-a-timestamp")
        codes = [w.code for w in validate_all_incidents(conn)[0].warnings]
        assert "VALIDATION_TS_PARSE_FAILED" in codes

    def test_sorted_by_external_id_then_title_then_id(self, conn):
        _insert(conn, "ZZZ")
        _insert(conn, "AAA")
        report = validate_all_incidents(conn)
        assert [item.external_id for item in report] == ["AAA", "ZZZ"]


def _seed_two(conn):
    _insert(
        conn,
        "INC-1",
        occurred_at="2026-01-01T00:00:00+00:00",
        detected_at="2026-01-01T00:30:00+00:00",
        resolved_at="2026-01-01T02:00:00+00:00",
        vendor="Acme Corp",
        service="checkout",
        impact_pct=50,
        service_health_pct=20,
        raw_data=json.dumps({"detection_source": "PagerDuty"}),
    )
    _insert(
        conn,
        "INC-2",
        occurred_at="2026-01-02T00:00:00+00:00",
        vendor="Beta LLC",
        service="search",
        raw_data=json.dumps({"detection_source": "Datadog"}),
    )


class TestSanitizedExport:
    def test_export_writes_manifest_and_files(self, conn, tmp_path):
        _seed_two(conn)
        result = export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "test-1.0")
        assert result.incident_count == 2
        export_dir = tmp_path / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"
        assert export_dir.is_dir()
        assert (export_dir / "sanitized_manifest.json").is_file()
        incidents = json.loads((export_dir / "incidents.json").read_text())
        assert [i["incident_key"] for i in incidents] == ["INC_001", "INC_002"]

    def test_pseudonymizes_and_strips_pii(self, conn, tmp_path):
        _seed_two(conn)
        export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "test-1.0")
        export_dir = tmp_path / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"
        incidents = json.loads((export_dir / "incidents.json").read_text())
        blob = json.dumps(incidents)
        # No raw category names leak.
        assert "Acme Corp" not in blob and "checkout" not in blob and "PagerDuty" not in blob
        # Deterministic pseudonyms present.
        assert {i["vendor"] for i in incidents} == {"VENDOR_A", "VENDOR_B"}
        assert {i["service"] for i in incidents} == {"SERVICE_001", "SERVICE_002"}
        assert incidents[0]["detection_source"].startswith("DETECT_")
        # Metrics carried; INC-1 MTTR = 2h.
        assert incidents[0]["metrics"]["mttr_seconds"] == 7200

    def test_dest_not_dir_raises(self, conn, tmp_path):
        _seed_two(conn)
        with pytest.raises(SanitizeError) as exc:
            export_sanitized_dataset(conn, tmp_path / "nope", "2026-01-03T12:00:00Z", "v")
        assert exc.value.code == "EXPORT_SANITIZED_DEST_NOT_DIR"

    def test_dest_exists_raises(self, conn, tmp_path):
        _seed_two(conn)
        export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "v")
        with pytest.raises(SanitizeError) as exc:
            export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "v")
        assert exc.value.code == "EXPORT_SANITIZED_DEST_EXISTS"


class TestSanitizedInspect:
    def _export(self, conn, tmp_path):
        _seed_two(conn)
        export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "test-1.0")
        return tmp_path / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"

    def test_roundtrip_export_then_inspect_ok(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        manifest = inspect_sanitized_dataset(export_dir)
        assert manifest.manifest_version == 1
        assert manifest.incident_count == 2

    def test_tampered_file_fails_hash_check(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        (export_dir / "incidents.json").write_text("[]")
        with pytest.raises(SanitizeError) as exc:
            inspect_sanitized_dataset(export_dir)
        assert exc.value.code in {
            "INGEST_SANITIZED_MANIFEST_HASH_MISMATCH",
            "INGEST_SANITIZED_MANIFEST_BYTES_MISMATCH",
        }

    def test_missing_file_fails(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        (export_dir / "warnings.json").unlink()
        with pytest.raises(SanitizeError) as exc:
            inspect_sanitized_dataset(export_dir)
        assert exc.value.code == "INGEST_SANITIZED_FILE_MISSING"

    def test_not_a_directory_fails(self, tmp_path):
        with pytest.raises(SanitizeError) as exc:
            inspect_sanitized_dataset(tmp_path / "does-not-exist")
        assert exc.value.code == "INGEST_SANITIZED_NOT_DIR"


def _reseal(dataset_dir):
    """Recompute manifest hashes/sizes so tampering reaches the guard under test.

    Without this, any edit to incidents.json dies at the hash check and the
    metrics/count guards are never exercised — a false-oracle trap.
    """
    manifest = json.loads((dataset_dir / "sanitized_manifest.json").read_text())
    for info in manifest["files"]:
        raw = (dataset_dir / info["filename"]).read_bytes()
        info["sha256"] = hashlib.sha256(raw).hexdigest()
        info["bytes"] = len(raw)
    (dataset_dir / "sanitized_manifest.json").write_text(json.dumps(manifest, indent=2))


class TestSanitizedImport:
    def _export(self, conn, tmp_path):
        _seed_two(conn)
        export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "test-1.0")
        return tmp_path / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"

    def _fresh(self, tmp_path, name="fresh.db"):
        db = Database(db_path=tmp_path / name)
        db.run_migrations()
        return db.get_connection()

    def test_import_into_empty_db_inserts_all(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        target = self._fresh(tmp_path)
        try:
            summary = import_sanitized_dataset(target, export_dir)
            assert summary.inserted_incidents == 2
            rows = target.execute(
                "SELECT external_id, source, title FROM incidents ORDER BY external_id"
            ).fetchall()
            assert [r["external_id"] for r in rows] == ["INC_001", "INC_002"]
            assert {r["source"] for r in rows} == {"sanitized"}
            assert [r["title"] for r in rows] == ["Incident INC_001", "Incident INC_002"]
        finally:
            target.close()

    def test_export_import_export_is_byte_stable(self, conn, tmp_path):
        """The real round-trip oracle: re-exporting an imported dataset reproduces it.

        This is what proves detection_source survives the raw_data round-trip
        and that every carried field lands in a column the export reads back.
        """
        export_dir = self._export(conn, tmp_path)
        target = self._fresh(tmp_path)
        try:
            import_sanitized_dataset(target, export_dir)
            second_root = tmp_path / "second"
            second_root.mkdir()
            export_sanitized_dataset(target, second_root, "2026-01-03T12:00:00Z", "test-1.0")
            again = second_root / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"
            assert json.loads((again / "incidents.json").read_text()) == json.loads(
                (export_dir / "incidents.json").read_text()
            )
        finally:
            target.close()

    def test_refuses_when_incidents_present(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        with pytest.raises(SanitizeError) as exc:
            import_sanitized_dataset(conn, export_dir)
        assert exc.value.code == "INGEST_SANITIZED_DB_NOT_EMPTY"

    def test_refuses_when_only_derived_table_populated(self, conn, tmp_path):
        """Deviation 3 must be load-bearing: an empty incidents table is not enough.

        A leftover cluster run would otherwise survive the import and reference
        incidents that no longer exist.
        """
        export_dir = self._export(conn, tmp_path)
        target = self._fresh(tmp_path)
        try:
            target.execute(
                "INSERT INTO cluster_runs (n_clusters, method, parameters) VALUES (2, 'kmeans', '{}')"
            )
            target.commit()
            with pytest.raises(SanitizeError) as exc:
                import_sanitized_dataset(target, export_dir)
            assert exc.value.code == "INGEST_SANITIZED_DB_NOT_EMPTY"
            assert "cluster_runs=1" in exc.value.message
        finally:
            target.close()

    def test_tampered_metrics_rejected_and_db_untouched(self, conn, tmp_path):
        """Validation runs before the first INSERT, so nothing is left behind."""
        export_dir = self._export(conn, tmp_path)
        incidents = json.loads((export_dir / "incidents.json").read_text())
        incidents[1]["metrics"]["mttr_seconds"] = 999999
        (export_dir / "incidents.json").write_text(json.dumps(incidents, indent=2))
        _reseal(export_dir)

        target = self._fresh(tmp_path)
        try:
            with pytest.raises(SanitizeError) as exc:
                import_sanitized_dataset(target, export_dir)
            assert exc.value.code == "INGEST_SANITIZED_METRICS_MISMATCH"
            # The first incident was valid; it must NOT have been inserted.
            assert target.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
        finally:
            target.close()

    def test_manifest_count_mismatch_rejected(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        incidents = json.loads((export_dir / "incidents.json").read_text())
        (export_dir / "incidents.json").write_text(json.dumps(incidents[:1], indent=2))
        _reseal(export_dir)

        target = self._fresh(tmp_path)
        try:
            with pytest.raises(SanitizeError) as exc:
                import_sanitized_dataset(target, export_dir)
            assert exc.value.code == "INGEST_SANITIZED_INCIDENT_COUNT_MISMATCH"
        finally:
            target.close()

    def test_clean_import_reports_only_redaction_warning(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        target = self._fresh(tmp_path)
        try:
            summary = import_sanitized_dataset(target, export_dir)
            codes = [w.code for w in summary.import_warnings]
            assert codes == ["INGEST_SANITIZED_TITLE_REDACTED"]
        finally:
            target.close()

    def test_warning_drift_surfaces_as_warning_not_error(self, conn, tmp_path):
        """A doctored warnings.json degrades to a reported mismatch, not a failure.

        Warnings are advisory metadata; unlike metrics they must not block a
        dataset whose incidents are otherwise sound.
        """
        export_dir = self._export(conn, tmp_path)
        warnings = json.loads((export_dir / "warnings.json").read_text())
        warnings.append({"incident_key": "INC_001", "code": "FABRICATED_CODE"})
        (export_dir / "warnings.json").write_text(json.dumps(warnings, indent=2))
        _reseal(export_dir)

        target = self._fresh(tmp_path)
        try:
            summary = import_sanitized_dataset(target, export_dir)
            assert summary.inserted_incidents == 2
            mismatch = [
                w for w in summary.import_warnings if w.code == "INGEST_SANITIZED_WARNINGS_MISMATCH"
            ]
            assert len(mismatch) == 1
            assert "FABRICATED_CODEx1" in mismatch[0].details
        finally:
            target.close()

    def test_round_trip_stable_past_single_letter_labels(self, conn, tmp_path):
        """Round-trip stability must hold past 26 distinct vendors, not just at n=2.

        `_pseudo_map` assigns A..Z then AA, AB, ... Re-running it over its own
        output re-sorts lexicographically ("VENDOR_AA" < "VENDOR_B"), which
        renamed 26 of 27 vendors on the second export until the map was made
        idempotent. The 2-incident round-trip test cannot see this.
        """
        for i in range(30):
            _insert(
                conn,
                f"INC-{i:03d}",
                vendor=f"vendor-{i:02d}",
                service=f"service-{i:02d}",
                occurred_at="2026-01-01T00:00:00+00:00",
                resolved_at="2026-01-01T02:00:00+00:00",
            )
        export_sanitized_dataset(conn, tmp_path, "2026-01-03T12:00:00Z", "test-1.0")
        first = tmp_path / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"
        # Sanity: the export really did exceed single-letter labels.
        vendors = {i["vendor"] for i in json.loads((first / "incidents.json").read_text())}
        assert any(len(v.split("_")[1]) > 1 for v in vendors)

        target = self._fresh(tmp_path)
        try:
            import_sanitized_dataset(target, first)
            second_root = tmp_path / "second"
            second_root.mkdir()
            export_sanitized_dataset(target, second_root, "2026-01-03T12:00:00Z", "test-1.0")
            again = second_root / "IncidentWorkbenchSanitized_2026_01_03T12_00_00Z"
            assert json.loads((again / "incidents.json").read_text()) == json.loads(
                (first / "incidents.json").read_text()
            )
        finally:
            target.close()

    def test_duplicate_incident_key_rejected_as_typed_error(self, conn, tmp_path):
        """A repeated key must not escape as a raw sqlite3.IntegrityError -> 500."""
        export_dir = self._export(conn, tmp_path)
        incidents = json.loads((export_dir / "incidents.json").read_text())
        incidents[1]["incident_key"] = incidents[0]["incident_key"]
        (export_dir / "incidents.json").write_text(json.dumps(incidents, indent=2))
        _reseal(export_dir)

        target = self._fresh(tmp_path)
        try:
            with pytest.raises(SanitizeError) as exc:
                import_sanitized_dataset(target, export_dir)
            assert exc.value.code == "INGEST_SANITIZED_DUPLICATE_INCIDENT_KEY"
            assert target.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
        finally:
            target.close()

    def test_bytes_changed_after_inspection_are_rejected(self, conn, tmp_path):
        """The parse must re-verify the bytes it reads, not trust the earlier hash.

        Simulates the concurrent-write window between inspect and parse by
        rewriting the file with content whose length matches the manifest, so
        only a genuine re-hash of the parsed buffer can catch it.
        """
        from services.sanitize import _verified_payload, read_sanitized_manifest

        export_dir = self._export(conn, tmp_path)
        manifest = read_sanitized_manifest(export_dir)
        original = (export_dir / "incidents.json").read_bytes()
        swapped = bytearray(original)
        swapped[-2] = ord(" ") if swapped[-2] != ord(" ") else ord("\n")
        (export_dir / "incidents.json").write_bytes(bytes(swapped))

        with pytest.raises(SanitizeError) as exc:
            _verified_payload(export_dir, manifest, "incidents.json")
        assert exc.value.code == "INGEST_SANITIZED_MANIFEST_HASH_MISMATCH"

    def test_malformed_incidents_json_rejected(self, conn, tmp_path):
        export_dir = self._export(conn, tmp_path)
        (export_dir / "incidents.json").write_text('{"not": "a list"}')
        _reseal(export_dir)
        target = self._fresh(tmp_path)
        try:
            with pytest.raises(SanitizeError) as exc:
                import_sanitized_dataset(target, export_dir)
            assert exc.value.code == "INGEST_SANITIZED_DECODE_FAILED"
        finally:
            target.close()
