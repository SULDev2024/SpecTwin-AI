"""Read-only historical views and bounded local-workspace projections for Stage 11."""

import hashlib
import json
from pathlib import Path
from typing import Literal

from app.document_processing.common import DocumentError
from app.document_processing.pdf_support import reader, render_page
from app.schemas.corrections import CorrectionWorkspace
from app.schemas.documents import DocumentSummary, ParsedDocument
from app.schemas.evidence import EvidencePassport
from app.schemas.formal import VerificationResult
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import AnalysisResult, StrictModel
from app.schemas.investigations import InvestigationResult
from app.schemas.reports import ReportData, ReportManifest
from app.schemas.simulations import SimulationResult
from app.storage.corrections import CorrectionStore
from app.storage.demo import latest_database
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.investigations import InvestigationStore
from app.storage.reports import ReportStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore
from fastapi import APIRouter, Query
from fastapi.responses import FileResponse, Response
from pydantic import Field

ROOT = Path(__file__).resolve().parents[3]
WorkspaceKey = Literal["latest", "pilot", "synthetic", "local"]


class Workspace(StrictModel):
    key: WorkspaceKey
    read_only: bool
    provenance: str


class WorkbenchData(StrictModel):
    workspace: Workspace
    documents: list[DocumentSummary] = Field(default_factory=list)
    document: ParsedDocument | None = None
    analysis: AnalysisResult | None = None
    investigations: list[InvestigationResult] = Field(default_factory=list)
    graph: KnowledgeGraph | None = None
    verifications: list[VerificationResult] = Field(default_factory=list)
    simulations: list[SimulationResult] = Field(default_factory=list)
    passports: list[EvidencePassport] = Field(default_factory=list)
    corrections: list[CorrectionWorkspace] = Field(default_factory=list)
    reports: list[ReportData] = Field(default_factory=list)
    manifests: list[ReportManifest] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    live_execution_enabled: bool = False
    model: Literal["gemini-2.5-flash", "gemini-4-hydrogen"] = "gemini-2.5-flash"


def historical_directory(key):
    if (
        key in {"latest", "pilot"}
        and not (ROOT / "docs/artifacts/official-sample.parsed.json").exists()
    ):
        raise DocumentError("private_archive_unavailable", "Organizer archive is not bundled.", 404)
    if key == "synthetic" and (ROOT / "demo/synthetic/report").is_dir():
        return ROOT / "demo/synthetic/report"
    if key == "latest":
        return ROOT / "docs/artifacts/stage-13b/full-v2t/submission-report-final-v2"
    pointer = json.loads((ROOT / "docs/artifacts/stage-10/latest.json").read_bytes())
    case = "official-pilot" if key == "pilot" else "synthetic-full"
    manifest = ROOT / pointer["cases"][case]["manifest"]
    if not manifest.resolve().is_relative_to((ROOT / "docs/artifacts/stage-10").resolve()):
        raise DocumentError("invalid_archive", "Historical report path is invalid.", 409)
    ReportStore(manifest.parent)._safe(manifest)
    return manifest.parent


