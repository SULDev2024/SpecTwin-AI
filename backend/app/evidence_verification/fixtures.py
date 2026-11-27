"""Labeled synthetic expected decisions; actual formal/behavioral evidence is executed."""

from app.document_processing.common import stable_id
from app.schemas.evidence import (
    AlternativeInterpretation,
    EvidenceClaim,
    EvidenceVerificationRequest,
    FindingIntake,
    SemanticSupportAssessment,
)
from app.schemas.intelligence import DefectFinding, EvidenceCitation, Recommendation
from app.services.intelligence import ground
from app.simulation.engine import run as simulate
from app.simulation.fixtures import build as banking_fixture
from app.verification.fixtures import build as formal_fixture
from app.verification.solver import verify

CASES = {
    "numerical_contradiction": "formally_inconsistent_under_unreviewed_assumptions",
    "compatible_bounds": "contradicted_by_available_evidence",
    "mandatory_boolean": "formally_inconsistent_under_unreviewed_assumptions",
    "exclusive_conditions": "contradicted_by_available_evidence",
    "explicit_exception": "contradicted_by_available_evidence",
    "ambiguous_precedence": "clarification_required",
    "different_scopes": "contradicted_by_available_evidence",
    "fabricated_source": "rejected_unsupported_claim",
    "incorrect_quote": "rejected_unsupported_claim",
    "unrelated_valid_evidence": "contradicted_by_available_evidence",
    "partial_support": "partially_supported_finding",
    "duplicate": "duplicate_finding",
    "ambiguity": "supported_finding",
    "missing_information": "supported_finding",
    "unsupported_business_impact": "partially_supported_finding",
    "unreviewed_formalization": "formally_inconsistent_under_unreviewed_assumptions",
    "modeled_behavior": "behaviorally_reproduced_in_a_modeled_scenario",
    "unrelated_simulation": "verification_incomplete",
    "outdated_verification": "verification_incomplete",
    "challenger_disagreement": "contradicted_by_available_evidence",
    "missing_semantic_inference": "verification_incomplete",
    "human_clarification": "clarification_required",
}


