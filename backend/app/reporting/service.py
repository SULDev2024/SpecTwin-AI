"""Aggregate once, render selected formats and persist an honest execution manifest."""

import hashlib
import uuid
from datetime import UTC, datetime
from time import perf_counter

from app.document_processing.cli import atomic_json
from app.document_processing.pdf_support import reader
from app.reporting import renderers
from app.reporting.aggregation import aggregate
from app.reporting.collection import collect
from app.schemas.reports import (
    ReportArtifact,
    ReportGenerationResult,
    ReportManifest,
    ReportMetrics,
)
from app.storage.reports import ReportStore
from docx import Document


class ReportService:
    def __init__(self, documents, intelligence, root=None, secrets=()):
        self.documents, self.intelligence = documents, intelligence
        self.store = ReportStore(root or intelligence.root / "reports")
        self.secrets = secrets

    def generate(self, request, *, execution=None):
        started = datetime.now(UTC)
        inputs = collect(request, self.documents, self.intelligence)
        report = aggregate(request, inputs, self.secrets)
        generation_id = "generation_" + uuid.uuid4().hex
        directory = self.store.directory(report.metadata.report_id, generation_id)
        metrics = ReportMetrics(
            aggregation_seconds=report.metrics.aggregation_seconds,
            historical_inference=report.metrics.historical_inference,
        )
        artifacts, errors = [], []
        try:
            chart = (
                renderers.chart_png(report, request.configuration.max_charts)
                if request.configuration.max_charts
                else None
            )
        except Exception:
            chart = None
            errors.append("Диаграмма недоступна; табличные значения сохранены.")
        # JSON is the complete canonical model, not independently calculated renderer data.
        for format in dict.fromkeys(request.configuration.formats):
            path = directory / ("report." + format)
            before = perf_counter()
            try:
                if format == "pdf":
                    renderers.pdf(report, path, request.configuration, chart)
                    document = reader(path)
                    if not document.pages or not all(
                        p.mediabox.width < 600 for p in document.pages
                    ):
                        raise ValueError("Invalid PDF dimensions/pages")
                    metrics.pdf_pages = len(document.pages)
                    if "Отчет" not in document.pages[0].extract_text():
                        raise ValueError("PDF Cyrillic text extraction failed")
                elif format == "docx":
                    renderers.docx(report, path, chart)
                    if not Document(path).paragraphs:
                        raise ValueError("Invalid editable DOCX")
                elif format == "html":
                    path.write_text(renderers.html(report, chart), encoding="utf-8")
                elif format == "md":
                    path.write_text(renderers.markdown(report), encoding="utf-8")
                else:
                    atomic_json(path, report.model_dump_json(indent=2))
                if path.stat().st_size > request.configuration.max_export_bytes:
                    raise ValueError("Report format exceeds byte limit")
                metrics.render_seconds[format] = perf_counter() - before
                metrics.file_bytes[format] = path.stat().st_size
                artifacts.append(
                    ReportArtifact(
                        format=format,
                        filename=path.name,
                        bytes=path.stat().st_size,
                        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    )
                )
            except Exception:
                # No raw library exception, source data, credentials or personal path is exported.
                errors.append("Не удалось сформировать формат " + format)
                path.unlink(missing_ok=True)
        completed = ["report_collection", "report_aggregation"] + [
            "render_" + a.format for a in artifacts
        ]
        partial = ["analysis"] if report.metadata.analysis_status != "completed" else []
        skipped = {}
        for label, available in (
            ("graph", bool(report.graph)),
            ("formal", bool(report.coverage.executable_rules)),
            ("simulation", bool(report.coverage.executed_simulations)),
            ("evidence", bool(report.passports)),
            ("corrections", bool(report.corrections)),
        ):
            if not available:
                skipped[label] = "Совместимые выполненные входы не предоставлены."
        if execution:
            completed = execution.get("completed", []) + completed
            partial = execution.get("partial", []) + partial
            skipped.update(execution.get("skipped", {}))
        failed = (execution.get("failed", []) if execution else []) + ["render" if errors else ""]
        failed = [x for x in failed if x]
        manifest = ReportManifest(
            generation_id=generation_id,
            report_id=report.metadata.report_id,
            input_fingerprint=request.document_fingerprint,
            execution_mode=execution.get("mode", "existing") if execution else "existing",
            started_at=started,
            completed_at=datetime.now(UTC),
            completed_stages=completed,
            partial_stages=list(dict.fromkeys(partial)),
            failed_stages=failed,
            skipped_stages=skipped,
            artifact_identifiers=dict(
                analysis=[report.metadata.analysis_id] if report.metadata.analysis_id else [],
                graph=[report.metadata.graph_id] if report.metadata.graph_id else [],
                verifications=report.metadata.verification_ids,
                simulations=report.metadata.simulation_ids,
                passports=report.metadata.passport_ids,
                corrections=report.metadata.correction_ids,
            ),
            output_files=artifacts,
            coverage=report.coverage,
            status="failed"
            if not artifacts
            else "partial"
            if partial or errors or failed or inputs["limitations"]
            else "completed",
            report_status="failed"
            if not artifacts
            else "partial_render_failure"
            if errors
            else "generated",
            errors=errors,
            metrics=metrics,
        )
        result = ReportGenerationResult(report=report, manifest=manifest)
        atomic_json(directory / "manifest.json", manifest.model_dump_json(indent=2))
        return self.store.save(result)
