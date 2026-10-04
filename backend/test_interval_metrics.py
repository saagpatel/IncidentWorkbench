"""Tests for the federation-ported interval metrics and pain scoring.

Canonical expectations ported from IncidentReview's
crates/qir_core/tests/validate_and_metrics.rs, plus edge cases.
Run in isolation: `pytest test_interval_metrics.py` (sibling test_* files
are live-DB scripts, not pytest suites).
"""

import pytest

from database import Database
from services.interval_metrics import (
    compute_incident_intervals,
    compute_pain_units,
    top_n_by_count,
    top_n_by_pain,
)
from services.metrics import MetricsCalculator


class TestComputeIncidentIntervals:
    def test_full_chain_computes_all_five(self):
        m = compute_incident_intervals(
            occurred_at="2026-01-01T00:00:00Z",
            detected_at="2026-01-01T00:05:00Z",
            it_aware_at="2026-01-01T00:10:00Z",
            acknowledged_at="2026-01-01T00:12:00Z",
            mitigated_at="2026-01-01T00:30:00Z",
            resolved_at="2026-01-01T00:40:00Z",
        )
        assert m.warnings == []
        assert m.mttd_seconds == 300
        assert m.it_awareness_lag_seconds == 300
        assert m.mtta_seconds == 120
        assert m.time_to_mitigation_seconds == 1080
        assert m.mttr_seconds == 2400

    def test_ordering_violation_yields_none_plus_warning(self):
        # ack before awareness: mtta must be None, not silently corrected
        m = compute_incident_intervals(
            occurred_at="2026-01-01T00:00:00Z",
            detected_at="2026-01-01T00:05:00Z",
            it_aware_at="2026-01-01T00:10:00Z",
            acknowledged_at="2026-01-01T00:08:00Z",
            mitigated_at=None,
            resolved_at="2026-01-01T00:40:00Z",
        )
        assert m.mtta_seconds is None
        assert any("METRICS_TS_ORDER_VIOLATION" in w for w in m.warnings)
        # unaffected intervals still compute
        assert m.mttd_seconds == 300
        assert m.mttr_seconds == 2400

    def test_missing_endpoints_yield_none_without_warnings(self):
        m = compute_incident_intervals(
            occurred_at="2026-01-01T00:00:00Z",
            detected_at=None,
            it_aware_at=None,
            acknowledged_at=None,
            mitigated_at=None,
            resolved_at=None,
        )
        assert m.warnings == []
        assert m.mttd_seconds is None
        assert m.it_awareness_lag_seconds is None
        assert m.mtta_seconds is None
        assert m.time_to_mitigation_seconds is None
        assert m.mttr_seconds is None

    def test_unparseable_timestamp_warns_and_yields_none(self):
        m = compute_incident_intervals(
            occurred_at="not-a-timestamp",
            detected_at="2026-01-01T00:05:00Z",
            it_aware_at=None,
            acknowledged_at=None,
            mitigated_at=None,
            resolved_at="2026-01-01T00:40:00Z",
        )
        assert any("METRICS_TS_PARSE_FAILED" in w for w in m.warnings)
        assert m.mttd_seconds is None
        # occurred_at unparseable -> parses to None -> MTTR falls back to
        # detected_at -> resolved_at
        assert m.mttr_seconds == 2100

    def test_mttr_falls_back_to_detected_when_occurred_absent(self):
        m = compute_incident_intervals(
            occurred_at=None,
            detected_at="2026-01-01T00:05:00Z",
            it_aware_at=None,
            acknowledged_at=None,
            mitigated_at=None,
            resolved_at="2026-01-01T01:05:00Z",
        )
        assert m.mttr_seconds == 3600

    def test_sqlite_space_separated_timestamps_parse(self):
        m = compute_incident_intervals(
            occurred_at="2026-01-01 00:00:00+00:00",
            detected_at="2026-01-01 00:05:00+00:00",
            it_aware_at=None,
            acknowledged_at=None,
            mitigated_at=None,
            resolved_at=None,
        )
        assert m.warnings == []
        assert m.mttd_seconds == 300


