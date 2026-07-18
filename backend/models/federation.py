"""Federation port models (IncidentReview -> IncidentWorkbench).

Shapes ported from qir_core's ingest/profiles/validate modules
(repository-renaissance docs/INCIDENT-FEDERATION-DIFF.md, payload items 3-4):
the Jira CSV column mapping, its saved profiles, and the structured validation
warning used by the CSV import and the validation report.
"""

from pydantic import BaseModel, Field


class ValidationWarning(BaseModel):
    """A non-fatal finding surfaced instead of a silent correction.

    Mirrors qir_core::domain::ValidationWarning (code + message + optional
    details). Warnings never mutate data; they explain what was preserved or
    skipped so a reviewer can decide.
    """

    code: str
    message: str
    details: str | None = None

    @classmethod
    def new(cls, code: str, message: str, details: str | None = None) -> "ValidationWarning":
        return cls(code=code, message=message, details=details)


class JiraCsvMapping(BaseModel):
    """CSV column headers mapped onto incident fields.

    Mirrors qir_core::ingest::jira_csv::JiraCsvMapping. Every value is the
    *source CSV header name*; `title` is required (an incident needs a title),
    the rest are optional. Timestamp headers map onto IncidentWorkbench's
    schema: start_ts -> occurred_at, first_observed_ts -> detected_at,
    it_awareness_ts -> it_aware_at, ack_ts -> acknowledged_at,
    mitigate_ts -> mitigated_at, resolve_ts -> resolved_at.
    """

    title: str = Field(..., min_length=1)
    external_id: str | None = None
    description: str | None = None
    severity: str | None = None
    detection_source: str | None = None
    vendor: str | None = None
    service: str | None = None
    impact_pct: str | None = None
    service_health_pct: str | None = None
    start_ts: str | None = None
    first_observed_ts: str | None = None
    it_awareness_ts: str | None = None
    ack_ts: str | None = None
    mitigate_ts: str | None = None
    resolve_ts: str | None = None


class JiraCsvPreview(BaseModel):
    """Headers and a bounded sample of rows for the mapping UI."""

    headers: list[str]
    rows: list[list[str]]


class JiraImportConflict(BaseModel):
    """A row that could not be imported without ambiguity (surfaced, not merged)."""

    row: int
    reason: str
    external_id: str | None = None
    fingerprint: str | None = None


class JiraImportSummary(BaseModel):
    """Outcome of a CSV import: counts, conflicts, and warnings."""

    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    conflicts: list[JiraImportConflict] = Field(default_factory=list)
    warnings: list[ValidationWarning] = Field(default_factory=list)


class JiraMappingProfile(BaseModel):
    """A persisted, named Jira CSV column mapping."""

    id: int
    name: str
    mapping: JiraCsvMapping


class JiraMappingProfileUpsert(BaseModel):
    """Create (id omitted) or update (id present) a mapping profile."""

    id: int | None = None
    name: str
    mapping: JiraCsvMapping


# --- Validation report (federation payload item 4) -------------------------
class IncidentValidationReportItem(BaseModel):
    """Per-incident validation findings (timestamp order, percent range)."""

    id: int
    external_id: str | None = None
    title: str
    warnings: list[ValidationWarning] = Field(default_factory=list)


# --- Sanitized export (federation payload item 4) --------------------------
class SanitizedMetrics(BaseModel):
    """Deterministic per-incident interval metrics carried in the export."""

    mttd_seconds: int | None = None
    it_awareness_lag_seconds: int | None = None
    mtta_seconds: int | None = None
    time_to_mitigation_seconds: int | None = None
    mttr_seconds: int | None = None


class SanitizedIncident(BaseModel):
    """A PII-stripped incident: pseudonymized categories, no free text."""

    incident_key: str
    severity: str | None = None
    detection_source: str | None = None
    vendor: str | None = None
    service: str | None = None
    impact_pct: int | None = None
    service_health_pct: int | None = None
    occurred_at: str | None = None
    detected_at: str | None = None
    it_aware_at: str | None = None
    acknowledged_at: str | None = None
    mitigated_at: str | None = None
    resolved_at: str | None = None
    metrics: SanitizedMetrics
    warning_count: int = 0


class SanitizedWarning(BaseModel):
    """A validation warning code attributed to a pseudonymized incident (no details)."""

    incident_key: str
    code: str


class SanitizedFileInfo(BaseModel):
    """Integrity record for one file in a sanitized dataset."""

    filename: str
    bytes: int
    sha256: str


class SanitizedExportManifest(BaseModel):
    """Manifest describing and hash-sealing a sanitized dataset."""

    manifest_version: int
    app_version: str
    export_time: str
    incident_count: int
    files: list[SanitizedFileInfo]


class SanitizedExportResult(BaseModel):
    """Outcome of a sanitized export: where it landed and how many incidents."""

    export_dir: str
    incident_count: int


class SanitizedImportSummary(BaseModel):
    """Outcome of loading a sanitized dataset into an empty database.

    No `inserted_timeline_events` counterpart to IncidentReview's summary:
    IncidentWorkbench has no timeline-event store, so the dataset never
    carries them and reporting a hardcoded zero would be noise.
    """

    inserted_incidents: int = 0
    import_warnings: list[ValidationWarning] = Field(default_factory=list)
