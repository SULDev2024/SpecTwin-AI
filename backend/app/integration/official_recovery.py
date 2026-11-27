"""Website adapter for the immutable official reference-based continuation."""

import hashlib
import json
import shutil

from app.integration import final_resume
from app.schemas.intelligence import AnalysisResult
from app.services.gemini import GeminiService


def prepare(settings, parent_job=None):
    from app.api.website import ROOT
    from app.api.workbench import archived
    from app.storage.intelligence import canonical_hash
    from app.storage.submissions import SubmissionCatalog

    bundle = archived("latest")
    if parent_job:
        import re

        if not re.fullmatch(r"job_[a-f0-9]{32}", parent_job["job_id"]):
            raise ValueError("Invalid parent identity")
        catalog = SubmissionCatalog(ROOT)
        entry = catalog.select(run_id=parent_job.get("run_id"))
        if not entry or entry["directory"].name != "web_" + parent_job["job_id"][4:20]:
            raise ValueError("Latest checkpoint publication unavailable")
        bundle = catalog.bundle(entry)
        checkpoint = entry["directory"] / "final-reference-execution.json"
        catalog.safe(checkpoint, catalog.archive)
        state = json.loads(checkpoint.read_bytes())
        saved = AnalysisResult.model_validate(state["analysis"])
        if canonical_hash(saved.model_dump(mode="json")) != canonical_hash(
            bundle.analysis.model_dump(mode="json")
        ):
            raise ValueError("Checkpoint differs from persisted analysis")
    analysis = bundle.analysis.model_copy(deep=True)
    document = bundle.document.content
    complete = {a.requirement_id for a in analysis.assessments}
    targets = [r.requirement_id for r in analysis.requirements if r.requirement_id not in complete]
    if len(analysis.requirements) != 66 or not 62 <= len(complete) <= 65 or not targets:
        raise ValueError("Original official inventory differs; manual review required")
    recovery = {"analysis": analysis.model_dump(mode="json"), "target_requirement_ids": targets}
    settings = settings.model_copy(update={"gemini_model": "gemini-2.5-flash"})
    plan = final_resume.prepare(document, recovery, settings, GeminiService(settings, None))
    return bundle, recovery, plan


def execute(root, prepared, output, storage, settings, client_factory=None, cancelled=None):
    from app.integration.execution import ExecutionService
    from app.schemas.integration import IntegrationRequest
    from app.storage.documents import DocumentRepository
    from app.storage.intelligence import IntelligenceStore
    from app.storage.reports import ReportStore

    bundle, recovery, plan = prepare(settings, prepared.get("parent_job"))
    if recovery != prepared["recovery"] or plan != prepared["plan"]:
        raise ValueError("Official recovery inputs changed; prepare again")
    source = (
        root
        / "docs/artifacts/stage-13b"
        / (
            "web_" + prepared["parent_job"]["job_id"][4:20]
            if prepared.get("parent_job")
            else "full-v2t"
        )
        / "source-artifacts"
    )
    state = final_resume.execute(
        bundle.document.content,
        recovery,
        plan,
        output,
        storage,
        settings.model_copy(update={"gemini_model": "gemini-2.5-flash"}),
        live=True,
        authorize=True,
        budget=2,
        source_root=source,
        client_factory=client_factory,
        cancelled=cancelled,
    )
    analysis = AnalysisResult.model_validate(state["analysis"])
    documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
    intelligence = IntelligenceStore(storage, settings.intelligence_limits)
    result = ExecutionService(documents, intelligence, settings).execute(
        IntegrationRequest(
            document_id=bundle.document.content.document_id,
            mode="existing",
            analysis_id=analysis.analysis_id,
        )
    )
    receipt = result.model_dump(mode="json")
    report = ReportStore(storage / "reports").get(receipt["artifacts"]["report"][0])
    for artifact in report.manifest.output_files:
        shutil.copyfile(
            ReportStore(storage / "reports").download(report.manifest.report_id, artifact.format),
            output / artifact.filename,
        )
    (output / "report-manifest.json").write_text(
        report.manifest.model_dump_json(indent=2), encoding="utf-8"
    )
    original = (
        source
        / bundle.document.content.document_id
        / ("original." + bundle.document.content.file_format)
    )
    receipt.update(
        actual_provider_attempts=state["actual_live_requests"],
        input_sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
    )
    (output / "submission-manifest.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8"
    )
    return receipt, analysis
