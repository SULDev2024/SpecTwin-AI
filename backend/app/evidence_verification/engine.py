"""Genuine bounded LangGraph verification; uncertainty is a result, not a defect vote."""

import uuid
from collections import Counter
from datetime import UTC, datetime
from time import perf_counter
from typing import TypedDict

from app.document_processing.common import DocumentError, normalize, stable_id
from app.evidence_verification.artifacts import (
    behavioral_claim,
    formal_claim,
    formal_valid,
    graph_links,
    hashes,
    simulation_valid,
)
from app.evidence_verification.semantic import review_batches
from app.schemas.evidence import (
    ChallengerAssessment,
    EvidenceCheckResult,
    EvidenceClaim,
    EvidenceCoverage,
    EvidenceItem,
    EvidencePassport,
    EvidenceSource,
    EvidenceVerificationMetrics,
    EvidenceVerificationRun,
    FindingIntake,
    HumanReviewRequirement,
    VerificationDecision,
    VerificationDisagreement,
    VerificationLimitation,
    VerificationProvenance,
)
from app.schemas.investigations import AgentFinding, Role
from app.services.investigation_challenger import challenge, validate_requirement
from app.storage.intelligence import canonical_hash
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context


class State(TypedDict):
    work: dict


def check(method, status, summary, claim_ids=(), source_ids=(), artifact_id=None):
    return EvidenceCheckResult(
        check_id=stable_id("evidence_check", method, status, summary, list(claim_ids), artifact_id),
        method=method,
        status=status,
        summary=summary,
        applicable_claim_ids=list(claim_ids),
        source_ids=list(source_ids),
        artifact_id=artifact_id,
    )


def intake_candidates(request, analysis=None, investigation=None):
    candidates = [c.model_copy(deep=True) for c in request.candidates]
    existing = (
        [c.finding for c in investigation.candidate_findings]
        if investigation
        else (analysis.findings if analysis else [])
    )
    if not candidates:
        candidates = [FindingIntake(finding=f.model_copy(deep=True)) for f in existing]
    if request.provenance == "existing_analysis":
        inventory = {f.finding_id: f for f in existing}
        if any(
            c.finding.finding_id not in inventory or c.finding != inventory[c.finding.finding_id]
            for c in candidates
        ):
            raise DocumentError(
                "candidate_mismatch",
                "Candidate differs from the original analysis/investigation.",
                409,
            )
    finding_ids, claim_ids = set(), set()
    for c in candidates:
        if c.finding.finding_id in finding_ids:
            raise DocumentError("duplicate_identifier", "Repeated finding identifier.", 400)
        finding_ids.add(c.finding.finding_id)
        if not c.claims:
            # A single existing structured assertion, not a natural-language decomposition.
            c.claims = [
                EvidenceClaim(
                    claim_id=stable_id("claim", c.finding.finding_id, c.finding.explanation),
                    kind="semantic_interpretation",
                    text=c.finding.explanation,
                    requirement_ids=c.finding.requirement_ids,
                    source_ids=[e.cited_source_id for e in c.finding.evidence],
                )
            ]
        for claim in c.claims:
            if claim.claim_id in claim_ids or not set(claim.requirement_ids) <= set(
                c.finding.requirement_ids
            ):
                raise DocumentError(
                    "invalid_claim", "Claim identifiers/affected requirements differ.", 400
                )
            claim_ids.add(claim.claim_id)
        if any(a.claim_id not in {c.claim_id for c in c.claims} for a in c.alternatives):
            raise DocumentError(
                "invalid_alternative", "Alternative references an unknown claim.", 400
            )
    return candidates


