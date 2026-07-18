"""Report generation router."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from config import settings
from database import db
from exceptions import OllamaModelNotFoundError, OllamaUnavailableError
from models.api import ReportGenerateRequest, SanitizedInspectRequest
from models.cluster import ClusterResult
from models.federation import (
    IncidentValidationReportItem,
    SanitizedExportManifest,
    SanitizedExportResult,
    SanitizedImportSummary,
)
from models.report import MetricsResult, ReportResult
from observability.audit import record_audit_event
from security.auth import AuthUser, require_roles_dependency
from services.docx_generator import DocxGenerator
from services.metrics import MetricsCalculator
from services.ollama_client import OllamaClient
from services.sanitize import (
    SanitizeError,
    export_sanitized_dataset,
    import_sanitized_dataset,
    inspect_sanitized_dataset,
)
from services.summarizer import ClusterSummarizer
from services.validation_report import validate_all_incidents

router = APIRouter(prefix="/reports", tags=["reports"])
AdminUser = Annotated[AuthUser, Depends(require_roles_dependency({"admin"}))]

_SANITIZED_EXPORT_ACTION = "reports.sanitized_export"
_SANITIZED_INSPECT_ACTION = "reports.sanitized_inspect"
_SANITIZED_IMPORT_ACTION = "reports.sanitized_import"


def _resolve_dataset_dir(folder: str, *, actor: AuthUser, action: str) -> Path:
    """Resolve a caller-supplied folder inside the export root, or reject it.

    Single implementation so the traversal guard and its audit record cannot
    drift apart: a future route that resolves a caller path through this helper
    gets the rejection audited automatically rather than by remembering to.
    """
    root = _sanitized_export_root().resolve()
    candidate = (root / folder).resolve()
    # `root / folder` lets an absolute folder replace root entirely, so the
    # is_relative_to check after resolve() is doing real work, not decoration.
    if candidate == root or not candidate.is_relative_to(root):
        record_audit_event(
            action,
            actor=actor,
            outcome="failed",
            detail={"folder": folder, "reason": "path outside export root"},
        )
        raise HTTPException(
            status_code=400, detail="folder must be within the sanitized export root"
        )
    return candidate


def _sanitized_export_root() -> Path:
    """Server-owned root for sanitized datasets (no caller-supplied paths)."""
    root = settings.db_path.parent / "sanitized_exports"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _app_version() -> str:
    try:
        from importlib.metadata import version

        return version("incident-workbench")
    except Exception:
        return "unknown"


def _fallback_executive_summary(
    quarter: str,
    metrics: MetricsResult,
    clusters: list[ClusterResult],
    error: Exception,
) -> str:
    """Generate deterministic summary text when Ollama is unavailable."""
    top_cluster = max(clusters, key=lambda c: c.size, default=None)
    top_cluster_text = (
        f"Top cluster: {top_cluster.summary or f'Cluster {top_cluster.cluster_id}'} "
        f"({top_cluster.size} incidents)."
        if top_cluster
        else "No clusters were available for summarization."
    )

    return (
        f"{quarter} incident summary generated without Ollama due to: {error}.\n\n"
        f"Total incidents: {metrics.total_incidents}. "
        f"SEV1: {metrics.sev1_count}, SEV2: {metrics.sev2_count}, "
        f"SEV3: {metrics.sev3_count}, SEV4: {metrics.sev4_count}.\n\n"
        f"Mean resolution (hours): {metrics.mean_resolution_hours}. "
        f"P90 resolution (hours): {metrics.p90_resolution_hours}.\n\n"
        f"{top_cluster_text}"
    )


@router.post("/generate")
async def generate_report(request: ReportGenerateRequest, current_user: AdminUser) -> dict:
    """Generate a Word document report for a cluster run."""
    del current_user
    conn = db.get_connection()

    try:
        # Verify cluster run exists
        cursor = conn.execute(
            "SELECT id FROM cluster_runs WHERE id = ?",
            (request.cluster_run_id,),
        )
        run_row = cursor.fetchone()
        if not run_row:
            raise HTTPException(status_code=404, detail="Cluster run not found")

        run_id = run_row["id"]

        # Get clusters for this run
        cursor = conn.execute(
            """
            SELECT id, cluster_label, summary, centroid_text
            FROM clusters
            WHERE run_id = ?
            ORDER BY id
            """,
            (run_id,),
        )
        cluster_rows = cursor.fetchall()

        # Build cluster results
        clusters = []
        for cluster_row in cluster_rows:
            cluster_id = cluster_row["id"]

            # Get incident IDs for this cluster
            cursor = conn.execute(
                "SELECT incident_id FROM cluster_members WHERE cluster_id = ?",
                (cluster_id,),
            )
            incident_ids = [r["incident_id"] for r in cursor.fetchall()]

            clusters.append(
                ClusterResult(
                    cluster_id=cluster_row["cluster_label"],
                    incident_ids=incident_ids,
                    size=len(incident_ids),
                    summary=cluster_row["summary"],
                    centroid_text=cluster_row["centroid_text"],
                )
            )

        # Calculate metrics
        calc = MetricsCalculator(conn)
        metrics = calc.calculate()

        # Generate executive summary
        ollama = OllamaClient()
        try:
            summarizer = ClusterSummarizer(ollama, conn)
            try:
                executive_summary = await summarizer.generate_executive_summary(
                    quarter=request.quarter_label,
                    metrics=metrics,
                    clusters=clusters,
                )
            except (OllamaUnavailableError, OllamaModelNotFoundError) as error:
                executive_summary = _fallback_executive_summary(
                    quarter=request.quarter_label,
                    metrics=metrics,
                    clusters=clusters,
                    error=error,
                )
        finally:
            await ollama.close()

        # Create report record
        report_id = str(uuid4())
        report = ReportResult(
            report_id=report_id,
            cluster_run_id=request.cluster_run_id,
            title=request.title,
            executive_summary=executive_summary,
            metrics=metrics,
            created_at=datetime.now(timezone.utc).isoformat(),
            docx_path=None,
        )

        # Generate DOCX file
        output_dir = Path.home() / ".incident-workbench" / "reports"
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{report_id}.docx"

        generator = DocxGenerator()
        generator.generate(report, clusters, request.chart_pngs, str(output_path))

        report.docx_path = str(output_path)

        # Store in database
        conn.execute(
            """
            INSERT INTO reports (id, cluster_run_id, title, executive_summary,
                               metrics_json, created_at, docx_path)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report.report_id,
                report.cluster_run_id,
                report.title,
                report.executive_summary,
                metrics.model_dump_json(),
                report.created_at,
                report.docx_path,
            ),
        )
        conn.commit()

        return {"report_id": report.report_id, "docx_path": report.docx_path}

    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("")