class TestComputePainUnits:
    def test_happy_path(self):
        # impact 50 * degradation (100-20=80) * 3600s
        assert compute_pain_units(50, 20, 3600) == 14_400_000

    def test_zero_impact_clamps_to_zero(self):
        assert compute_pain_units(0, 20, 3600) == 0

    def test_out_of_range_inputs_yield_none(self):
        assert compute_pain_units(101, 20, 3600) is None
        assert compute_pain_units(50, -1, 3600) is None
        assert compute_pain_units(50, 20, -5) is None

    def test_missing_any_input_yields_none(self):
        assert compute_pain_units(None, 20, 3600) is None
        assert compute_pain_units(50, None, 3600) is None
        assert compute_pain_units(50, 20, None) is None

    def test_full_health_means_zero_pain(self):
        assert compute_pain_units(50, 100, 3600) == 0


class TestStableRollups:
    def test_top_n_by_count_ties_break_alphabetically(self):
        counts = {"zeta": 3, "alpha": 3, "mid": 5}
        assert list(top_n_by_count(counts, 3)) == ["mid", "alpha", "zeta"]

    def test_top_n_by_pain_orders_by_pain_then_count_then_key(self):
        buckets = {
            "b-low-count": (100, 1),
            "a-high-count": (100, 4),
            "c-most-pain": (500, 1),
            "d-tied-all": (100, 4),
        }
        result = top_n_by_pain(buckets, 4)
        assert list(result) == ["c-most-pain", "a-high-count", "d-tied-all", "b-low-count"]
        assert result["c-most-pain"] == 500

    def test_top_n_truncates(self):
        counts = {f"k{i}": i for i in range(20)}
        assert len(top_n_by_count(counts, 10)) == 10


@pytest.fixture
def calculator(tmp_path):
    db = Database(db_path=tmp_path / "test.db")
    db.run_migrations()
    conn = db.get_connection()
    yield conn, MetricsCalculator(conn)
    conn.close()


def _insert(conn, external_id, **fields):
    base = {
        "external_id": external_id,
        "source": "jira",
        "severity": "SEV2",
        "title": f"Incident {external_id}",
        "description": "",
        "occurred_at": "2026-01-01T00:00:00Z",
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


class TestMetricsCalculatorIntegration:
    def test_intervals_and_pain_roll_up(self, calculator):
        conn, calc = calculator
        _insert(
            conn,
            "INC-1",
            occurred_at="2026-01-01T00:00:00Z",
            detected_at="2026-01-01T00:30:00Z",
            it_aware_at="2026-01-01T00:45:00Z",
            acknowledged_at="2026-01-01T01:00:00Z",
            mitigated_at="2026-01-01T01:30:00Z",
            resolved_at="2026-01-01T02:00:00Z",
            vendor="acme",
            service="checkout",
            impact_pct=50,
            service_health_pct=20,
        )
        _insert(
            conn,
            "INC-2",
            occurred_at="2026-01-02T00:00:00Z",
            detected_at="2026-01-02T01:30:00Z",
            resolved_at="2026-01-02T04:00:00Z",
            vendor="acme",
            service="search",
            impact_pct=10,
            service_health_pct=90,
        )
        r = calc.calculate()
        assert r.total_incidents == 2
        # mean MTTD over both: (1800 + 5400) / 2 / 3600 = 1.0h
        assert r.mean_detection_hours == pytest.approx(1.0)
        # only INC-1 has the later timestamps
        assert r.mean_acknowledge_hours == pytest.approx(0.25)
        assert r.mean_mitigation_hours == pytest.approx(0.5)
        # pain: INC-1 = 50*80*7200, INC-2 = 10*10*14400
        assert r.total_pain_units == 50 * 80 * 7200 + 10 * 10 * 14400
        assert r.by_vendor == {"acme": 2}
        assert list(r.pain_by_service) == ["checkout", "search"]
        assert r.interval_warnings == []

    def test_incidents_without_lifecycle_fields_still_work(self, calculator):
        conn, calc = calculator
        _insert(conn, "INC-3", resolved_at="2026-01-01T02:00:00Z")
        r = calc.calculate()
        assert r.total_incidents == 1
        assert r.mean_detection_hours is None
        assert r.total_pain_units is None
        assert r.by_vendor == {}
        # pre-existing MTTR path unaffected
        assert r.mean_resolution_hours == pytest.approx(2.0)

    def test_ordering_violation_surfaces_in_warnings(self, calculator):
        conn, calc = calculator
        _insert(
            conn,
            "INC-4",
            detected_at="2026-01-01T00:30:00Z",
            it_aware_at="2026-01-01T00:10:00Z",
        )
        r = calc.calculate()
        assert any("METRICS_TS_ORDER_VIOLATION" in w for w in r.interval_warnings)
        assert r.mean_awareness_lag_hours is None