def adjudicate(candidate, checks, semantic, formal_results, duplicate_of, source_valid):
    statuses, dimensions = (
        {},
        dict(
            source_integrity="validated" if source_valid else "failed",
            semantic_support="not_run",
            formalization_quality="unavailable",
            mathematical_verification="not_run",
            behavioral_verification="not_run",
            human_approval="not_approved",
        ),
    )
    reasons, strengths = [], ["source_integrity_validated"] if source_valid else ["unsupported"]
    formal_quality = [
        v.formalization_qualification
        for v in formal_results
        if any(r.requirement_id in candidate.finding.requirement_ids for r in v.rules)
    ]
    for claim in candidate.claims:
        matching = [c for c in checks if claim.claim_id in c.applicable_claim_ids]
        math = [c.status for c in matching if c.method == "mathematical"]
        behavior = [c.status for c in matching if c.method == "behavioral"]
        review = semantic.get(claim.claim_id)
        if not source_valid:
            status = "rejected_unsupported_claim"
        elif claim.kind in {"assumption", "recommendation"}:
            status = "not_applicable"
        elif claim.kind == "documented_fact" and any(
            c.method == "literal_fact" and c.status == "supported" for c in matching
        ):
            status = "supported_finding"
        elif "supported" in math and "contradicted" in math:
            status = "clarification_required"
        elif "supported" in math:
            qualities = [
                v.formalization_qualification
                for v in formal_results
                if any(r.requirement_id in claim.requirement_ids for r in v.rules)
            ]
            formal_quality.extend(qualities)
            status = (
                "formally_inconsistent_under_reviewed_assumptions"
                if qualities and all(q == "human_reviewed" for q in qualities)
                else "formally_inconsistent_under_unreviewed_assumptions"
            )
        elif "contradicted" in math:
            status = "contradicted_by_available_evidence"
        elif "supported" in behavior:
            status = "behaviorally_reproduced_in_a_modeled_scenario"
        elif review and review.status == "supported":
            status = "supported_finding"
        elif review and review.status == "partially_supported":
            status = "partially_supported_finding"
        elif review and review.status == "contradicted":
            status = "contradicted_by_available_evidence"
        elif review and review.status == "ambiguous":
            status = "clarification_required"
        elif claim.kind == "potential_business_impact":
            status = "rejected_unsupported_claim"
        elif review and review.status in {"insufficient_evidence", "not_assessable"}:
            status = "insufficient_evidence"
        elif any(a.claim_id == claim.claim_id for a in candidate.alternatives):
            status = "clarification_required"
        else:
            status = "verification_incomplete"
        if review and (
            ("supported" in math or "supported" in behavior)
            and review.status in {"contradicted", "ambiguous"}
        ):
            status = "clarification_required"
        if (
            source_valid
            and status != "not_applicable"
            and any(
                a.claim_id == claim.claim_id and a.missing_information
                for a in candidate.alternatives
            )
        ):
            status = "clarification_required"
        statuses[claim.claim_id] = status
    active = [s for s in statuses.values() if s != "not_applicable"]
    positives = {
        "supported_finding",
        "formally_inconsistent_under_reviewed_assumptions",
        "formally_inconsistent_under_unreviewed_assumptions",
        "behaviorally_reproduced_in_a_modeled_scenario",
    }
    if not source_valid:
        final = "rejected_unsupported_claim"
    elif duplicate_of:
        final = "duplicate_finding"
    elif "clarification_required" in active:
        final = "clarification_required"
    elif active and all(s in positives for s in active):
        final = active[0] if len(set(active)) == 1 else "partially_supported_finding"
    elif any(s in positives or s == "partially_supported_finding" for s in active):
        final = "partially_supported_finding"
    elif not active:
        final = "not_applicable"
    elif "verification_incomplete" in active:
        final = "verification_incomplete"
    elif all(s == "contradicted_by_available_evidence" for s in active):
        final = "contradicted_by_available_evidence"
    elif "insufficient_evidence" in active:
        final = "insufficient_evidence"
    else:
        final = "rejected_unsupported_claim"
    if semantic:
        dimensions["semantic_support"] = ",".join(
            sorted({a.status.value for a in semantic.values()})
        )
        strengths.append("semantic_assessment_available")
    if formal_quality:
        dimensions["formalization_quality"] = ",".join(sorted(set(formal_quality)))
    for method, dimension in (
        ("mathematical", "mathematical_verification"),
        ("behavioral", "behavioral_verification"),
    ):
        values = {c.status for c in checks if c.method == method}
        dimensions[dimension] = ",".join(sorted(values)) if values else "not_run"
        if "supported" in values:
            strengths.append(
                "formally_established_within_model"
                if method == "mathematical"
                else "behaviorally_reproduced_within_scenario"
            )
    reasons.append("Per-claim decisions retained; no single method verifies unrelated claims.")
    if duplicate_of:
        reasons.append("Exact conservative finding identity duplicates " + duplicate_of)
    reasons.extend(
        c.summary for c in checks if c.status in {"failed", "contradicted", "incomplete"}
    )
    return VerificationDecision(
        status=final,
        reasons=reasons,
        claim_statuses=statuses,
        dimensions=dimensions,
        strength=strengths,
    )


