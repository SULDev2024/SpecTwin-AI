"""Model trust boundaries and real witness trace qualifications."""

import pytest
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.evidence_verification.engine import run
from app.evidence_verification.fixtures import build
from app.schemas.evidence import SemanticSupportAssessment
from app.schemas.simulations import ScenarioProvenance
from app.simulation.engine import run as simulate
from app.simulation.evaluator import key
from app.simulation.fixtures import scheduled
from app.simulation.integration import from_witness
from app.storage.documents import DocumentRepository
from app.storage.evidence import EvidenceStore
from app.storage.intelligence import IntelligenceStore
from app.verification.fixtures import build as formal_fixture
from app.verification.solver import verify


@pytest.mark.parametrize("observed", [False, True])
def test_actual_witness_initialization_and_staged_trigger_qualification(observed):
    p, q, c = build("mandatory_boolean")
    actual = c["verifications"][0]
    converted = from_witness(actual)
    scenario = converted.scenario
    if observed:
        scope = scenario.rule_request.rules[0].scope
        scenario.initial_state.variables[key(scope, "eligible")].value = False
        scenario.events = [
            scheduled("state_update", scope, 1, 0, updates=[dict(variable="eligible", value=True)])
        ]
        scenario.provenance = ScenarioProvenance(
            kind="human_authored",
            description="Explicit synthetic staged trigger; not a natural bank path.",
        )
    trace = simulate(scenario, p.content, verification=actual)
    q.simulation_ids = [trace.simulation_id]
    q.candidates[0].claims[0].kind = "simulated_outcome"
    q.candidates[0].claims[0].assertion = "modeled_conflict"
    result = run(q, p.content, verifications=[actual], simulations=[trace])
    passport = result.passports[0]
    assert passport.decision.status == "behaviorally_reproduced_in_a_modeled_scenario"
    evidence = next(e for e in passport.evidence if e.method == "simpy")
    assert evidence.details["reachability"] == (
        "trigger_observed_during_execution"
        if observed
        else "witness_initialized_not_event_sequence_reachable"
    )
    assert not trace.final_state.transactions


def test_semantic_and_model_disagreement_requires_clarification():
    p, q, c = build("mandatory_boolean")
    candidate = q.candidates[0]
    e = candidate.finding.evidence[0]
    candidate.semantic_assessments = [
        SemanticSupportAssessment(
            claim_id=candidate.claims[0].claim_id,
            status="contradicted",
            rationale="Supplied isolated fixture review disputes this interpretation.",
            citations=[dict(source_id=e.cited_source_id, quote=e.cited_quote, match=e.match)],
        )
    ]
    candidate.assessment_provenance, candidate.author = "synthetic_fixture", "test author"
    passport = run(q, p.content, **c).passports[0]
    assert passport.decision.status == "clarification_required"
    assert any(d.dimension == "semantic_vs_model" for d in passport.disagreements)
    assert passport.finding.verification_status == "source_validated_semantics_unverified"


@pytest.mark.parametrize("status", ["unknown", "timeout", "not_run"])
def test_unestablished_solver_results_do_not_become_verification(status):
    from app.evidence_verification.artifacts import formal_claim

    p, q, c = build("mandatory_boolean")
    actual = c["verifications"][0].model_copy(deep=True)
    actual.solver_status = status
    actual.conflicts, actual.checks, actual.core = [], [], None
    assert formal_claim(q.candidates[0].claims[0], actual)[0] == "incomplete"


def test_successful_scenario_does_not_disprove_all_behavioral_claims():
    from app.evidence_verification.artifacts import behavioral_claim
    from app.simulation.fixtures import build as bank

    p, scenario = bank("threshold")
    trace = simulate(scenario, p.content)
    _, q, _ = build("modeled_behavior")
    assert behavioral_claim(q.candidates[0].claims[0], trace)[0] == "incomplete"


def test_real_wall_budget_has_truthful_unprocessed_inventory():
    p, q, c = build("duplicate")
    q.max_wall_seconds = 0.000000001
    result = run(q, p.content, **c)
    assert result.status == "resource_limit_reached"
    assert result.coverage.unprocessed_finding_ids
    assert result.coverage.assessed_findings == 0


def test_source_original_bytes_are_checked(tmp_path):
    config = Settings(_env_file=None, gemini_api_key="")
    documents = DocumentRepository(tmp_path / "documents")
    parsed = documents.ingest(b"# Source\n\nREQ-1: original bytes.\n", "source.md").document
    from app.schemas.evidence import EvidenceVerificationRequest

    request = EvidenceVerificationRequest(
        document_id=parsed.content.document_id, document_fingerprint=parsed.content.fingerprint
    )
    store = EvidenceStore(IntelligenceStore(tmp_path / "ai", config.intelligence_limits), documents)
    assert store.run(request).status == "insufficient_information"
    (documents.root / parsed.content.document_id / "original.md").write_bytes(b"changed bytes")
    with pytest.raises(DocumentError) as exc:
        store.run(request)
    assert exc.value.code == "source_bytes_mismatch"


def test_unrelated_model_is_not_claim_support():
    p, q, c = build("mandatory_boolean")
    other, f = formal_fixture("generated", size=3)
    wrong = verify(f, other.content)
    q.verification_ids = [wrong.verification_id]
    passport = run(q, p.content, verifications=[wrong]).passports[0]
    assert passport.decision.status == "verification_incomplete"
    assert not passport.evidence
    assert any("incompatible_formal" in check.summary for check in passport.checks)
