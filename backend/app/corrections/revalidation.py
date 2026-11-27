"""Revalidate explicit mapped artifacts only; prose never becomes executable rules."""

import uuid
from time import perf_counter

from app.corrections.engine import event, flow
from app.document_processing.common import DocumentError
from app.evidence_verification.engine import run as evidence_run
from app.schemas.corrections import CorrectionComparison, CorrectionStatus, RevalidationResult
from app.simulation.engine import run as simulate
from app.simulation.scenarios import compare
from app.verification.solver import verify


def revalidate(w, request, original_document):
    started = perf_counter()
    derived = w.derived_document.content
    comparison = CorrectionComparison(
        status="insufficient_information",
        limitations=[
            "Model evidence does not establish semantic correctness or business approval."
        ],
    )
    result = RevalidationResult(
        revalidation_id="revalidation_" + uuid.uuid4().hex,
        revision_id=w.revision.revision_id,
        original_passport_id=w.passport.passport_id,
        deterministic_status="passed",
        formal_status="insufficient_information",
        behavioral_status="insufficient_information",
        comparison=comparison,
        resolution=[
            "revision_applied",
            "deterministic_checks_passed",
            "semantic_revalidation_pending",
        ],
        limitations=[
            "Independent semantic revalidation has not run.",
            "Old Evidence Passport remains historical/stale for changed source identity.",
        ],
    )

    def mapped():
        candidates = {r.candidate_id: r for r in derived.requirements}
        required = (
            {r.requirement_id for r in request.revised_formal.rules}
            if request.revised_formal
            else set()
        )
        if not required <= set(request.requirement_mapping.values()):
            raise DocumentError(
                "missing_formal_mapping", "Revised rules require explicit lineage mapping.", 409
            )
        for old, new in request.requirement_mapping.items():
            if (
                old not in w.revision.requirements
                or new not in candidates
                or not candidates[new]
                .original_text.rstrip("\r\n")
                .endswith(w.revision.requirements[old].rstrip("\r\n"))
            ):
                raise DocumentError(
                    "invalid_formal_mapping", "Mapping does not match revised wording.", 409
                )

    def deterministic(w):
        if w.revision.parent_version != w.base_version or not w.approval:
            raise DocumentError("incompatible_revision", "Approved revision identity differs.", 409)
        event(
            w,
            "deterministic_checks_executed",
            "Approved overlay and derived source identity validated.",
        )

    def formal(w):
        if not request.original_formal or not request.revised_formal:
            event(
                w,
                "formal_revalidation_unavailable",
                "No paired explicit validated formalizations supplied.",
            )
            return
        mapped()
        changed = set(w.plan.changed_requirement_ids)
        if not changed & {r.requirement_id for r in request.original_formal.rules}:
            raise DocumentError("unrelated_formalization", "Model omits changed requirements.", 409)
        old_assumptions = {a for r in request.original_formal.rules for a in r.assumptions}
        added_assumptions = {
            a for r in request.revised_formal.rules for a in r.assumptions
        } - old_assumptions
        if not added_assumptions <= set(w.approval.assumptions):
            raise DocumentError(
                "unapproved_assumptions", "New assumptions require explicit review.", 409
            )
        synthetic = w.request.provenance == "synthetic_fixture"
        if any(
            (r.provenance.method == "synthetic") != synthetic
            for model in (request.original_formal, request.revised_formal)
            for r in model.rules
        ):
            raise DocumentError(
                "provenance_mismatch", "Formal model provenance differs from workspace.", 409
            )
        for supplied, document in (
            (request.original_formal, original_document),
            (request.revised_formal, derived),
        ):
            if (
                supplied.document_id != document.document_id
                or supplied.document_fingerprint != document.fingerprint
            ):
                raise DocumentError(
                    "stale_formalization", "Formalization belongs to another source version.", 409
                )
        before = perf_counter()
        result.original_verification = verify(request.original_formal, original_document)
        result.revised_verification = verify(request.revised_formal, derived)
        w.metrics.mathematical_seconds += perf_counter() - before
        a, b = result.original_verification, result.revised_verification
        comparison.formal_original_id, comparison.formal_revised_id = (
            a.verification_id,
            b.verification_id,
        )
        comparison.formal_original_status, comparison.formal_revised_status = (
            a.solver_status,
            b.solver_status,
        )
        result.formal_status = b.formal_status
        if b.solver_status == "unsat" or b.conflicts:
            result.resolution.append("new_or_remaining_model_issue")
        elif (
            b.solver_status == "sat"
            and len(b.rules) == len(request.revised_formal.rules)
            and (a.solver_status == "unsat" or a.conflicts)
        ):
            result.resolution.append("formal_conflict_removed_in_supplied_model")
        event(
            w,
            "formal_verification_executed",
            f"Original {a.solver_status}; revised {b.solver_status}; supplied model only.",
        )

    def behavioral(w):
        if not request.original_scenario or not request.revised_scenario:
            event(
                w,
                "behavioral_revalidation_unavailable",
                "Compatible paired scenarios were not supplied.",
            )
            return
        if not result.original_verification or not result.revised_verification:
            raise DocumentError(
                "missing_formalization", "Comparison requires paired mapped formalizations.", 409
            )
        if (
            request.original_scenario.rule_request != request.original_formal
            or request.revised_scenario.rule_request != request.revised_formal
        ):
            raise DocumentError(
                "scenario_rule_mismatch", "Scenario and reviewed rule requests differ.", 409
            )
        if request.original_scenario.assumptions != request.revised_scenario.assumptions:
            raise DocumentError(
                "incompatible_assumptions", "Comparison assumptions must match.", 409
            )

        def execute(scenario):
            old = scenario.rule_request.document_id == original_document.document_id
            return simulate(
                scenario,
                original_document if old else derived,
                verification=result.original_verification if old else result.revised_verification,
            )

        before = perf_counter()
        result.simulation = compare(
            request.original_scenario,
            request.revised_scenario,
            execute,
            source_lineage=(
                original_document.document_id,
                original_document.fingerprint,
                derived.document_id,
                derived.fingerprint,
            ),
        )
        w.metrics.simulation_seconds += perf_counter() - before
        comparison.simulation_comparison_id = result.simulation.comparison_id
        comparison.first_divergence = result.simulation.first_divergence
        result.behavioral_status = result.simulation.status
        if result.simulation.alternative.metrics.observed_conflicts:
            result.resolution.append("modeled_conflict_remains_or_introduced")
        elif (
            result.simulation.status == "compared"
            and result.simulation.alternative.status == "completed"
            and result.simulation.alternative.metrics.executed_events
            == len(request.revised_scenario.events)
            and result.simulation.original.metrics.observed_conflicts
        ):
            result.resolution.append("conflict_not_reproduced_in_supplied_revised_scenario")
        event(
            w,
            "simulation_comparison_executed",
            "Actual traces compared with identical state/events/clock/configuration.",
        )

    def passports(w):
        if not request.revised_evidence:
            event(
                w,
                "passport_update_pending",
                "No compatible revised-source finding supplied; original remains historical.",
            )
            return
        supplied = request.revised_evidence
        if (
            supplied.mode not in {"offline", "fixture"}
            or supplied.authorize_live
            or supplied.max_requests
        ):
            raise DocumentError(
                "semantic_live_forbidden", "Stage 9 cannot invoke semantic inference.", 403
            )
        if (
            supplied.document_id != derived.document_id
            or supplied.document_fingerprint != derived.fingerprint
            or supplied.analysis_id
            or supplied.graph_id
            or supplied.investigation_id
        ):
            raise DocumentError(
                "stale_passport_input", "Revised-source evidence identity differs.", 409
            )
        if (supplied.provenance == "synthetic_fixture") != (
            w.request.provenance == "synthetic_fixture"
        ):
            raise DocumentError("provenance_mismatch", "Revised passport provenance differs.", 409)
        result.evidence_run = evidence_run(
            supplied,
            derived,
            verifications=[result.revised_verification] if result.revised_verification else [],
            simulations=[result.simulation.alternative] if result.simulation else [],
        )
        result.passport_ids = [p.passport_id for p in result.evidence_run.passports]
        event(
            w,
            "passports_updated",
            "Actual revised-source Stage 8 execution; original passport linked, not overwritten.",
        )

    def adjudicate(w):
        failed = any(
            s in result.resolution
            for s in ("new_or_remaining_model_issue", "modeled_conflict_remains_or_introduced")
        )
        w.status = (
            CorrectionStatus.revalidation_failed
            if failed
            else CorrectionStatus.revalidation_partial
        )
        result.resolution.append(
            "new_issue_introduced_or_remaining" if failed else "resolution_incomplete"
        )
        comparison.status = (
            "compared_within_supplied_scope"
            if result.original_verification
            else "insufficient_information"
        )
        w.revalidation, w.comparison = result, comparison
        w.metrics.revalidation_seconds += perf_counter() - started
        event(
            w,
            "revalidation_completed" if failed else "revalidation_incomplete",
            "Semantic review pending; no generic resolved flag.",
        )

    flow(
        w,
        {
            "deterministic": deterministic,
            "formal": formal,
            "behavioral": behavioral,
            "passports": passports,
            "adjudicate": adjudicate,
        },
    )