def run(
    request,
    document,
    *,
    graph=None,
    analysis=None,
    investigation=None,
    verifications=(),
    simulations=(),
    diagnostics=(),
    gemini=None,
    live_enabled=False,
    persist=None,
):
    started = perf_counter()
    request = type(request).model_validate(request.model_dump(mode="json"))
    if (
        request.document_id != document.document_id
        or request.document_fingerprint != document.fingerprint
    ):
        raise DocumentError("stale_document", "Document identity/fingerprint differs.", 409)
    for key, value, identity_key in (
        (request.analysis_id, analysis, "analysis_id"),
        (request.investigation_id, investigation, "investigation_id"),
        (request.graph_id, graph, "graph_id"),
    ):
        if key and (value is None or getattr(value, identity_key) != key):
            raise DocumentError(
                "incompatible_context", ("Referenced context unavailable or differs."), 409
            )
    for value in (analysis, investigation):
        if value and (getattr(value, "document_fingerprint", None) != document.fingerprint):
            raise DocumentError(
                "incompatible_analysis", "Analysis/investigation source differs.", 409
            )
    context_hashes = hashes(
        document,
        graph=graph,
        analysis=analysis,
        investigation=investigation,
        verifications=verifications,
        simulations=simulations,
        diagnostics=diagnostics,
    )
    identity = stable_id("evidence_input", request.model_dump(mode="json"), context_hashes)
    run_id = "evidence_run_" + uuid.uuid4().hex
    work = dict(
        candidates=[],
        passports=[],
        events=[],
        valid={},
        checks={},
        assessments={},
        methods={},
        semantic_metrics=[],
        issues=list(diagnostics),
        valid_formal=[],
        valid_simulations=[],
        completed=[],
        result=None,
    )

    def event(node, status="completed"):
        work["events"].append(
            dict(
                sequence=len(work["events"]) + 1,
                node=node,
                status=status,
                at=datetime.now(UTC).isoformat(),
            )
        )

    def intake(state):
        work["candidates"] = intake_candidates(request, analysis, investigation)
        event("candidate_intake")
        return {"work": work}

    def source(state):
        requirement_ids = {r.candidate_id for r in document.requirements}
        requirement_blocks = {
            r.candidate_id: {s.block_id for s in r.sources} for r in document.requirements
        }
        if analysis:
            for requirement in analysis.requirements:
                validate_requirement(document, requirement)
                requirement_ids.add(requirement.requirement_id)
                requirement_blocks[requirement.requirement_id] = {
                    e.reference.block_id for e in requirement.evidence
                }
        for candidate in work["candidates"]:
            finding = candidate.finding
            outcome = challenge(
                document,
                AgentFinding(
                    finding=finding,
                    originating_roles=(Role.logic,),
                    shared_inference_ids=("deterministic_stage8_intake",),
                ),
                requirement_ids,
            )
            valid = outcome.valid
            evidence_blocks = {e.reference.block_id for e in finding.evidence}
            if any(
                not (requirement_blocks.get(r, set()) & evidence_blocks)
                for r in finding.requirement_ids
            ):
                valid = False
            allowed = {e.cited_source_id for e in finding.evidence} | {
                e.reference.source_id for e in finding.evidence
            }
            # Claim/alternative evidence stays within validated finding spans.
            if any(not set(c.source_ids) <= allowed for c in candidate.claims) or any(
                not set(a.supporting_source_ids + a.contradicting_source_ids) <= allowed
                for a in candidate.alternatives
            ):
                valid = False
            work["valid"][finding.finding_id] = valid
            work["checks"][finding.finding_id] = [
                check(
                    "source_integrity",
                    "passed" if valid else "failed",
                    outcome.reason
                    if valid
                    else (
                        "Invalid identity, quote, location, "
                        "requirement or claim evidence association."
                    ),
                    [c.claim_id for c in candidate.claims],
                    list(allowed),
                )
            ]
        event("source_integrity")
        return {"work": work}

    def artifacts(state):
        if graph:
            from app.knowledge_graph.engine import GraphEngine

            GraphEngine(graph, document)
        for identity in request.verification_ids:
            if not any(v.verification_id == identity for v in verifications):
                work["issues"].append("formal_artifact_unavailable:" + identity)
        for identity in request.simulation_ids:
            if not any(s.simulation_id == identity for s in simulations):
                work["issues"].append("simulation_artifact_unavailable:" + identity)
        for v in verifications:
            if v.verification_id in request.verification_ids and formal_valid(
                v, document, graph, analysis, investigation
            ):
                work["valid_formal"].append(v)
            else:
                work["issues"].append("incompatible_formal_artifact:" + v.verification_id)
        for s in simulations:
            if s.simulation_id in request.simulation_ids and simulation_valid(
                s, document, work["valid_formal"], graph, analysis, investigation
            ):
                work["valid_simulations"].append(s)
            else:
                work["issues"].append("incompatible_simulation_artifact:" + s.simulation_id)
        if graph:
            graph_links(graph, document, work["candidates"][0].finding) if work[
                "candidates"
            ] else None
        event("artifact_retrieval")
        return {"work": work}

    def semantic(state):
        eligible = [c for c in work["candidates"] if work["valid"][c.finding.finding_id]]
        a, m, metrics, issues = review_batches(
            document,
            eligible,
            request,
            gemini,
            run_id,
            live_enabled=live_enabled,
            deadline=started + request.max_wall_seconds,
        )
        work.update(assessments=a, methods=m, semantic_metrics=metrics)
        work["issues"].extend(issues)
        reviewed = sum(item.status != "not_run" for item in a.values())
        total = sum(len(c.claims) for c in eligible)
        event(
            "semantic_review",
            "not_run" if not reviewed else "partial" if reviewed < total else "completed",
        )
        return {"work": work}

    def skipped(state):
        event("semantic_review", "not_run")
        return {"work": work}

    def challenger(state):
        seen = {}
        work["duplicates"] = {}
        for c in work["candidates"]:
            finding = c.finding
            # Match Stage 3's conservative exact-content deduplication; no fuzzy merge.
            signature = canonical_hash(
                finding.model_dump(mode="json", exclude={"finding_id", "provenance"})
            )
            if signature in seen:
                work["duplicates"][finding.finding_id] = seen[signature]
            else:
                seen[signature] = finding.finding_id
            checks = work["checks"][finding.finding_id]
            checks.append(
                check(
                    "knowledge_graph",
                    "passed" if graph else "unavailable",
                    "Compatible source graph retained; relationships do not prove semantic support."
                    if graph
                    else "No knowledge graph was supplied.",
                    artifact_id=request.graph_id,
                )
            )
            for claim in c.claims:
                if claim.kind == "documented_fact":
                    supported = any(
                        normalize(claim.text) == normalize(e.reference.quote)
                        and (
                            e.cited_source_id in claim.source_ids
                            or e.reference.source_id in claim.source_ids
                        )
                        for e in finding.evidence
                    )
                    checks.append(
                        check(
                            "literal_fact",
                            "supported" if supported else "unavailable",
                            "Literal documented text match only; not a semantic interpretation.",
                            [claim.claim_id],
                        )
                    )
                review = work["assessments"].get(claim.claim_id)
                checks.append(
                    check(
                        "semantic",
                        review.status.value
                        if review
                        and review.status.value in {"supported", "contradicted", "ambiguous"}
                        else "incomplete"
                        if review
                        else "not_run",
                        review.rationale
                        if review
                        else "Independent semantic review unavailable/not run.",
                        [claim.claim_id],
                    )
                )
                for v in work["valid_formal"]:
                    status, summary = formal_claim(claim, v)
                    relevant = [r for r in v.rules if r.requirement_id in claim.requirement_ids]
                    if relevant:
                        checks.append(
                            check(
                                "scope_and_conditions",
                                "passed",
                                (
                                    "Exact formal scope metadata "
                                    "retained; overlap uses actual Stage 6 checks."
                                ),
                                [claim.claim_id],
                                artifact_id=v.verification_id,
                            )
                        )
                        checks.append(
                            check(
                                "exceptions_and_precedence",
                                "passed",
                                (
                                    "Only admitted explicit "
                                    "exceptions/precedence are used; no specificity inference."
                                ),
                                [claim.claim_id],
                                artifact_id=v.verification_id,
                            )
                        )
                    checks.append(
                        check(
                            "mathematical",
                            status,
                            summary,
                            [claim.claim_id],
                            artifact_id=v.verification_id,
                        )
                    )
                for s in work["valid_simulations"]:
                    status, summary = behavioral_claim(claim, s)
                    checks.append(
                        check(
                            "behavioral",
                            status,
                            summary,
                            [claim.claim_id],
                            artifact_id=s.simulation_id,
                        )
                    )
                if claim.kind == "potential_business_impact" and not review:
                    checks.append(
                        check(
                            "impact",
                            "unavailable",
                            (
                                "No independent support for claimed "
                                "business impact; no loss estimate inferred."
                            ),
                            [claim.claim_id],
                        )
                    )
            for issue in work["issues"]:
                checks.append(check("artifact_or_review_compatibility", "incomplete", issue))
            if not work["valid_formal"]:
                checks.append(
                    check(
                        "mathematical", "unavailable", "No compatible formal verification artifact."
                    )
                )
            if not work["valid_simulations"]:
                checks.append(
                    check("behavioral", "unavailable", "No compatible simulation artifact.")
                )
        event("challenger")
        return {"work": work}

    def decide(state):
        passport_seconds = perf_counter()
        for candidate in work["candidates"]:
            if perf_counter() - started > request.max_wall_seconds:
                work["issues"].append("verification_wall_budget_reached")
                break
            finding = candidate.finding
            checks = work["checks"][finding.finding_id]
            semantic = {
                c.claim_id: work["assessments"][c.claim_id]
                for c in candidate.claims
                if c.claim_id in work["assessments"]
            }
            decision = adjudicate(
                candidate,
                checks,
                semantic,
                work["valid_formal"],
                work["duplicates"].get(finding.finding_id),
                work["valid"][finding.finding_id],
            )
            objections = [
                c.summary for c in checks if c.status in {"failed", "contradicted", "incomplete"}
            ]
            disagreements = [
                VerificationDisagreement(
                    disagreement_id=stable_id(
                        "evidence_disagreement", finding.finding_id, c.check_id
                    ),
                    dimension=c.method,
                    original="candidate_assertion",
                    challenger=c.summary,
                    summary=(
                        "Original assertion and available "
                        "review differ; original provenance retained."
                    ),
                )
                for c in checks
                if c.status == "contradicted"
            ]
            for simulation in work["valid_simulations"]:
                for formal in work["valid_formal"]:
                    shared = (
                        set(finding.requirement_ids)
                        & {r.requirement_id for r in formal.rules}
                        & {r.requirement_id for r in simulation.scenario.rule_request.rules}
                    )
                    if not shared:
                        continue
                    left = [
                        r.model_dump(mode="json")
                        for r in formal.rules
                        if r.requirement_id in shared
                    ]
                    right = [
                        r.model_dump(mode="json")
                        for r in simulation.scenario.rule_request.rules
                        if r.requirement_id in shared
                    ]
                    if (
                        canonical_hash(left) != canonical_hash(right)
                        or simulation.scenario.assumptions
                    ):
                        disagreements.append(
                            VerificationDisagreement(
                                disagreement_id=stable_id(
                                    "evidence_disagreement",
                                    formal.verification_id,
                                    simulation.simulation_id,
                                    finding.finding_id,
                                ),
                                dimension="model_context",
                                original=formal.verification_id,
                                challenger=simulation.simulation_id,
                                summary=(
                                    "Rule definitions or additional scenario assumptions differ; "
                                    "evidence stays separate."
                                ),
                            )
                        )
            for cid, assessment in semantic.items():
                if assessment.status == "contradicted" and any(
                    ch.status == "supported"
                    and cid in ch.applicable_claim_ids
                    and ch.method in {"mathematical", "behavioral"}
                    for ch in checks
                ):
                    disagreements.append(
                        VerificationDisagreement(
                            disagreement_id=stable_id("evidence_disagreement", cid),
                            dimension="semantic_vs_model",
                            original="model_supported",
                            challenger="semantic_contradicted",
                            summary=(
                                "A model conclusion does not override contrary semantic evidence."
                            ),
                        )
                    )
            evidence = []
            for v in work["valid_formal"]:
                relevant = [
                    c.claim_id
                    for c in candidate.claims
                    if set(c.requirement_ids) & {r.requirement_id for r in v.rules}
                ]
                if relevant:
                    evidence.append(
                        EvidenceItem(
                            item_id=v.verification_id,
                            method="z3",
                            artifact_id=v.verification_id,
                            claim_ids=relevant,
                            summary=v.formal_status,
                            assumptions=v.assumptions,
                            details=dict(
                                solver_status=v.solver_status,
                                formalization_quality=v.formalization_qualification,
                                core=v.core.model_dump(mode="json") if v.core else None,
                                rule_context=[
                                    dict(
                                        rule_id=r.rule_id,
                                        requirement_id=r.requirement_id,
                                        scope=r.scope.model_dump(mode="json"),
                                        modality=r.modality,
                                        condition=r.condition.model_dump(mode="json"),
                                        exceptions=[
                                            e.model_dump(mode="json") for e in r.exceptions
                                        ],
                                        precedence=[
                                            p.model_dump(mode="json") for p in r.precedence
                                        ],
                                        uncertainty=r.uncertainty,
                                        provenance=r.provenance.model_dump(mode="json"),
                                    )
                                    for r in v.rules
                                    if r.requirement_id in finding.requirement_ids
                                ],
                                conflicts=[w.model_dump(mode="json") for w in v.conflicts],
                                checks=[c.model_dump(mode="json") for c in v.checks],
                                assignment=v.assignment.model_dump(mode="json")
                                if v.assignment
                                else None,
                                limitations=v.limitations,
                            ),
                        )
                    )
            for s in work["valid_simulations"]:
                relevant = [
                    c.claim_id
                    for c in candidate.claims
                    if set(c.requirement_ids)
                    & {r.requirement_id for r in s.scenario.rule_request.rules}
                ]
                if relevant:
                    evidence.append(
                        EvidenceItem(
                            item_id=s.simulation_id,
                            method="simpy",
                            artifact_id=s.simulation_id,
                            claim_ids=relevant,
                            summary=s.status,
                            assumptions=[a.text for a in s.scenario.assumptions],
                            details=dict(
                                reachability=s.reachability,
                                provenance=s.scenario.provenance.model_dump(mode="json"),
                                input_identity=s.input_identity,
                                scenario_id=s.scenario.scenario_id,
                                observed_conflicts=s.metrics.observed_conflicts,
                                executed_events=s.metrics.executed_events,
                                witness_index=s.scenario.witness_index,
                                limitations=s.limitations,
                            ),
                        )
                    )
            nodes, paths = graph_links(graph, document, finding)
            assumptions = sorted(
                {a for item in evidence for a in item.assumptions}
                | {a for c in candidate.claims for a in c.assumptions}
            )
            reviews = []
            if decision.status not in {
                "rejected_unsupported_claim",
                "duplicate_finding",
                "not_applicable",
            }:
                reviews = [
                    HumanReviewRequirement(
                        review_id=stable_id("human_review", finding.finding_id, identity),
                        finding_id=finding.finding_id,
                        requirement_ids=finding.requirement_ids,
                        source_ids=[e.reference.source_id for e in finding.evidence],
                        unresolved_question=(
                            "Confirm the source interpretation, scope, "
                            "exceptions and any business assumptions."
                        ),
                        alternatives=[a.alternative_interpretation for a in candidate.alternatives],
                        potential_consequences=finding.impact,
                        required_decision=(
                            "An authorized business reviewer must resolve "
                            "the stated uncertainty; no automatic approval."
                        ),
                        current_status=decision.status,
                    )
                ]
            method_set = {work["methods"][k] for k in semantic}
            method = (
                next(iter(method_set))
                if len(method_set) == 1
                else "mixed"
                if method_set
                else "not_run"
            )
            if method == "fixture_replay":
                method = "synthetic_fixture"
            passport = EvidencePassport(
                passport_id=stable_id("passport", finding.finding_id, identity),
                run_id=run_id,
                finding_id=finding.finding_id,
                document_id=document.document_id,
                document_fingerprint=document.fingerprint,
                analysis_id=request.analysis_id,
                investigation_id=request.investigation_id,
                graph_id=request.graph_id,
                finding=finding,
                claims=candidate.claims,
                sources=[
                    EvidenceSource(reference=e.reference, match=e.match, cited_quote=e.cited_quote)
                    for e in finding.evidence
                ],
                checks=checks,
                semantic_assessments=list(semantic.values()),
                evidence=evidence,
                alternatives=candidate.alternatives,
                disagreements=disagreements,
                challenger=ChallengerAssessment(
                    objections=objections,
                    duplicate_of=work["duplicates"].get(finding.finding_id),
                    summary=(
                        "Deterministic extension of Stage 4 source "
                        "challenger; no fabricated agent dialogue."
                    ),
                ),
                decision=decision,
                human_review=reviews,
                assumptions=assumptions,
                limitations=[
                    VerificationLimitation(
                        code="semantic_boundary",
                        message=(
                            "Sources/models do not prove the "
                            "correctness of natural-language interpretation."
                        ),
                    ),
                    VerificationLimitation(
                        code="approval_boundary",
                        message=(
                            "Human review attribution is a "
                            "declaration, not authenticated bank approval."
                        ),
                    ),
                ],
                provenance=VerificationProvenance(
                    mode=request.mode,
                    semantic_method=method,
                    original_finding_provenance=finding.provenance,
                    supplied_author=candidate.author or request.author,
                    independent_inference=method in {"live", "cache"},
                ),
                related_graph_nodes=nodes,
                evidence_paths=paths,
                severity_review=dict(
                    original_severity=finding.severity,
                    retained_severity=finding.severity,
                    rationale=(
                        "Retained proposal; evidence strength does "
                        "not raise severity. Business impact unmeasured."
                    ),
                    business_impact=finding.impact,
                    quantified_loss_established=False,
                    remediation_priority="requires_business_review",
                ),
                input_identity=identity,
            )
            work["passports"].append(passport)
            work["completed"].append(finding.finding_id)
        work["passport_seconds"] = perf_counter() - passport_seconds
        event("adjudication_and_passports")
        return {"work": work}

    def finalize(state):
        passports = work["passports"]
        missing = [
            c.finding.finding_id
            for c in work["candidates"]
            if c.finding.finding_id not in work["completed"]
        ]
        coverage = EvidenceCoverage(
            total_candidates=len(work["candidates"]),
            assessed_findings=len(passports),
            unprocessed_finding_ids=missing,
            source_valid_findings=sum(
                p.decision.dimensions["source_integrity"] == "validated" for p in passports
            ),
            semantic_reviewed_claims=sum(
                a.status != "not_run" for p in passports for a in p.semantic_assessments
            ),
            semantic_not_run_claims=sum(
                len(p.claims) - sum(a.status != "not_run" for a in p.semantic_assessments)
                for p in passports
            ),
            by_decision=dict(Counter(p.decision.status for p in passports)),
        )
        metrics = EvidenceVerificationMetrics(
            finding_count=len(passports),
            check_count=sum(len(p.checks) for p in passports),
            verification_seconds=perf_counter() - started,
            passport_seconds=work["passport_seconds"],
            semantic_requests=work["semantic_metrics"],
            actual_live_requests=sum(m["provenance"] == "live" for m in work["semantic_metrics"]),
        )
        event("finalize")
        work["result"] = EvidenceVerificationRun(
            run_id=run_id,
            request=request,
            input_identity=identity,
            context_hashes=context_hashes,
            status="resource_limit_reached"
            if missing
            else "insufficient_information"
            if not passports
            else "partial"
            if any(
                p.decision.status in {"verification_incomplete", "insufficient_evidence"}
                for p in passports
            )
            else "completed",
            passports=passports,
            events=work["events"],
            coverage=coverage,
            metrics=metrics,
            limitations=[
                (
                    "No exhaustive verification or measured "
                    "semantic accuracy; no bank-production claim."
                ),
                *work["issues"],
            ],
        )
        return {"work": work}

    def persistence(state):
        event("persist", "completed" if persist else "not_run")
        work["result"].events = work["events"]
        if persist:
            persist(work["result"])
        return {"work": work}

    workflow = StateGraph(State)
    for name, node in (
        ("intake", intake),
        ("source", source),
        ("artifacts", artifacts),
        ("semantic", semantic),
        ("skip_semantic", skipped),
        ("challenger", challenger),
        ("adjudicate", decide),
        ("finalize", finalize),
        ("persist", persistence),
    ):
        workflow.add_node(name, node)
    workflow.add_edge(START, "intake")
    workflow.add_edge("intake", "source")
    workflow.add_edge("source", "artifacts")
    workflow.add_conditional_edges(
        "artifacts", lambda state: "semantic" if any(work["valid"].values()) else "skip_semantic"
    )
    for name in ("semantic", "skip_semantic"):
        workflow.add_edge(name, "challenger")
    workflow.add_edge("challenger", "adjudicate")
    workflow.add_edge("adjudicate", "finalize")
    workflow.add_edge("finalize", "persist")
    workflow.add_edge("persist", END)
    with tracing_context(enabled=False):
        result = workflow.compile().invoke({"work": work}, {"recursion_limit": 20})
    return result["work"]["result"]
