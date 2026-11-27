"""Offline report inputs: genuine immutable snapshots or explicitly synthetic contracts."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from app.document_processing.common import DocumentError
from app.schemas.corrections import CorrectionWorkspace
from app.schemas.evidence import EvidenceVerificationRun
from app.schemas.formal import VerificationResult
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisRequest,
    AnalysisResult,
    CriterionAssessment,
    EvidenceReference,
    QualityCriterion,
    RequirementQualityAssessment,
    SemanticRequirement,
)
from app.schemas.reports import ReportRequest
from app.schemas.simulations import SimulationResult
from app.services.analysis_cli import ParsedArtifactRepository
from app.simulation.fixtures import build
from app.storage.corrections import CorrectionStore
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore

ROOT = Path(__file__).resolve().parents[3]


def seed_workspace(store, workspace):
    repository = CorrectionStore(store)
    try:
        existing = repository.get(workspace.correction_id)
    except DocumentError as exc:
        if exc.code != "correction_not_found":
            raise
        repository.save(workspace)
    else:
        if existing.request != workspace.request or existing.finding != workspace.finding:
            raise DocumentError(
                "snapshot_conflict", "Existing workspace has different inputs.", 409
            )


def seed_pilot(store):
    old = ROOT / "docs/artifacts/stage-03e"
    documents = ParsedArtifactRepository(ROOT / "docs/artifacts/official-sample.parsed.json")
    analysis = AnalysisResult.model_validate_json(
        (old / "consolidated-pilot-analysis.json").read_bytes()
    )
    store.save(analysis)
    graph = KnowledgeGraph.model_validate_json((old / "pilot-semantic.graph.json").read_bytes())
    GraphStore(store, documents).save(graph)
    formal = VerificationResult.model_validate_json(
        (old / "formal-verification-validation.json").read_bytes()
    )
    VerificationStore(store, documents).save(formal)
    passports = EvidenceVerificationRun.model_validate_json(
        (old / "evidence-passports.json").read_bytes()
    )
    EvidenceStore(store, documents).save(passports)
    pointer = json.loads((ROOT / "docs/artifacts/stage-09/latest.json").read_bytes())
    corrections = []
    for path in sorted((ROOT / pointer["artifacts"]).glob("pilot-finding*.json")):
        w = CorrectionWorkspace.model_validate_json(path.read_bytes())
        seed_workspace(store, w)
        corrections.append(w.correction_id)
    return documents, ReportRequest(
        document_id=analysis.request.document_id,
        document_fingerprint=analysis.document_fingerprint,
        analysis_id=analysis.analysis_id,
        graph_id=graph.graph_id,
        verification_ids=[formal.verification_id],
        evidence_run_ids=[passports.run_id],
        correction_ids=corrections,
    )


def seed_synthetic(store):
    pointer = json.loads((ROOT / "docs/artifacts/stage-09/latest.json").read_bytes())
    folder = ROOT / pointer["artifacts"]
    w = CorrectionWorkspace.model_validate_json(
        (folder / "corrected_executable_policy.json").read_bytes()
    )
    parsed, _ = build("conflicting_notifications")
    if parsed.content.document_id != w.request.document_id:
        raise DocumentError(
            "synthetic_snapshot_incompatible", "Synthetic source version differs.", 409
        )

    def get(identity):
        if identity != parsed.content.document_id:
            raise DocumentError("document_not_found", "Synthetic source not found.", 404)
        return parsed

    documents = SimpleNamespace(get=get, document=parsed)
    # Portable frozen copies of actual prior synthetic executions; no private SQLite required.
    snapshots = ROOT / "data/fixtures/reporting"
    simulations = [
        SimulationResult.model_validate(row)
        for row in json.loads((snapshots / "synthetic-simulations.json").read_bytes())
    ]
    for simulation in simulations:
        SimulationStore(store, documents).save(simulation)
    runs = [
        EvidenceVerificationRun.model_validate(row)
        for row in json.loads((snapshots / "synthetic-evidence-runs.json").read_bytes())
    ]
    for run in runs:
        EvidenceStore(store, documents).save(run)
    formal = w.revalidation.original_verification
    VerificationStore(store, documents).save(formal)
    seed_workspace(store, w)
    requirements = []
    for candidate in parsed.content.requirements:
        requirements.append(
            SemanticRequirement(
                requirement_id=candidate.candidate_id,
                original_identifier=candidate.explicit_id,
                original_source_text=candidate.original_text,
                statement=candidate.original_text,
                category="functional",
                interpretation="explicit",
                actor=None,
                preconditions=[],
                expected_behavior=None,
                constraints=[],
                related_requirement_ids=[],
                uncertainty=[
                    "Заданный синтетический контракт для проверки отчетов "
                    "не результат живой модели."
                ],
                evidence=[
                    EvidenceReference(
                        cited_source_id=s.source_id, reference=s, cited_quote=s.quote, match="exact"
                    )
                    for s in candidate.sources
                ],
                extraction_method="fixture_replay",
            )
        )
    now = datetime.now(UTC)
    analysis = AnalysisResult(
        analysis_id="analysis_" + uuid.uuid4().hex,
        request=AnalysisRequest(document_id=parsed.content.document_id, mode="fixture"),
        status="partial",
        document_fingerprint=parsed.content.fingerprint,
        parser_version=parsed.content.parser_version,
        created_at=now,
        updated_at=now,
        requirements=requirements,
        findings=[w.finding],
        assessments=[
            RequirementQualityAssessment(
                requirement_id=r.requirement_id,
                criteria=[
                    CriterionAssessment(
                        criterion=c,
                        outcome="not_assessable",
                        reason=(
                            "Синтетическая запись для демонстрации структуры индивидуальной оценки."
                        ),
                    )
                    for c in QualityCriterion
                ],
            )
            for r in requirements
        ],
        execution_provenance=["synthetic_fixture", "hand_authored_contract_not_live_inference"],
        coverage=AnalysisCoverage(
            total_source_blocks=len(parsed.content.blocks),
            extraction_source_block_ids=[
                b.block_id for b in parsed.content.blocks if b.original_text.strip()
            ],
            partial_reasons=[
                (
                    "Синтетический демонстрационный контракт без живого выво"
                    "да и независимой семантической проверки."
                )
            ],
        ),
        limitations=[
            "Все оценки и согласования явно синтетические; Z3 и SimPy исполнялись реально."
        ],
    )
    store.save(analysis)
    return documents, ReportRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        analysis_id=analysis.analysis_id,
        verification_ids=[formal.verification_id],
        simulation_ids=[s.simulation_id for s in simulations],
        evidence_run_ids=[r.run_id for r in runs],
        correction_ids=[w.correction_id],
    )
