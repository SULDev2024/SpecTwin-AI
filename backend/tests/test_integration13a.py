"""Focused offline integration tests; provider failures use isolated fake clients only."""

import pytest
from app.api.workbench import archived
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.integration.coverage import full_document_plan, merge_requirements
from app.integration.execution import ExecutionService
from app.integration.synthetic import run_synthetic
from app.schemas.integration import IntegrationRequest
from app.storage.corrections import CorrectionStore
from app.storage.documents import DocumentRepository
from app.storage.evidence import EvidenceStore
from app.storage.integration import IntegrationStore
from app.storage.intelligence import IntelligenceStore
from app.storage.investigations import InvestigationStore
from app.storage.reports import ReportStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore


@pytest.fixture
def system(tmp_path):
    settings = Settings(_env_file=None, app_env="test", gemini_api_key="")
    documents = DocumentRepository(tmp_path / "documents", settings.document_limits)
    intelligence = IntelligenceStore(tmp_path / "intelligence", settings.intelligence_limits)
    return settings, documents, intelligence


def test_real_full_synthetic_chain_and_qualified_status(system):
    settings, documents, intelligence = system
    run = run_synthetic(documents, intelligence, settings, formats=["json"])
    assert run.provenance == "synthetic_fixture" and run.live_requests == 0
    assert run.status == "partial" and not run.semantic_completeness_claimed
    assert len(run.phases) == 15 and not run.errors
    verification = VerificationStore(intelligence, documents).get(run.artifacts["verification"][0])
    assert verification.conflicts and verification.conflicts[0].consequence_status == "unsat"
    assert not any(r.provenance.human_reviewed for r in verification.rules)
    simulation = SimulationStore(intelligence, documents).get(run.artifacts["simulation"][0])
    assert (
        simulation.timeline.entries
        and simulation.reachability == "witness_initialized_not_event_sequence_reachable"
    )
    assert next(p.status for p in run.phases if p.name == "simulation") == "blocked"
    passport = EvidenceStore(intelligence, documents).get(run.artifacts["evidence"][0]).passports[0]
    assert passport.decision.dimensions["semantic_support"] == "not_run"
    assert any(c.method == "mathematical" and c.status == "supported" for c in passport.checks)
    assert any(c.method == "behavioral" and c.status == "supported" for c in passport.checks)
    workspace = CorrectionStore(intelligence).get(run.artifacts["corrections"][0])
    assert workspace.approval is None and workspace.revision is None
    report = ReportStore(intelligence.root / "reports").get(run.artifacts["report"][0])
    assert report.manifest.report_status == "generated"
    assert report.report.metadata.synthetic and report.report.summary.requirement_count == 2


@pytest.mark.parametrize(
    "mutation", ["human_review", "wrong_source", "wrong_statement", "inventory", "unsafe_operator"]
)
def test_automatic_formalization_rejects_untrusted_candidates(system, mutation):
    from app.integration.formalization import FormalizationService
    from app.services.gemini import GeminiService

    settings, documents, intelligence = system
    original = run_synthetic(documents, intelligence, settings, formats=["json"])
    analysis = intelligence.get(original.artifacts["analysis"][0])
    model = IntegrationStore(intelligence).get(
        original.artifacts["formalization"][0], "formalization"
    )

    def responses(stage, payload):
        rules = [
            r.model_dump(mode="json")
            for r in model.rules
            if r.requirement_id in {x["requirement_id"] for x in payload["requirements"]}
        ]
        if mutation == "human_review":
            rules[0]["provenance"]["human_reviewed"] = True
        elif mutation == "wrong_source":
            rules[0]["sources"][0]["source_id"] = "source_" + "0" * 32
        elif mutation == "wrong_statement":
            rules[0]["original_statement"] = "Invented unsupported business policy"
        elif mutation == "inventory":
            rules = []
        else:
            rules[0]["trigger"] = {"op": "__import__", "args": []}
        return {"rules": rules, "unsupported": [], "limitations": []}

    gemini = GeminiService(
        settings,
        intelligence,
        client_factory=lambda **kw: pytest.fail("provider constructed"),
        fixtures=responses,
    )
    result = FormalizationService(documents, intelligence, gemini).run(
        analysis, mode="fixture", batch_size=1
    )
    assert result.status == "partial" and not result.rules and not result.completed_batches
    assert result.rejected or result.limitations
    assert not intelligence.inspect_cache()