async def list_reports() -> list[ReportResult]:
    """List all generated reports."""
    conn = db.get_connection()

    try:
        cursor = conn.execute(
            """
            SELECT id, cluster_run_id, title, executive_summary,
                   metrics_json, created_at, docx_path
            FROM reports
            ORDER BY created_at DESC
            """
        )
        rows = cursor.fetchall()

        reports = []
        for row in rows:
            metrics = MetricsResult(**json.loads(row["metrics_json"]))
            reports.append(
                ReportResult(
                    report_id=row["id"],
                    cluster_run_id=row["cluster_run_id"],
                    title=row["title"],
                    executive_summary=row["executive_summary"],
                    metrics=metrics,
                    created_at=row["created_at"],
                    docx_path=row["docx_path"],
                )
            )

        return reports

    finally:
        conn.close()


@router.get("/{report_id}/download")
async def download_report(report_id: str) -> FileResponse:
    """Download a generated report."""
    conn = db.get_connection()

    try:
        cursor = conn.execute("SELECT docx_path, title FROM reports WHERE id = ?", (report_id,))
        row = cursor.fetchone()

        if not row or not row["docx_path"]:
            raise HTTPException(status_code=404, detail="Report not found")

        docx_path = row["docx_path"]
        if not os.path.exists(docx_path):
            raise HTTPException(status_code=404, detail="DOCX file not found on disk")

        # Create filename from report title
        filename = f"{row['title'].replace(' ', '_')}_{report_id[:8]}.docx"

        return FileResponse(
            path=docx_path,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=filename,
        )

    finally:
        conn.close()


# --- Data hygiene (federation port from IncidentReview) --------------------