def archived(key):
    if (
        key in {"latest", "pilot"}
        and not (ROOT / "docs/artifacts/official-sample.parsed.json").exists()
    ):
        raise DocumentError(
            "private_archive_unavailable", "Genuine archive is private and is not bundled.", 404
        )
    directory = historical_directory(key)
    report = ReportData.model_validate_json((directory / "report.json").read_bytes())
    manifest = ReportManifest.model_validate_json((directory / "manifest.json").read_bytes())
    if key == "latest":
        import sqlite3

        source = ROOT / "docs/artifacts/stage-13b/full-v2t/source-artifacts"
        document = ParsedDocument.model_validate_json(
            (source / report.metadata.document_id / "parsed.json").read_bytes()
        )
        database = latest_database(ROOT)
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:

            def read(table, identity):
                row = db.execute(f"SELECT body FROM {table} WHERE id=?", (identity,)).fetchone()
                if not row:
                    raise DocumentError("archive_missing", "Historical artifact unavailable.", 409)
                return row[0]

            analysis = AnalysisResult.model_validate_json(read("runs", report.metadata.analysis_id))
            investigation = InvestigationResult.model_validate_json(
                read("investigations", report.metadata.investigation_id)
            )
            graph = KnowledgeGraph.model_validate_json(
                read("knowledge_graphs", report.metadata.graph_id)
            )
        if document.content.fingerprint != report.metadata.document_fingerprint or (
            analysis.document_fingerprint != document.content.fingerprint
            or investigation.document_fingerprint != document.content.fingerprint
            or graph.metadata.document_fingerprint != document.content.fingerprint
            or analysis.analysis_id != report.metadata.analysis_id
            or graph.graph_id != report.metadata.graph_id
        ):
            raise DocumentError("archive_mismatch", "Archive fingerprint differs.", 409)
        return WorkbenchData(
            workspace=Workspace(
                key="latest", read_only=True, provenance="historical_live_full_scope_partial"
            ),
            documents=[summary(document)],
            document=document,
            analysis=analysis,
            investigations=[investigation],
            graph=graph,
            passports=[x.passport for x in report.passports],
            corrections=[x.workspace for x in report.corrections],
            reports=[report],
            manifests=[manifest],
            limitations=[x.message for x in report.limitations],
        )
    if key == "pilot":
        document = ParsedDocument.model_validate_json(
            (ROOT / "docs/artifacts/official-sample.parsed.json").read_bytes()
        )
        analysis = AnalysisResult.model_validate_json(
            (ROOT / "docs/artifacts/stage-03e/consolidated-pilot-analysis.json").read_bytes()
        )
        investigation = InvestigationResult.model_validate(
            json.loads(
                (ROOT / "docs/artifacts/stage-03e/investigation-validation.json").read_bytes()
            )["result"]
        )
        investigations = [investigation]
        graph = KnowledgeGraph.model_validate_json(
            (ROOT / "docs/artifacts/stage-03e/pilot-semantic.graph.json").read_bytes()
        )
    else:
        from app.simulation.fixtures import build

        document, _ = build("conflicting_notifications")
        analysis, graph, investigations = None, None, []
    if document.content.fingerprint != report.metadata.document_fingerprint:
        raise DocumentError("archive_mismatch", "Archive document version differs.", 409)
    if key == "pilot" and (
        analysis.analysis_id != report.metadata.analysis_id
        or investigation.document_fingerprint != document.content.fingerprint
        or graph.graph_id != report.metadata.graph_id
    ):
        raise DocumentError("archive_mismatch", "Archive analysis context differs.", 409)
    return WorkbenchData(
        workspace=Workspace(
            key=key,
            read_only=True,
            provenance="historical_live_partial" if key == "pilot" else "synthetic_fixture",
        ),
        documents=[summary(document)],
        document=document,
        analysis=analysis,
        investigations=investigations,
        graph=graph,
        verifications=[x.result for x in report.formal],
        simulations=[x.result for x in report.simulations],
        passports=[x.passport for x in report.passports],
        corrections=[x.workspace for x in report.corrections],
        reports=[report],
        manifests=[manifest],
        limitations=[x.message for x in report.limitations],
    )


def summary(parsed):
    return DocumentSummary(
        document_id=parsed.content.document_id,
        original_filename=parsed.metadata.original_filename,
        file_format=parsed.content.file_format,
        status=parsed.content.status,
        file_size=parsed.metadata.file_size,
        statistics=parsed.content.statistics,
    )