def test_formalization_resumes_only_unfinished_batches(system):
    from app.integration.formalization import FormalizationService
    from app.services.gemini import GeminiService

    settings, documents, intelligence = system
    original = run_synthetic(documents, intelligence, settings, formats=["json"])
    analysis = intelligence.get(original.artifacts["analysis"][0])
    model = IntegrationStore(intelligence).get(
        original.artifacts["formalization"][0], "formalization"
    )
    calls = []
    bad = True

    def responses(stage, payload):
        ids = {r["requirement_id"] for r in payload["requirements"]}
        calls.append(ids)
        rules = [r.model_dump(mode="json") for r in model.rules if r.requirement_id in ids]
        if bad and len(calls) == 2:
            return {"rules": [], "unsupported": [], "limitations": []}
        return {"rules": rules, "unsupported": [], "limitations": []}

    provider = GeminiService(
        settings,
        intelligence,
        client_factory=lambda **kw: pytest.fail("provider constructed"),
        fixtures=responses,
    )
    service = FormalizationService(documents, intelligence, provider)
    first = service.run(analysis, mode="fixture", batch_size=1)
    assert first.status == "partial" and len(first.completed_batches) == 1
    bad = False
    second = service.run(analysis, mode="fixture", batch_size=1)
    assert second.status == "completed" and len(second.rules) == 2
    assert len(calls) == 3 and calls[2] == calls[1]


@pytest.mark.parametrize("reason", ["unknown", "timeout"])
def test_solver_failure_keeps_supported_partial_artifacts(system, monkeypatch, reason):
    from app.schemas.formal import SolverStatus
    from app.verification.solver import Outcome, Runner

    monkeypatch.setattr(
        Runner,
        "query",
        lambda *args: Outcome(SolverStatus(reason), "SYNTHETIC injected solver outcome"),
    )
    settings, documents, intelligence = system
    run = run_synthetic(documents, intelligence, settings, formats=["json"])
    assert run.status == "partial" and run.artifacts["graph"] and run.artifacts["report"]
    assert next(p.status for p in run.phases if p.name == "verification") == "partial"
    result = VerificationStore(intelligence, documents).get(run.artifacts["verification"][0])
    assert result.solver_status == reason and not result.conflicts


def test_unsupported_witness_mapping_does_not_invent_events(system, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "app.integration.execution.from_witness", lambda result: SimpleNamespace(scenario=None)
    )
    settings, documents, intelligence = system
    run = run_synthetic(documents, intelligence, settings, formats=["json"])
    assert run.artifacts["verification"] and run.artifacts["report"]
    assert not run.artifacts.get("simulation")
    assert next(p.status for p in run.phases if p.name == "simulation") == "unsupported"


def test_missing_passport_does_not_destroy_graph_or_report(system):
    settings, documents, intelligence = system
    doc = documents.ingest(b"REQ-1: Keep synthetic data.", "synthetic.txt").document
    run = ExecutionService(documents, intelligence, settings).execute(
        IntegrationRequest(
            document_id=doc.content.document_id,
            evidence_run_ids=["evidence_" + "0" * 32],
            formats=["json"],
        )
    )
    assert run.status == "partial" and run.artifacts["graph"] and run.artifacts["report"]
    assert next(p.status for p in run.phases if p.name == "evidence") == "failed"
    assert not run.artifacts.get("corrections")


def test_document_only_and_cache_miss_are_not_clean_semantic_results(system):
    settings, documents, intelligence = system
    parsed = documents.ingest(b"REQ-1: Store a setting.", "synthetic.txt").document
    service = ExecutionService(documents, intelligence, settings)
    doc = service.execute(
        IntegrationRequest(document_id=parsed.content.document_id, formats=["json"])
    )
    assert doc.status == "partial"
    assert next(p.status for p in doc.phases if p.name == "semantic_extraction") == "skipped"
    cached = service.execute(
        IntegrationRequest(
            document_id=parsed.content.document_id, mode="cache_only", formats=["json"]
        )
    )
    assert cached.status == "partial" and cached.artifacts["report"]
    investigation = InvestigationStore(intelligence).get(
        cached.artifacts["investigation_consolidation"][0]
    )
    assert not investigation.analysis.requirements
    assert investigation.usage.live_attempts == 0
    assert next(p.status for p in cached.phases if p.name == "individual_assessment") == "blocked"


