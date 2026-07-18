-- Federation port from IncidentReview (repository-renaissance
-- docs/INCIDENT-FEDERATION-DIFF.md, payload item 3): saved Jira CSV column
-- mappings. A team without live Jira API credentials imports an offline CSV
-- export by naming which columns map to which incident fields; saving that
-- mapping as a named profile makes the next quarter's import one click.
--
-- Mirrors qir_core::profiles::jira (jira_mapping_profiles: id, name,
-- mapping_json, created_at). Name is not uniquely constrained — IncidentReview
-- upserts by id, and its list orders by (name, id), permitting duplicate names.

CREATE TABLE IF NOT EXISTS jira_mapping_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    mapping_json TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_jira_mapping_profiles_name
    ON jira_mapping_profiles (name, id);
