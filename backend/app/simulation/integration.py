"""Actual Stage 6 witness consumption; no invented event sequence or missing values."""

from app.document_processing.common import stable_id
from app.schemas.simulations import (
    ScenarioProvenance,
    SimulationScenario,
    SimulationState,
    SimulationVariable,
    SimulationWarning,
    WitnessScenario,
)
from app.simulation.evaluator import auto_assignments, decode, key
from app.simulation.fixtures import scheduled


def from_witness(verification, index=0, supplied_state=None):
    def unsupported(message):
        return WitnessScenario(
            status="unsupported",
            scenario=None,
            warnings=[SimulationWarning(code="unsupported_witness_mapping", message=message)],
        )

    if not 0 <= index < len(verification.conflicts):
        return unsupported("No confirmed conflict witness exists at this index.")
    witness = verification.conflicts[index]
    if witness.reachability_status != "sat" or witness.consequence_status != "unsat":
        return unsupported(
            "Witness does not carry confirmed reachability and incompatible outcomes."
        )
    rules = {r.rule_id: r for r in verification.rules}
    selected = set(witness.rule_ids)
    pending = list(selected)
    while pending:
        identity = pending.pop()
        if identity not in rules or identity in verification.coverage.skipped_rule_ids:
            return unsupported("Witness references unavailable or unadmitted formal rules.")
        for precedence in rules[identity].precedence:
            if precedence.higher_rule_id not in selected:
                selected.add(precedence.higher_rule_id)
                pending.append(precedence.higher_rule_id)
    if any(rules[r].scope != witness.scope or not auto_assignments(rules[r]) for r in selected):
        return unsupported(
            "Witness constraints lack a supported executable equality mapping or aligned scope."
        )
    state = supplied_state.model_copy(deep=True) if supplied_state else SimulationState()
    if witness.scope.card and not any(c.scope == witness.scope for c in state.cards):
        return unsupported(
            "Entity witness requires explicitly supplied compatible virtual entities."
        )
    for identity in sorted(selected):
        for definition in rules[identity].variables:
            variable_key = key(witness.scope, definition.name)
            assigned = witness.triggering_state.values.get(variable_key)
            if assigned:
                # Do not silently replace actual witness values with caller input.
                if variable_key in state.variables and decode(
                    definition, state.variables[variable_key].value
                ) != (decode(definition, assigned.value)):
                    return unsupported(
                        "Supplied initial state changes an actual witness assignment."
                    )
                value = assigned.value
            elif variable_key in state.variables:
                value = state.variables[variable_key].value
            elif definition.role == "outcome":
                value = None
            else:
                return unsupported(
                    "Witness leaves required input state unassigned; supply it explicitly."
                )
            try:
                decode(definition, value, allow_unknown=True)
            except ValueError:
                return unsupported("Supplied witness state violates a variable type or domain.")
            state.variables[variable_key] = SimulationVariable(
                definition=definition, scope=witness.scope, value=value
            )
    request = verification.request.model_copy(deep=True)
    request.rules = [rules[r].model_copy(deep=True) for r in sorted(selected)]
    request.candidate_rule_sets = []
    request.initial_constraints = [
        c for c in request.initial_constraints if c.scope == witness.scope
    ]
    scenario = SimulationScenario(
        label="Witness-initialized formal conflict reproduction",
        rule_request=request,
        verification_id=verification.verification_id,
        witness_index=index,
        initial_state=state,
        events=[scheduled("rule_check", witness.scope, 0, 0)],
        provenance=ScenarioProvenance(
            kind="witness_initialized",
            description="Z3 trigger injected initially; no banking event reachability claim.",
        ),
    )
    return WitnessScenario(status="witness_initialized", scenario=scenario, warnings=[])


def observed_trigger(result, verification, index=0):
    if result.scenario.provenance.kind == "witness_initialized" or not 0 <= index < len(
        verification.conflicts
    ):
        return False
    witness = verification.conflicts[index]
    for entry in result.timeline.entries:
        if entry.scheduled.event.scope != witness.scope:
            continue
        if not any(set(witness.rule_ids) <= set(c.rule_ids) for c in entry.conflicts):
            continue
        if all(
            variable_key in entry.evaluation_state
            and decode(
                result.final_state.variables[variable_key].definition,
                entry.evaluation_state[variable_key],
            )
            == decode(result.final_state.variables[variable_key].definition, value.value)
            for variable_key, value in witness.triggering_state.values.items()
        ):
            # Initial matching alone is insufficient: an actual declared event must change a pin.
            if any(
                p.origin == "event_adapter"
                and p.variable_key in witness.triggering_state.values
                and p.old_value != p.value
                for p in entry.proposals
            ):
                return True
    return False


def coordinator_context(result):
    return {
        "simulation_id": result.simulation_id,
        "status": result.status,
        "coverage": result.coverage.model_dump(mode="json"),
        "conflicts": [
            c.model_dump(mode="json") for e in result.timeline.entries for c in e.conflicts
        ],
        "warnings": [w.model_dump(mode="json") for w in result.warnings]
        + [w.model_dump(mode="json") for e in result.timeline.entries for w in e.warnings],
        "unsupported_rules": result.coverage.unsupported_rules,
        "reachability": result.reachability,
        "real_bank_behavior_claimed": False,
    }


def overlay_identity(result):
    return stable_id("simulation_overlay", result.input_identity, result.substantive_hash)