def test_resume_reuses_graph_and_report_without_inference(system):
    settings, documents, intelligence = system
    parsed = documents.ingest(b"REQ-1: Record a synthetic event.", "synthetic.txt").document
    service = ExecutionService(documents, intelligence, settings)
    request = IntegrationRequest(document_id=parsed.content.document_id, formats=["json"])
    first = service.execute(request)
    request.resume_id = first.execution_id
    second = service.execute(request)
    assert second.attempts == 2
    assert second.artifacts["graph"] == first.artifacts["graph"]
    assert second.artifacts["report"] == first.artifacts["report"]
    assert next(p.status for p in second.phases if p.name == "graph") == "cache_reused"
    request.formats = ["md"]
    with pytest.raises(DocumentError, match="Inputs or versions"):
        service.execute(request)


def test_foreign_formal_source_blocks_solver_and_preserves_report(system):
    settings, documents, intelligence = system
    from app.verification.fixtures import build

    other, model = build("boolean_conflict")
    parsed = documents.ingest(
        b"REQ-1: Store an unrelated synthetic event.", "synthetic.txt"
    ).document
    result = ExecutionService(documents, intelligence, settings).execute(
        IntegrationRequest(
            document_id=parsed.content.document_id, verification=model, formats=["json"]
        )
    )
    assert next(p.status for p in result.phases if p.name == "verification") == "blocked"
    assert not result.artifacts.get("verification") and result.artifacts["report"]


def test_report_failure_preserves_earlier_artifacts(system, monkeypatch):
    settings, documents, intelligence = system
    parsed = documents.ingest(b"REQ-1: Record a synthetic event.", "synthetic.txt").document
    from app.reporting.service import ReportService

    def failed(*args, **kwargs):
        raise RuntimeError("synthetic failure, no provider")

    monkeypatch.setattr(ReportService, "generate", failed)
    result = ExecutionService(documents, intelligence, settings).execute(
        IntegrationRequest(document_id=parsed.content.document_id, formats=["json"])
    )
    assert result.status == "failed" and result.artifacts["graph"]
    assert result.errors == [{"phase": "report", "code": "integration_phase_failed"}]
    assert IntegrationStore(intelligence).get(result.execution_id).artifacts["graph"]


def test_genuine_coverage_preflight_is_concrete_and_not_provider_usage():
    pilot = archived("pilot")
    settings = Settings(_env_file=None)
    plan = full_document_plan(pilot.document.content, settings, pilot.analysis)
    coverage = plan["coverage"]
    assert coverage["total_source_blocks"] == 124 and coverage["nonblank_source_blocks"] == 82
    assert (
        len(coverage["semantic_requirement_ids"])
        == len(coverage["individual_assessment_ids"])
        == 10
    )
    assert not coverage["consistency_completed"]
    concrete = [r for r in plan["requests"] if r["kind"] == "concrete"]
    targets = [s for r in concrete for s in r["target_source_ids"]]
    assert len(targets) == len(set(targets)) == 82
    assert all(
        r["response_schema_bytes"] > 0
        and r["approximate_input_tokens"] > 0
        and r["timeout_seconds"] > 0
        for r in concrete
    )
    assert not plan["effective_live_authorization"] and plan["actual_provider_attempts"] == 0
    assert plan["reuse"]["automatically_reusable_full_document_assessments"] == 0
    assert plan["minimum_viable_request_lower_bound"] == len(concrete) + 2


def test_canonical_merge_rejects_identity_conflicts():
    analysis = archived("pilot").analysis
    req = analysis.requirements[0]
    document = archived("pilot").document.content
    assert merge_requirements(document, [req, req]) == [req]
    changed = req.model_copy(update={"statement": req.statement + " changed"})
    with pytest.raises(ValueError, match="Conflicting semantic"):
        merge_requirements(document, [req, changed])


def test_live_flags_are_rejected_before_source_or_factory(system):
    settings, documents, intelligence = system
    with pytest.raises(DocumentError, match="zero provider"):
        ExecutionService(documents, intelligence, settings).execute(
            IntegrationRequest(document_id="doc_" + "0" * 32, authorize_live=True)
        )


def test_corrupt_manifest_fails_closed(system):
    settings, documents, intelligence = system
    parsed = documents.ingest(b"REQ-1: A synthetic event.", "synthetic.txt").document
    result = ExecutionService(documents, intelligence, settings).execute(
        IntegrationRequest(document_id=parsed.content.document_id, formats=["json"])
    )
    with intelligence.connection() as db:
        db.execute(
            "UPDATE integration_artifacts SET checksum=? WHERE id=?", ("bad", result.execution_id)
        )
    with pytest.raises(DocumentError, match="integrity"):
        IntegrationStore(intelligence).get(result.execution_id)
