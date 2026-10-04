-- Federation port from IncidentReview (see repository-renaissance
-- docs/INCIDENT-FEDERATION-DIFF.md): lifecycle timestamps for the
-- five-interval metric suite and attribution fields for pain scoring
-- and repeat-offender analysis. All nullable — metrics compute only
-- when the relevant fields are present.

ALTER TABLE incidents ADD COLUMN detected_at TIMESTAMP;
ALTER TABLE incidents ADD COLUMN it_aware_at TIMESTAMP;
ALTER TABLE incidents ADD COLUMN acknowledged_at TIMESTAMP;
ALTER TABLE incidents ADD COLUMN mitigated_at TIMESTAMP;
ALTER TABLE incidents ADD COLUMN vendor TEXT;
ALTER TABLE incidents ADD COLUMN service TEXT;
ALTER TABLE incidents ADD COLUMN impact_pct INTEGER;
ALTER TABLE incidents ADD COLUMN service_health_pct INTEGER;