def build(case="numerical_contradiction"):
    if case not in CASES:
        raise ValueError("Unknown synthetic evidence fixture")
    formal_case = {
        "numerical_contradiction": "numeric_conflict",
        "compatible_bounds": "compatible_bounds",
        "mandatory_boolean": "boolean_conflict",
        "exclusive_conditions": "exclusive",
        "explicit_exception": "exception",
        "ambiguous_precedence": "ambiguous_precedence",
        "different_scopes": "different_scopes",
    }.get(case, "boolean_conflict")
    parsed, formal_request = formal_fixture(formal_case)
    context = dict(verifications=[], simulations=[])
    if case == "modeled_behavior":
        parsed, scenario = banking_fixture("conflicting_notifications")
        context["simulations"] = [simulate(scenario, parsed.content)]
    citations = [
        EvidenceCitation(source_id=r.sources[0].source_id, quote=r.sources[0].quote, match="exact")
        for r in parsed.content.requirements
    ]
    finding = DefectFinding(
        finding_id=stable_id("finding", "evidence-fixture", case),
        category="ambiguity"
        if case == "ambiguity"
        else "missing_information"
        if case == "missing_information"
        else "contradiction",
        criterion="consistency",
        requirement_ids=[r.candidate_id for r in parsed.content.requirements],
        severity="high",
        explanation="SYNTHETIC candidate: the supplied rules require incompatible outcomes.",
        impact="Potential implementation disagreement; no measured financial loss.",
        related_behavior="Synthetic rule interpretation; not official sample analysis.",
        evidence=ground(parsed.content, citations),
        recommendation=Recommendation(
            kind="clarification", text="Confirm the synthetic rule interpretation."
        ),
        verification_status="source_validated_semantics_unverified",
        provenance=["synthetic_fixture"],
    )
    claim = EvidenceClaim(
        claim_id=stable_id("claim", finding.finding_id, "primary"),
        kind="logical_conclusion",
        assertion="incompatible_mandatory_outcomes",
        text="The supplied mandatory formal outcomes are incompatible at a common trigger.",
        requirement_ids=finding.requirement_ids,
        source_ids=[e.cited_source_id for e in finding.evidence],
    )
    candidate = FindingIntake(finding=finding, claims=[claim])
    formal_cases = {
        "numerical_contradiction",
        "compatible_bounds",
        "mandatory_boolean",
        "exclusive_conditions",
        "explicit_exception",
        "ambiguous_precedence",
        "different_scopes",
        "unsupported_business_impact",
        "unreviewed_formalization",
        "outdated_verification",
    }
    if case in formal_cases:
        actual = verify(formal_request, parsed.content)
        if case == "outdated_verification":
            actual = actual.model_copy(update={"parser_version": "outdated"})
        context["verifications"] = [actual]
    else:
        claim.kind, claim.assertion = "semantic_interpretation", "general"
    if case == "modeled_behavior":
        claim.kind, claim.assertion = "simulated_outcome", "modeled_conflict"
    if case == "fabricated_source":
        finding.evidence[0].reference.source_id = "src_" + "0" * 32
    if case == "incorrect_quote":
        finding.evidence[0].cited_quote = "This quote never appeared in the source."
    if case in {
        "ambiguity",
        "missing_information",
        "unrelated_valid_evidence",
        "partial_support",
        "challenger_disagreement",
        "duplicate",
    }:
        claim.text = "SYNTHETIC semantic claim for independent fixture review."
        candidate.semantic_assessments = [
            SemanticSupportAssessment(
                claim_id=claim.claim_id,
                status="contradicted"
                if case in {"unrelated_valid_evidence", "challenger_disagreement"}
                else "partially_supported"
                if case == "partial_support"
                else "supported",
                rationale="Isolated supplied semantic fixture; not live AI accuracy evidence.",
                citations=citations,
            )
        ]
        candidate.assessment_provenance = "synthetic_fixture"
        candidate.author = "offline fixture author"
    if case == "unsupported_business_impact":
        candidate.claims.append(
            EvidenceClaim(
                claim_id=stable_id("claim", finding.finding_id, "impact"),
                kind="potential_business_impact",
                text="The modeled conflict causes financial losses.",
                source_ids=claim.source_ids,
                requirement_ids=claim.requirement_ids,
            )
        )
    if case in {"human_clarification", "ambiguous_precedence"}:
        candidate.alternatives = [
            AlternativeInterpretation(
                interpretation_id="supplied_alternative",
                claim_id=claim.claim_id,
                original_interpretation=claim.text,
                alternative_interpretation=(
                    "The original requirements may apply under different intended priority."
                ),
                supporting_source_ids=claim.source_ids,
                missing_information=["Intended business precedence"],
                required_clarification="Which explicit business priority is intended?",
                provenance="synthetic_fixture",
            )
        ]
    if case == "unrelated_simulation":
        other, scenario = banking_fixture("threshold")
        context["simulations"] = [simulate(scenario, other.content)]
    candidates = [candidate]
    if case == "duplicate":
        duplicate = candidate.model_copy(deep=True)
        duplicate.finding.finding_id = stable_id("finding", finding.finding_id, "duplicate")
        duplicate.claims[0].claim_id = stable_id("claim", duplicate.finding.finding_id)
        duplicate.semantic_assessments[0].claim_id = duplicate.claims[0].claim_id
        candidates.append(duplicate)
    request = EvidenceVerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        mode="fixture",
        provenance="synthetic_fixture",
        candidates=candidates,
        verification_ids=[v.verification_id for v in context["verifications"]],
        simulation_ids=[s.simulation_id for s in context["simulations"]],
    )
    return parsed, request, context
