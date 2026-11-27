"""Append-only profile generation from a checksum-validated published report context."""

import json
import shutil
import sqlite3
import uuid

from app.document_processing.common import DocumentError
from app.reporting.service import ReportService
from app.schemas.reports import ReportConfiguration, ReportRequest
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from app.storage.reports import ReportStore


def generate(catalog, report_id, profile, settings):
    entry = catalog.select(run_id=report_id)
    if not entry:
        raise DocumentError("report_context_missing", "Select a published report context.", 409)
    catalog.bundle(entry)  # Validate document, graph, analysis and report compatibility.
    meta = entry["report"].metadata
    receipt = entry["receipt"]
    name = "report-" + profile.replace("_", "-") + "-" + uuid.uuid4().hex[:12]
    output = catalog.root / "docs/artifacts/stage-13b" / name
    storage = catalog.root / "data/intelligence/stage13b-workspace" / name
    from app.integration.live_execution import namespaces

    namespaces(output, storage)
    output.mkdir()
    storage.mkdir()
    shutil.copytree(entry["directory"] / "source-artifacts", output / "source-artifacts")
    with sqlite3.connect(
        (entry["store"] / "intelligence.sqlite3").as_uri() + "?mode=ro", uri=True
    ) as source:
        with sqlite3.connect(storage / "intelligence.sqlite3") as target:
            source.backup(target)
    documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
    intelligence = IntelligenceStore(storage, settings.intelligence_limits)
    evidence = receipt.get("artifacts", {}).get("evidence", [])
    if not evidence:
        from app.storage.evidence import EvidenceStore

        evidence = list(dict.fromkeys(p.passport.run_id for p in entry["report"].passports))
        for identity in evidence:
            EvidenceStore(intelligence, documents).get(identity)
    result = ReportService(
        documents, intelligence, secrets=(settings.gemini_api_key.get_secret_value(),)
    ).generate(
        ReportRequest(
            document_id=meta.document_id,
            document_fingerprint=meta.document_fingerprint,
            analysis_id=meta.analysis_id,
            investigation_id=meta.investigation_id,
            graph_id=meta.graph_id,
            verification_ids=meta.verification_ids,
            simulation_ids=meta.simulation_ids,
            evidence_run_ids=evidence,
            correction_ids=meta.correction_ids,
            configuration=ReportConfiguration(
                profile=profile, formats=["pdf", "json", "html", "docx", "md"]
            ),
        )
    )
    if result.manifest.errors:
        raise DocumentError(
            "report_profile_failed", "Some report formats failed; original report preserved.", 409
        )
    for artifact in result.manifest.output_files:
        shutil.copyfile(
            ReportStore(storage / "reports").download(result.manifest.report_id, artifact.format),
            output / artifact.filename,
        )
    (output / "report-manifest.json").write_text(
        result.manifest.model_dump_json(indent=2), encoding="utf-8"
    )
    publication = dict(
        status="partial",
        actual_provider_attempts=0,
        document_fingerprint=meta.document_fingerprint,
        artifacts=dict(report=[result.manifest.report_id], evidence=evidence),
        source_report_id=report_id,
    )
    (output / "submission-manifest.json").write_text(
        json.dumps(publication, indent=2), encoding="utf-8"
    )
    return dict(
        report_id=result.manifest.report_id,
        document_id=meta.document_id,
        profile=profile,
        pages=result.manifest.metrics.pdf_pages,
        directory=str(output),
    )
