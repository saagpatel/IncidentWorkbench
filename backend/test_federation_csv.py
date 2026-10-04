"""Tests for the federation-ported Jira CSV import and saved mappings.

Semantics ported from IncidentReview's qir_core::ingest::jira_csv and
qir_core::profiles::jira, adapted to IncidentWorkbench's schema.
Run in isolation: `pytest test_federation_csv.py` (sibling test_* files are
live-DB scripts, not pytest suites).
"""

import pytest

from database import Database
from models.federation import JiraCsvMapping, JiraMappingProfileUpsert
from services.jira_csv_import import import_jira_csv, preview_jira_csv
from services.mapping_profiles import (
    MappingProfileInvalid,
    MappingProfileNotFound,
    delete_profile,
    get_profile,
    list_profiles,
    upsert_profile,
)


@pytest.fixture
def conn(tmp_path):
    db = Database(db_path=tmp_path / "test.db")
    db.run_migrations()
    connection = db.get_connection()
    yield connection
    connection.close()


def _mapping(**overrides) -> JiraCsvMapping:
    base = {
        "title": "Summary",
        "external_id": "Key",
        "severity": "Priority",
        "start_ts": "Created",
        "resolve_ts": "Resolved",
        "vendor": "Vendor",
        "impact_pct": "Impact",
    }
    base.update(overrides)
    return JiraCsvMapping(**base)


def _incident(conn, external_id):
    return conn.execute(
        "SELECT * FROM incidents WHERE external_id = ? AND source = 'jira'",
        (external_id,),
    ).fetchone()


class TestPreview:
    def test_returns_headers_and_capped_rows(self):
        csv_text = "Key,Summary\n" + "\n".join(f"INC-{i},t{i}" for i in range(30))
        preview = preview_jira_csv(csv_text, max_rows=10)
        assert preview.headers == ["Key", "Summary"]
        assert len(preview.rows) == 10
        assert preview.rows[0] == ["INC-0", "t0"]

    def test_empty_text_is_empty_preview(self):
        preview = preview_jira_csv("", max_rows=10)
        assert preview.headers == []
        assert preview.rows == []


class TestImportHappyPath:
    def test_inserts_with_mapped_fields(self, conn):
        csv_text = (
            "Key,Summary,Priority,Created,Resolved,Vendor,Impact\n"
            "INC-1,Checkout down,SEV1,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,acme,80\n"
        )
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert (summary.inserted, summary.updated, summary.skipped) == (1, 0, 0)
        row = _incident(conn, "INC-1")
        assert row["title"] == "Checkout down"
        assert row["severity"] == "SEV1"
        assert row["occurred_at"] == "2026-01-01T00:00:00+00:00"
        assert row["resolved_at"] == "2026-01-01T01:00:00+00:00"
        assert row["vendor"] == "acme"
        assert row["impact_pct"] == 80

    def test_synthesizes_external_id_when_unmapped(self, conn):
        csv_text = "Summary,Created\nDatabase stall,2026-01-01T00:00:00Z\n"
        summary = import_jira_csv(
            conn, csv_text, JiraCsvMapping(title="Summary", start_ts="Created")
        )
        assert summary.inserted == 1
        row = conn.execute("SELECT external_id FROM incidents").fetchone()
        assert row["external_id"].startswith("csv:")

    def test_reimport_synthetic_id_updates_not_duplicates(self, conn):
        csv_text = "Summary,Created\nDatabase stall,2026-01-01T00:00:00Z\n"
        m = JiraCsvMapping(title="Summary", start_ts="Created")
        import_jira_csv(conn, csv_text, m)
        summary = import_jira_csv(conn, csv_text, m)
        assert (summary.inserted, summary.updated) == (0, 1)
        assert conn.execute("SELECT COUNT(*) c FROM incidents").fetchone()["c"] == 1

    def test_reimport_with_filled_resolve_updates_not_duplicates(self, conn):
        # The realistic quarterly workflow: an open incident (no external_id
        # mapped) is later resolved. The synthetic id must stay stable so the
        # row updates in place rather than silently duplicating.
        m = JiraCsvMapping(title="Summary", start_ts="Created", resolve_ts="Resolved")
        import_jira_csv(conn, "Summary,Created,Resolved\nDB stall,2026-01-01T00:00:00Z,\n", m)
        summary = import_jira_csv(
            conn,
            "Summary,Created,Resolved\nDB stall,2026-01-01T00:00:00Z,2026-01-01T02:00:00Z\n",
            m,
        )
        assert (summary.inserted, summary.updated) == (0, 1)
        assert conn.execute("SELECT COUNT(*) c FROM incidents").fetchone()["c"] == 1
        row = conn.execute("SELECT resolved_at FROM incidents").fetchone()
        assert row["resolved_at"] == "2026-01-01T02:00:00+00:00"


class TestSkipAndWarn:
    def test_missing_title_row_skipped(self, conn):
        csv_text = "Key,Summary,Created\nINC-1,,2026-01-01T00:00:00Z\n"
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.skipped == 1 and summary.inserted == 0
        assert any(w.code == "INGEST_JIRA_CSV_MISSING_TITLE" for w in summary.warnings)

    def test_missing_occurred_at_skipped(self, conn):
        csv_text = "Key,Summary,Created\nINC-1,Something,\n"
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.skipped == 1 and summary.inserted == 0
        assert any(w.code == "INGEST_JIRA_CSV_MISSING_OCCURRED_AT" for w in summary.warnings)

    def test_pct_out_of_range_warns_and_nulls(self, conn):
        csv_text = "Key,Summary,Created,Impact\nINC-1,X,2026-01-01T00:00:00Z,150\n"
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.inserted == 1
        assert _incident(conn, "INC-1")["impact_pct"] is None
        assert any(w.code == "VALIDATION_PCT_OUT_OF_RANGE" for w in summary.warnings)