@router.get("/validation")
async def incident_validation_report(
    current_user: AdminUser,
) -> list[IncidentValidationReportItem]:
    """Per-incident timestamp-order and percent-range validation findings."""
    del current_user
    conn = db.get_connection()
    try:
        return validate_all_incidents(conn)
    finally:
        conn.close()


@router.post("/sanitized-export")
async def sanitized_export(current_user: AdminUser) -> SanitizedExportResult:
    """Write a PII-stripped, hash-sealed dataset under the server export root."""
    record_audit_event(_SANITIZED_EXPORT_ACTION, actor=current_user, outcome="attempted")
    conn = db.get_connection()
    try:
        export_time = datetime.now(timezone.utc).isoformat()
        result = export_sanitized_dataset(
            conn, _sanitized_export_root(), export_time, _app_version()
        )
    except SanitizeError as exc:
        record_audit_event(
            _SANITIZED_EXPORT_ACTION,
            actor=current_user,
            outcome="failed",
            detail={"code": exc.code},
        )
        raise HTTPException(
            status_code=409, detail={"code": exc.code, "message": exc.message}
        ) from exc
    except BaseException:
        record_audit_event(
            _SANITIZED_EXPORT_ACTION,
            actor=current_user,
            outcome="failed",
            detail={"code": "UNEXPECTED"},
        )
        raise
    finally:
        conn.close()

    # Names the artifact produced: an export writes incident data to disk, so
    # "who exported what, and where did it land" is the whole point of the record.
    record_audit_event(
        _SANITIZED_EXPORT_ACTION,
        actor=current_user,
        outcome="succeeded",
        detail={"export_dir": result.export_dir, "incident_count": result.incident_count},
    )
    return result


@router.post("/sanitized-inspect")
async def sanitized_inspect(
    request: SanitizedInspectRequest, current_user: AdminUser
) -> SanitizedExportManifest:
    """Verify a sanitized dataset's manifest, files, and hashes."""
    # Read-only, so successful inspections are not audited — that would be noise.
    # A rejected traversal still is: the attempt is the security signal, and the
    # shared resolver records it.
    candidate = _resolve_dataset_dir(
        request.folder, actor=current_user, action=_SANITIZED_INSPECT_ACTION
    )
    try:
        return inspect_sanitized_dataset(candidate)
    except SanitizeError as exc:
        raise HTTPException(
            status_code=400, detail={"code": exc.code, "message": exc.message}
        ) from exc


@router.post("/sanitized-import")
async def sanitized_import(
    request: SanitizedInspectRequest, current_user: AdminUser
) -> SanitizedImportSummary:
    """Load a sanitized dataset into an empty database. Destructive; admin-only."""
    candidate = _resolve_dataset_dir(
        request.folder, actor=current_user, action=_SANITIZED_IMPORT_ACTION
    )
    record_audit_event(
        _SANITIZED_IMPORT_ACTION,
        actor=current_user,
        outcome="attempted",
        detail={"folder": request.folder},
    )
    conn = db.get_connection()
    try:
        # Hashing, an N-row insert loop, and a full re-validation pass are far
        # more synchronous work than the sibling sanitized-* routes do; running
        # it inline would block the whole worker for every import.
        summary = await run_in_threadpool(import_sanitized_dataset, conn, candidate)
    except SanitizeError as exc:
        record_audit_event(
            _SANITIZED_IMPORT_ACTION,
            actor=current_user,
            outcome="failed",
            detail={"folder": request.folder, "code": exc.code},
        )
        # A populated database is a conflict the caller can resolve; every other
        # failure means the dataset itself is unusable.
        status = 409 if exc.code == "INGEST_SANITIZED_DB_NOT_EMPTY" else 400
        raise HTTPException(
            status_code=status, detail={"code": exc.code, "message": exc.message}
        ) from exc
    except BaseException:
        # An unexpected failure is the case an audit trail matters most for;
        # re-raised untouched so the generic handler still owns the response.
        record_audit_event(
            _SANITIZED_IMPORT_ACTION,
            actor=current_user,
            outcome="failed",
            detail={"folder": request.folder, "code": "UNEXPECTED"},
        )
        raise
    finally:
        conn.close()

    record_audit_event(
        _SANITIZED_IMPORT_ACTION,
        actor=current_user,
        outcome="succeeded",
        detail={"folder": request.folder, "inserted_incidents": summary.inserted_incidents},
    )
    return summary
