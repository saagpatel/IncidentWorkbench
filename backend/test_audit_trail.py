"""Tests for the destructive-action audit trail.

Run in isolation: `pytest test_audit_trail.py` (sibling test_* files are
live-DB scripts, not pytest suites).
"""

import json
import logging

import pytest

from observability.audit import AUDIT_LOGGER_NAME, record_audit_event
from observability.logging import JsonLogFormatter
from security.auth import AuthUser


@pytest.fixture
def actor():
    return AuthUser(user_id=7, username="ops-admin", roles={"admin"})


def _audit_records(caplog):
    return [r for r in caplog.records if r.name == AUDIT_LOGGER_NAME]


class TestAuditRecord:
    def test_names_the_actor_and_outcome(self, actor, caplog):
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            record_audit_event("reports.sanitized_import", actor=actor, outcome="succeeded")

        records = _audit_records(caplog)
        assert len(records) == 1
        payload = records[0].audit
        assert payload["action"] == "reports.sanitized_import"
        assert payload["outcome"] == "succeeded"
        assert payload["actor_user_id"] == 7
        assert payload["actor_username"] == "ops-admin"

    def test_detail_is_carried_when_supplied(self, actor, caplog):
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            record_audit_event(
                "reports.sanitized_import",
                actor=actor,
                outcome="failed",
                detail={"code": "INGEST_SANITIZED_DB_NOT_EMPTY"},
            )
        assert _audit_records(caplog)[0].audit["detail"] == {
            "code": "INGEST_SANITIZED_DB_NOT_EMPTY"
        }

    def test_detail_omitted_rather_than_null_when_absent(self, actor, caplog):
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            record_audit_event("some.action", actor=actor, outcome="attempted")
        assert "detail" not in _audit_records(caplog)[0].audit


class TestAuditSurvivesFormatting:
    def test_json_formatter_emits_the_audit_payload(self, actor, caplog):
        """The true oracle: `extra` fields are dropped by the base formatter.

        Asserting on the record object alone would pass even if the audit
        payload never reached a log line, which is the failure mode that makes
        an audit trail worthless.
        """
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            record_audit_event(
                "reports.sanitized_import",
                actor=actor,
                outcome="succeeded",
                detail={"inserted_incidents": 12},
            )

        line = JsonLogFormatter().format(_audit_records(caplog)[0])
        payload = json.loads(line)
        assert payload["audit"]["actor_username"] == "ops-admin"
        assert payload["audit"]["detail"]["inserted_incidents"] == 12
        assert payload["level"] == "INFO"

    def test_ordinary_records_carry_no_audit_key(self, caplog):
        """A non-audit log line must not grow an empty audit field."""
        with caplog.at_level(logging.INFO, logger="plain"):
            logging.getLogger("plain").info("nothing to see")
        line = JsonLogFormatter().format(caplog.records[0])
        assert "audit" not in json.loads(line)


class TestEndpointWiring:
    """The helper working proves nothing if the route never calls it."""

    @pytest.mark.parametrize(
        ("route_name", "action"),
        [
            ("sanitized_import", "reports.sanitized_import"),
            ("sanitized_inspect", "reports.sanitized_inspect"),
        ],
    )
    def test_rejected_traversal_is_audited(self, actor, caplog, route_name, action):
        import asyncio

        from fastapi import HTTPException

        import routers.reports as reports
        from models.api import SanitizedInspectRequest

        route = getattr(reports, route_name)
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(route(SanitizedInspectRequest(folder="../../etc"), actor))

        assert exc.value.status_code == 400
        records = _audit_records(caplog)
        assert len(records) == 1
        payload = records[0].audit
        assert payload["action"] == action
        assert payload["outcome"] == "failed"
        assert payload["actor_username"] == "ops-admin"
        assert payload["detail"]["reason"] == "path outside export root"

    def test_absolute_path_cannot_escape_the_export_root(self, actor, caplog):
        """`root / "/etc"` yields "/etc" — the guard must catch that, not just "..".

        A traversal test using only `..` would pass against a guard that merely
        stripped dot segments, so this pins the absolute-path case separately.
        """
        import asyncio

        from fastapi import HTTPException

        from models.api import SanitizedInspectRequest
        from routers.reports import sanitized_import

        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(sanitized_import(SanitizedInspectRequest(folder="/etc"), actor))

        assert exc.value.status_code == 400
        assert _audit_records(caplog)[0].audit["detail"]["folder"] == "/etc"

    def test_export_audits_attempt_and_success_with_artifact(self, actor, caplog, monkeypatch):
        """Export must name the actor AND the artifact it wrote."""
        import asyncio

        import routers.reports as reports
        from models.federation import SanitizedExportResult

        monkeypatch.setattr(
            reports,
            "export_sanitized_dataset",
            lambda *a, **k: SanitizedExportResult(export_dir="exports/ds-001", incident_count=4),
        )

        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            result = asyncio.run(reports.sanitized_export(actor))

        assert result.incident_count == 4
        outcomes = [r.audit["outcome"] for r in _audit_records(caplog)]
        assert outcomes == ["attempted", "succeeded"]
        success = _audit_records(caplog)[1].audit
        assert success["action"] == "reports.sanitized_export"
        assert success["actor_username"] == "ops-admin"
        assert success["detail"] == {"export_dir": "exports/ds-001", "incident_count": 4}

    def test_export_failure_is_audited_and_still_raises(self, actor, caplog, monkeypatch):
        import asyncio

        from fastapi import HTTPException

        import routers.reports as reports
        from services.sanitize import SanitizeError

        def _boom(*a, **k):
            raise SanitizeError("EXPORT_SANITIZED_DEST_EXISTS", "already there")

        monkeypatch.setattr(reports, "export_sanitized_dataset", _boom)

        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
            with pytest.raises(HTTPException) as exc:
                asyncio.run(reports.sanitized_export(actor))

        assert exc.value.status_code == 409
        records = _audit_records(caplog)
        assert [r.audit["outcome"] for r in records] == ["attempted", "failed"]
        assert records[1].audit["detail"]["code"] == "EXPORT_SANITIZED_DEST_EXISTS"