def workbench_router(documents, intelligence, *, catalog=None, live_enabled=False):
    router = APIRouter(prefix="/api/v1/workbench", tags=["workbench"])

    @router.get("/workspaces", response_model=list[Workspace])
    def workspaces():
        return [
            Workspace(key="latest", read_only=True, provenance="historical_live_partial"),
            Workspace(key="pilot", read_only=True, provenance="historical_live_partial"),
            Workspace(key="synthetic", read_only=True, provenance="synthetic_fixture"),
            Workspace(key="local", read_only=False, provenance="local_persisted"),
        ]

    @router.get("/workspaces/{key}", response_model=WorkbenchData)
    def get(
        key: WorkspaceKey,
        document_id: str | None = Query(None, pattern=r"^doc_[a-f0-9]{32}$"),
        run_id: str | None = Query(None, pattern=r"^report_[a-f0-9]{32}$"),
    ):
        if key == "latest" and catalog:
            entries = catalog.entries()
            official = catalog.official(entries=entries)
            if official:
                data = catalog.bundle(official, entries=entries)
                data.workspace = Workspace(
                    key="latest", read_only=True, provenance="latest_genuine_official_publication"
                )
                data.live_execution_enabled = live_enabled
                return data
        if key != "local":
            return archived(key)
        if catalog:
            entries = catalog.entries()
            entry = catalog.select(document_id, run_id, entries=entries)
            if run_id and not entry:
                raise DocumentError("run_not_found", "Run is outside selected document.", 404)
            if entry:
                data = catalog.bundle(entry, entries=entries)
                data.live_execution_enabled = live_enabled
                data.documents = (
                    documents.list(0, 100, entries=entries)
                    if getattr(documents, "catalog", None) is catalog
                    else documents.list(0, 100)
                )
                working = CorrectionStore(intelligence)
                for item in working.list(0, 100):
                    value = working.get(item["correction_id"])
                    if (
                        value.request.document_id == data.document.content.document_id
                        and value.request.analysis_id
                        == (data.analysis.analysis_id if data.analysis else None)
                    ):
                        data.corrections.append(value)
                if working.versions(data.document.content.document_id):
                    data.limitations.append(
                        "A local document revision exists. This analysis, its findings, graph, "
                        "reports and evidence remain historical and are stale for the revised "
                        "document; semantic reanalysis has not run."
                    )
                return data
        data = WorkbenchData(
            live_execution_enabled=live_enabled,
            workspace=Workspace(key="local", read_only=False, provenance="local_persisted"),
            documents=documents.list(0, 100),
            limitations=[
                "Local inventory is bounded to 100 documents; document lists support paging."
            ],
        )
        if not document_id:
            return data
        data.document = parsed = documents.get(document_id)
        fingerprint = parsed.content.fingerprint
        for item in intelligence.list(100):
            result = intelligence.get(item["analysis_id"])
            if (
                result.request.document_id == document_id
                and result.document_fingerprint == fingerprint
            ):
                data.analysis = result
                break
        for item in InvestigationStore(intelligence).list(100):
            result = InvestigationStore(intelligence).get(item["investigation_id"])
            if result.document_id == document_id and result.document_fingerprint == fingerprint:
                data.investigations.append(result)
        gs = GraphStore(intelligence, documents)
        for item in gs.list(0, 100):
            if item["metadata"]["document_id"] == document_id:
                candidate = gs.get(item["graph_id"])
                if candidate.metadata.document_fingerprint == fingerprint:
                    data.graph = candidate
                    break
        for store, identity, target in (
            (VerificationStore(intelligence, documents), "verification_id", data.verifications),
            (SimulationStore(intelligence, documents), "simulation_id", data.simulations),
            (CorrectionStore(intelligence), "correction_id", data.corrections),
        ):
            for item in store.list(0, 100):
                value = store.get(item[identity])
                request = (
                    value.scenario.rule_request if identity == "simulation_id" else value.request
                )
                if (
                    request.document_id == document_id
                    and request.document_fingerprint == fingerprint
                ):
                    if request.analysis_id and (
                        not data.analysis or request.analysis_id != data.analysis.analysis_id
                    ):
                        continue
                    target.append(value)
        for item in EvidenceStore(intelligence, documents).list(0, 100):
            run = EvidenceStore(intelligence, documents).get(item["run_id"], fresh=False)
            if (
                run.request.document_id == document_id
                and (run.request.document_fingerprint == fingerprint)
                and (
                    not run.request.analysis_id
                    or (data.analysis and run.request.analysis_id == data.analysis.analysis_id)
                )
            ):
                try:
                    fresh = EvidenceStore(intelligence, documents).get(item["run_id"])
                except DocumentError as exc:
                    data.limitations.append("Excluded evidence run: " + exc.code)
                    continue
                data.passports.extend(fresh.passports)
        rs = ReportStore(intelligence.root / "reports")
        for item in rs.list(0, 100):
            value = rs.get(item["report_id"])
            if value.report.metadata.document_id == document_id and (
                value.report.metadata.document_fingerprint == fingerprint
            ):
                data.reports.append(value.report)
                data.manifests.append(value.manifest)
        data.reports.sort(key=lambda r: r.metadata.generated_at, reverse=True)
        if (
            (data.analysis and data.analysis.request.mode == "fixture")
            or any(w.request.provenance == "synthetic_fixture" for w in data.corrections)
            or any(p.provenance.mode == "fixture" for p in data.passports)
        ):
            data.workspace.provenance = "synthetic_local"
        return data

    @router.get("/local-runs")
    def local_runs():
        return (
            [
                dict(
                    run_id=e["report"].metadata.report_id,
                    document_id=e["document"].content.document_id,
                    filename=e["document"].metadata.original_filename,
                    generated_at=e["report"].metadata.generated_at,
                    status=e["manifest"].status,
                )
                for e in catalog.entries()
            ]
            if catalog
            else []
        )

    @router.get("/workspaces/{key}/reports/{report_id}/download")
    def download(
        key: WorkspaceKey,
        report_id: str,
        format: Literal["pdf", "json", "html", "docx", "md"] = "pdf",
    ):
        if key == "local":
            entry = catalog.select(run_id=report_id) if catalog else None
            path = (
                catalog.download(entry, format)
                if entry
                else ReportStore(intelligence.root / "reports").download(report_id, format)
            )
            return FileResponse(
                path,
                filename="report." + format,
                media_type="application/pdf" if format == "pdf" else "application/octet-stream",
            )
        directory = historical_directory(key)
        manifest = ReportManifest.model_validate_json((directory / "manifest.json").read_bytes())
        if report_id != manifest.report_id:
            raise DocumentError("report_not_found", "Report not found in this workspace.", 404)
        artifact = next((a for a in manifest.output_files if a.format == format), None)
        if not artifact or artifact.filename != "report." + format:
            raise DocumentError("report_format_unavailable", "Report format unavailable.", 404)
        path = ReportStore(directory)._safe(directory / artifact.filename)
        if path.stat().st_size != artifact.bytes or (
            hashlib.sha256(path.read_bytes()).hexdigest() != artifact.sha256
        ):
            raise DocumentError("report_corrupt", "Report integrity check failed.", 409)
        media = {
            "pdf": "application/pdf",
            "json": "application/json",
            "md": "text/markdown",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "html": "application/octet-stream",
        }
        return FileResponse(
            path,
            filename="report." + format,
            media_type=media[format],
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @router.get("/workspaces/{key}/reports/{report_id}/preview")
    def preview(key: WorkspaceKey, report_id: str, page: int = Query(1, ge=1, le=1000)):
        path = (
            download(key, report_id, "pdf").path
            if key == "local"
            else download(key, report_id, "pdf").path
        )
        pdf = reader(path)
        if page > len(pdf.pages):
            raise DocumentError("page_not_found", "Report page not found.", 404)
        return Response(
            render_page(path, page - 1),
            media_type="image/png",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=60"},
        )

    return router
