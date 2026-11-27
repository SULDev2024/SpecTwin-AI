"""Immutable derived graph overlays and typed future workflow/simulation interfaces."""

from app.document_processing.common import stable_id
from app.schemas.formal import VerificationOverlay


def overlay(result, graph):
    associations = []
    if graph.metadata.document_id != result.request.document_id or (
        graph.metadata.document_fingerprint != result.document_fingerprint
    ):
        raise ValueError("Cross-document verification overlay")
    if result.request.graph_id and result.request.graph_id != graph.graph_id:
        raise ValueError("Verification overlay graph version mismatch")
    rules = {r.rule_id: r for r in result.rules}
    for conflict in result.conflicts:
        requirements = {rules[r].requirement_id for r in conflict.rule_ids}
        for node in graph.nodes:
            key = node.payload.get("requirement_id") or node.payload.get("candidate_id")
            affected = set(node.payload.get("requirement_ids", []))
            if key in requirements or (affected and affected & requirements):
                associations.append(
                    {
                        "node_id": node.node_id,
                        "relationship": "FORMAL_MODEL_RESULT_FOR",
                        "rule_ids": conflict.rule_ids,
                        "solver_status": conflict.consequence_status,
                        "formalization_qualification": result.formalization_qualification,
                        "qualification": conflict.qualification,
                        "covered_requirement_ids": sorted(requirements & affected)
                        if affected
                        else [key],
                        "unformalized_finding_requirement_ids": sorted(affected - requirements),
                        "original_finding_status_preserved": True,
                    }
                )
    # Even a SAT/unknown/unsupported run is associated without upgrading any finding status.
    if not associations:
        for node in graph.nodes:
            key = node.payload.get("requirement_id") or node.payload.get("candidate_id")
            if key in {r.requirement_id for r in result.rules}:
                associations.append(
                    {
                        "node_id": node.node_id,
                        "relationship": "FORMAL_MODEL_RESULT_FOR",
                        "solver_status": result.solver_status,
                        "formalization_qualification": result.formalization_qualification,
                        "qualification": "Result applies only to submitted formal rules.",
                    }
                )
    return VerificationOverlay(
        overlay_id=stable_id("overlay", graph.graph_id, result.verification_id, associations),
        graph_id=graph.graph_id,
        verification_id=result.verification_id,
        associations=associations,
    )


def coordinator_context(result):
    return {
        key: result.model_dump(mode="json")[key]
        for key in (
            "verification_id",
            "solver_status",
            "formal_status",
            "formalization_qualification",
            "rule_statuses",
            "conflicts",
            "core",
            "issues",
            "assumptions",
            "coverage",
            "limitations",
        )
    }


def simulation_contract(result):
    return {
        "version": "6.0.0",
        "verification_id": result.verification_id,
        "document_fingerprint": result.document_fingerprint,
        "rules": [r.model_dump(mode="json") for r in result.rules],
        "admitted_rule_ids": [
            r.rule_id for r in result.rules if r.rule_id not in result.coverage.skipped_rule_ids
        ],
        "initial_constraints": [
            c.model_dump(mode="json") for c in result.request.initial_constraints
        ],
        "conflict_witnesses": [c.model_dump(mode="json") for c in result.conflicts],
        "assumptions": result.assumptions,
        "limitations": result.limitations,
        "events": [],
        "event_semantics": "Not inferred; future simulation must supply them.",
        "simulation_executed": False,
    }
