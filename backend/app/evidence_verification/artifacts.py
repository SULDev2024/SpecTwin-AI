"""Conservative consumption of actual versioned Z3/SimPy evidence, never stronger claims."""

import simpy
import z3
from app.document_processing.common import DocumentError
from app.document_processing.evidence import validate_reference
from app.knowledge_graph.engine import GraphEngine
from app.schemas.formal import FORMALIZATION_VERSION, LANGUAGE_VERSION
from app.schemas.simulations import VERSION as SIMULATION_VERSION
from app.simulation.engine import context_version, input_identity
from app.simulation.evaluator import decode
from app.simulation.scenarios import content_matches
from app.storage.intelligence import canonical_hash
from app.verification.compiler import scope_key
from app.verification.solver import verification_identity
from app.verification.validation import validate


def hashes(
    document,
    *,
    graph=None,
    analysis=None,
    investigation=None,
    verifications=(),
    simulations=(),
    diagnostics=(),
):
    values = {"document": document.model_dump(mode="json"), "diagnostics": list(diagnostics)}
    values.update(
        {
            k: v.model_dump(mode="json")
            for k, v in (("graph", graph), ("analysis", analysis), ("investigation", investigation))
            if v
        }
    )
    values.update({v.verification_id: v.model_dump(mode="json") for v in verifications})
    values.update({v.simulation_id: v.model_dump(mode="json") for v in simulations})
    return {k: canonical_hash(v) for k, v in values.items()}


def formal_valid(v, document, graph=None, analysis=None, investigation=None):
    try:
        type(v).model_validate(v.model_dump(mode="json"))
        request = v.request
        if (
            request.document_id != document.document_id
            or request.document_fingerprint != document.fingerprint
            or v.document_fingerprint != document.fingerprint
            or v.parser_version != document.parser_version
            or request.language_version != LANGUAGE_VERSION
            or request.formalization_version != FORMALIZATION_VERSION
            or v.solver_version != z3.get_version_string()
        ):
            return False
        if request.graph_id and (not graph or request.graph_id != graph.graph_id):
            return False
        if request.analysis_id and (not analysis or request.analysis_id != analysis.analysis_id):
            return False
        if request.investigation_id and (
            not investigation or request.investigation_id != investigation.investigation_id
        ):
            return False
        g = graph if request.graph_id else None
        a = analysis if request.analysis_id or request.investigation_id else None
        i = investigation if request.investigation_id else None
        version = dict(
            analysis=a.model_dump(mode="json") if a else None,
            investigation=i.model_dump(mode="json") if i else None,
            graph=g.graph_id if g else None,
        )
        if v.input_identity != verification_identity(request, document, version):
            return False
        admitted = validate(request, document, graph=g, analysis=a, investigation=i)
        if v.rules != request.rules or v.rule_statuses != admitted.statuses:
            return False
        ids = {r.rule_id for r in admitted.rules}
        known = {r.rule_id: r for r in admitted.rules}
        expected_assumptions = sorted(
            {a for r in request.rules for a in r.assumptions}
            | {a for c in request.initial_constraints for a in c.assumptions}
        )
        if v.assumptions != expected_assumptions:
            return False
        if v.formalization_qualification == "human_reviewed" and (
            not admitted.rules
            or v.assumptions
            or any(s != "human_reviewed" for s in admitted.statuses.values())
        ):
            return False
        for core in [c for c in [v.core, *(w.core for w in v.conflicts)] if c]:
            if (
                not set(core.rule_ids) <= ids
                or set(core.requirement_ids) != {known[r].requirement_id for r in core.rule_ids}
                or not set(core.tracked_ids) <= set(core.original_tracked_ids)
            ):
                return False
            for source in core.sources:
                validate_reference(document, source)
        if v.assignment and v.solver_status != "sat":
            return False
        for witness in v.conflicts:
            if any(
                known.get(r) is None
                or known[r].scope != witness.scope
                or known[r].modality != "mandatory"
                for r in witness.rule_ids
            ):
                return False
        for assignment in [
            a for a in [v.assignment, *(w.triggering_state for w in v.conflicts)] if a
        ]:
            if not admitted.compiler:
                return False
            for key, value in assignment.values.items():
                definition = admitted.compiler.variables.get((scope_key(value.scope), value.name))
                if (
                    not definition
                    or key != scope_key(value.scope) + ":" + value.name
                    or value.type != definition.type
                    or value.unit != definition.unit
                ):
                    return False
                decode(definition, value.value)
        if any(not set(w.rule_ids) <= ids or not set(w.core.rule_ids) <= ids for w in v.conflicts):
            return False
        if v.core and not set(v.core.rule_ids) <= ids:
            return False
        return all(set(c.rule_ids) <= ids for c in v.checks)
    except (ValueError, TypeError, DocumentError):
        return False