class TestTimestampNormalization:
    def test_no_tz_form_normalized_with_warning(self, conn):
        csv_text = "Key,Summary,Created\nINC-1,X,2026-01-01 00:00:00\n"
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.inserted == 1
        assert _incident(conn, "INC-1")["occurred_at"] == "2026-01-01T00:00:00+00:00"
        assert any(w.code == "INGEST_TS_NORMALIZED" for w in summary.warnings)

    def test_unparseable_resolve_warns_and_drops(self, conn):
        csv_text = "Key,Summary,Created,Resolved\nINC-1,X,2026-01-01T00:00:00Z,not-a-date\n"
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.inserted == 1
        assert _incident(conn, "INC-1")["resolved_at"] is None
        assert any(w.code == "INGEST_TS_UNPARSEABLE" for w in summary.warnings)


class TestPreserveOnEmpty:
    def test_update_keeps_existing_when_cell_empty(self, conn):
        m = _mapping()
        import_jira_csv(
            conn,
            "Key,Summary,Priority,Created,Resolved,Vendor,Impact\n"
            "INC-1,First,SEV1,2026-01-01T00:00:00Z,2026-01-01T01:00:00Z,acme,80\n",
            m,
        )
        # Re-import same key with empty vendor/impact/resolved -> those preserved.
        summary = import_jira_csv(
            conn,
            "Key,Summary,Priority,Created,Resolved,Vendor,Impact\n"
            "INC-1,Second,SEV2,2026-01-01T00:00:00Z,,,\n",
            m,
        )
        assert summary.updated == 1
        row = _incident(conn, "INC-1")
        assert row["title"] == "Second"  # required field overwrites
        assert row["severity"] == "SEV2"
        assert row["vendor"] == "acme"  # preserved
        assert row["impact_pct"] == 80  # preserved
        assert row["resolved_at"] == "2026-01-01T01:00:00+00:00"  # preserved

    def test_update_blank_severity_preserves_existing(self, conn):
        # A blank severity cell on update must NOT downgrade a stored SEV1 to
        # UNKNOWN (a mapping profile for a project that doesn't track severity).
        m = _mapping()
        import_jira_csv(
            conn,
            "Key,Summary,Priority,Created\nINC-1,First,SEV1,2026-01-01T00:00:00Z\n",
            m,
        )
        import_jira_csv(
            conn,
            "Key,Summary,Priority,Created\nINC-1,First,,2026-01-01T00:00:00Z\n",
            m,
        )
        assert _incident(conn, "INC-1")["severity"] == "SEV1"


class TestConflicts:
    def test_duplicate_external_id_within_import_is_conflict(self, conn):
        csv_text = (
            "Key,Summary,Created\n"
            "INC-1,First,2026-01-01T00:00:00Z\n"
            "INC-1,Second,2026-01-02T00:00:00Z\n"
        )
        summary = import_jira_csv(conn, csv_text, _mapping())
        assert summary.inserted == 1 and summary.skipped == 1
        assert len(summary.conflicts) == 1
        assert summary.conflicts[0].reason == "duplicate external_id within import"


class TestSeverityMapping:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("SEV1", "SEV1"),
            ("critical", "SEV1"),
            ("P3", "SEV3"),
            ("mystery", "UNKNOWN"),
            ("", "UNKNOWN"),
        ],
    )
    def test_severity_aliases(self, conn, raw, expected):
        csv_text = f"Key,Summary,Priority,Created\nINC-9,X,{raw},2026-01-01T00:00:00Z\n"
        import_jira_csv(conn, csv_text, _mapping())
        assert _incident(conn, "INC-9")["severity"] == expected


class TestMappingProfiles:
    def test_create_list_get_update_delete(self, conn):
        created = upsert_profile(
            conn, JiraMappingProfileUpsert(name="Q1 export", mapping=_mapping())
        )
        assert created.id is not None and created.name == "Q1 export"

        got = get_profile(conn, created.id)
        assert got.mapping.title == "Summary"

        updated = upsert_profile(
            conn,
            JiraMappingProfileUpsert(
                id=created.id, name="Q1 renamed", mapping=_mapping(title="Title")
            ),
        )
        assert updated.name == "Q1 renamed"
        assert updated.mapping.title == "Title"

        delete_profile(conn, created.id)
        assert list_profiles(conn) == []

    def test_list_orders_by_name_then_id(self, conn):
        upsert_profile(conn, JiraMappingProfileUpsert(name="beta", mapping=_mapping()))
        upsert_profile(conn, JiraMappingProfileUpsert(name="alpha", mapping=_mapping()))
        names = [p.name for p in list_profiles(conn)]
        assert names == ["alpha", "beta"]

    def test_empty_name_rejected(self, conn):
        with pytest.raises(MappingProfileInvalid):
            upsert_profile(conn, JiraMappingProfileUpsert(name="  ", mapping=_mapping()))

    def test_update_missing_id_not_found(self, conn):
        with pytest.raises(MappingProfileNotFound):
            upsert_profile(conn, JiraMappingProfileUpsert(id=999, name="x", mapping=_mapping()))

    def test_delete_missing_not_found(self, conn):
        with pytest.raises(MappingProfileNotFound):
            delete_profile(conn, 999)
