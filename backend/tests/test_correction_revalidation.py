"""Real Z3/SimPy integration and revised-source Evidence Passports; no inferred prose rules."""

import pytest
from app.corrections.fixtures import approve, fixture, mapped_model, mapped_scenario
from app.document_processing.common import DocumentError, stable_id
from app.schemas.corrections import RevalidationInput
from app.schemas.evidence import EvidenceVerificationRequest, FindingIntake
from app.schemas.formal import FormalRule
from app.schemas.intelligence import EvidenceCitation
from app.services.intelligence import ground
from app.verification.fixtures import build, constant, expression, var


def applied(tmp_path, case="numerical_contradiction"):
    parsed, service, w, context = fixture(tmp_path, case)
    w = approve(service, w)
    return parsed, service, service.apply(w.correction_id, w.sequence), context


def test_real_numeric_model_unsat_to_sat_is_still_semantically_partial(tmp_path):
    _, service, w, _ = applied(tmp_path)
    _, original = build("numeric_conflict")
    revised, mapping = mapped_model(w, original)
    w = service.revalidate(
        w.correction_id,
        RevalidationInput(
            expected_sequence=w.sequence,
            original_formal=original,
            revised_formal=revised,
            requirement_mapping=mapping,
        ),
    )
    result = w.revalidation
    # x>=10 AND x<=5 is impossible; replacing the upper bound by 10 admits x=10.
    assert result.comparison.formal_original_status == "unsat"
    assert result.comparison.formal_revised_status == "sat"
    assert result.original_verification.metrics.solver_queries > 0
    assert result.revised_verification.metrics.solver_queries > 0
    assert "formal_conflict_removed_in_supplied_model" in result.resolution
    assert w.status == "revalidation_partial" and result.semantic_status == "not_run"
    assert not result.complete_requirements_correctness


def test_real_new_numerical_conflict_is_a_failed_correction(tmp_path):
    _, service, w, _ = applied(tmp_path)
    _, original = build("numeric_conflict")
    data = original.rules[1].model_dump(mode="python", exclude={"rule_id"})
    data["consequence"] = original.rules[1].consequence.model_copy(
        update={"expression": expression("le", var("x"), constant(10))}
    )
    original.rules[1] = FormalRule.model_validate(data)
    revised, mapping = mapped_model(w, original, introduce_conflict=True)
    w = service.revalidate(
        w.correction_id,
        RevalidationInput(
            expected_sequence=w.sequence,
            original_formal=original,
            revised_formal=revised,
            requirement_mapping=mapping,
        ),
    )
    assert w.comparison.formal_original_status == "sat"
    assert w.comparison.formal_revised_status == "unsat"
    assert w.status == "revalidation_failed"
    assert "new_or_remaining_model_issue" in w.revalidation.resolution


def test_actual_simpy_same_events_remove_modeled_conflict(tmp_path):
    _, service, w, context = applied(tmp_path, "modeled_behavior")
    original = context["simulations"][0].scenario
    revised, mapping = mapped_model(w, original.rule_request)
    alternative = mapped_scenario(w, original, revised)
    w = service.revalidate(
        w.correction_id,
        RevalidationInput(
            expected_sequence=w.sequence,
            original_formal=original.rule_request,
            revised_formal=revised,
            requirement_mapping=mapping,
            original_scenario=original,
            revised_scenario=alternative,
        ),
    )
    comparison = w.revalidation.simulation
    assert comparison.original.scenario.events == comparison.alternative.scenario.events
    assert (
        comparison.original.scenario.initial_state == comparison.alternative.scenario.initial_state
    )
    assert comparison.original.metrics.observed_conflicts == 1
    assert comparison.alternative.metrics.observed_conflicts == 0
    assert comparison.first_divergence == 2
    assert comparison.alternative.status == "completed" and w.status == "revalidation_partial"
    assert not comparison.alternative_approved_by_bank


@pytest.mark.parametrize(
    "tamper",
    ["missing_mapping", "wrong_mapping", "wrong_version", "event_change", "assumption_change"],
)
def test_model_mapping_and_version_comparison_fail_closed(tmp_path, tamper):
    _, service, w, context = applied(tmp_path, "modeled_behavior")
    original = context["simulations"][0].scenario
    revised, mapping = mapped_model(w, original.rule_request)
    alternative = mapped_scenario(w, original, revised)
    if tamper == "missing_mapping":
        mapping = {}
    elif tamper == "wrong_mapping":
        mapping = {"unrelated_requirement": next(iter(mapping.values()))}
    elif tamper == "wrong_version":
        revised.document_fingerprint = "0" * 64
    elif tamper == "event_change":
        alternative.events = alternative.events[:-1]
    else:
        alternative.assumptions = []
    with pytest.raises(DocumentError):
        service.revalidate(
            w.correction_id,
            RevalidationInput(
                expected_sequence=w.sequence,
                original_formal=original.rule_request,
                revised_formal=revised,
                requirement_mapping=mapping,
                original_scenario=original,
                revised_scenario=alternative,
            ),
        )
    assert service.store.get(w.correction_id).revalidation is None


def test_revised_source_passport_is_linked_not_copied_from_old_source(tmp_path):
    original, service, w, _ = applied(tmp_path, "ambiguity")
    derived = w.derived_document.content
    refs = [c.sources[0] for c in derived.requirements]
    finding = w.finding.model_copy(deep=True)
    finding.finding_id = stable_id("finding", "synthetic-revised-uncertainty", derived.fingerprint)
    finding.requirement_ids = [c.candidate_id for c in derived.requirements]
    finding.evidence = ground(
        derived,
        [EvidenceCitation(source_id=r.source_id, quote=r.quote, match="exact") for r in refs],
    )
    request = EvidenceVerificationRequest(
        document_id=derived.document_id,
        document_fingerprint=derived.fingerprint,
        mode="fixture",
        provenance="synthetic_fixture",
        candidates=[FindingIntake(finding=finding)],
    )
    w = service.revalidate(
        w.correction_id, RevalidationInput(expected_sequence=w.sequence, revised_evidence=request)
    )
    assert len(w.revalidation.passport_ids) == 1
    passport = w.revalidation.evidence_run.passports[0]
    assert passport.document_fingerprint == derived.fingerprint
    assert w.revalidation.original_passport_id == w.passport.passport_id
    assert w.passport.document_fingerprint == original.content.fingerprint
    assert passport.decision.status == "verification_incomplete"


def test_no_live_revised_evidence_or_cross_document_evidence(tmp_path):
    _, service, w, _ = applied(tmp_path, "ambiguity")
    request = EvidenceVerificationRequest(
        document_id=w.request.document_id,
        document_fingerprint=w.request.document_fingerprint,
        mode="live",
        authorize_live=True,
        max_requests=1,
    )
    with pytest.raises(DocumentError) as exc:
        service.revalidate(
            w.correction_id,
            RevalidationInput(expected_sequence=w.sequence, revised_evidence=request),
        )
    assert exc.value.code == "semantic_live_forbidden"
