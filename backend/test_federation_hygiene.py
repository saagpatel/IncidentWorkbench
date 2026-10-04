"""Tests for the federation-ported validation report and sanitized export.

Semantics ported from IncidentReview's qir_core::validate and
qir_core::sanitize, adapted to IncidentWorkbench's schema.
Run in isolation: `pytest test_federation_hygiene.py` (sibling test_* files
are live-DB scripts, not pytest suites).
"""

import json

import pytest

from database import Database
from services.sanitize import (
    SanitizeError,
    export_sanitized_dataset,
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