def formal_claim(claim, v):
    """Only a precisely linked incompatibility claim can receive a model conclusion."""
    if claim.kind != "logical_conclusion" or claim.assertion != "incompatible_mandatory_outcomes":
        return "not_applicable", "Mathematical contradiction check is not applicable to this claim."
    required = set(claim.requirement_ids)
    rules = [r for r in v.rules if r.requirement_id in required]
    if not required or {r.requirement_id for r in rules} != required:
        return "unavailable", "Actual formal artifact does not cover the claimed requirements."
    ids = {r.rule_id for r in rules}
    for witness in v.conflicts:
        if (
            set(witness.rule_ids) == ids
            and witness.reachability_status == "sat"
            and (witness.consequence_status == "unsat")
        ):
            return (
                "supported",
                "Confirmed reachable formal trigger with incompatible modeled outcomes.",
            )
    if v.solver_status == "unsat" and v.core and set(v.core.rule_ids) == ids:
        if not v.core.domain_constraints and not v.core.initial_constraints:
            return "supported", "Actual UNSAT core links exactly the claimed formal rules."
    if any(r.modality == "permitted" for r in rules):
        return (
            "not_applicable",
            "Permissions are not mandatory outcomes; normative conflict not established.",
        )
    if len({r.scope.model_dump_json() for r in rules}) > 1:
        return (
            "contradicted",
            "Exact formal scopes differ; claimed same-scope contradiction is not established.",
        )
    for check in v.checks:
        if (
            set(check.rule_ids) == ids
            and check.status == "unsat"
            and check.operation in {"overlap", "conflict_search"}
        ):
            return "contradicted", (
                (
                    "Effective conditions are "
                    "exclusive/unreachable under supplied exceptions/precedence."
                )
                if check.operation == "overlap"
                else "Actual conflict search found compatible outcomes in this rule set."
            )
    return (
        "incomplete",
        (
            "SAT alone, unsupported rules, UNKNOWN, timeout or "
            "absent matching checks cannot decide this claim."
        ),
    )


def simulation_valid(s, document, verifications, graph=None, analysis=None, investigation=None):
    try:
        scenario = s.scenario
        if (
            scenario.rule_request.document_id != document.document_id
            or scenario.rule_request.document_fingerprint != document.fingerprint
            or s.engine_version != SIMULATION_VERSION
            or scenario.engine_version != SIMULATION_VERSION
            or s.simpy_version != simpy.__version__
            or not content_matches(s)
        ):
            return False
        verification = next(
            (v for v in verifications if v.verification_id == scenario.verification_id), None
        )
        if scenario.verification_id and not verification:
            return False
        if verification:
            known = {r.rule_id: r for r in verification.rules}
            if any(
                r.rule_id not in known or r != known[r.rule_id] for r in scenario.rule_request.rules
            ):
                return False
        context = dict(
            graph=graph if scenario.rule_request.graph_id else None,
            analysis=analysis
            if scenario.rule_request.analysis_id or scenario.rule_request.investigation_id
            else None,
            investigation=investigation if scenario.rule_request.investigation_id else None,
            verification=verification,
        )
        versions = context_version(**context)
        return s.context_version == versions and s.input_identity == input_identity(
            scenario, document, versions
        )
    except (ValueError, TypeError, KeyError):
        return False


def behavioral_claim(claim, simulation):
    if claim.kind != "simulated_outcome" or claim.assertion != "modeled_conflict":
        return "not_applicable", "A behavioral conflict cannot establish this claim category."
    required = set(claim.requirement_ids)
    rules = {r.rule_id: r.requirement_id for r in simulation.scenario.rule_request.rules}
    for entry in simulation.timeline.entries:
        for conflict in entry.conflicts:
            if {rules.get(r) for r in conflict.rule_ids} == required and required:
                return "supported", (
                    "Actual modeled conflict; reachability="
                    + simulation.reachability
                    + "; provenance="
                    + simulation.scenario.provenance.kind
                    + "; not a bank incident."
                )
    return (
        "incomplete",
        (
            "No precisely linked recorded conflict; "
            "successful/partial execution is not exhaustive correctness."
        ),
    )


def graph_links(graph, document, finding):
    if graph is None:
        return [], []
    GraphEngine(graph, document)
    relevant = set(finding.requirement_ids)
    nodes = [
        n
        for n in graph.nodes
        if n.payload.get("finding_id") == finding.finding_id
        or n.payload.get("requirement_id", n.payload.get("candidate_id")) in relevant
        or any(s.source_id in {e.reference.source_id for e in finding.evidence} for s in n.sources)
    ]
    paths = [
        dict(
            finding_id=finding.finding_id,
            node_id=n.node_id,
            source_id=s.source_id,
            relationship="SOURCE_LINK",
            semantic_support_established=False,
        )
        for n in nodes
        for s in n.sources
    ]
    return [n.node_id for n in nodes], paths
