"""Explicit event timestamp bindings; no timezone, epoch or clock conversion is inferred."""

from app.schemas.formal import FormalUnit, FormalVariable, VariableDomain
from app.schemas.simulations import SimulationVariable
from app.simulation.engine import run
from app.simulation.evaluator import compute, context, key
from app.simulation.fixtures import build
from app.simulation.validation import prepare
from app.verification.compiler import scope_key
from app.verification.fixtures import expression, var


def test_explicit_relative_timestamp_bindings_use_actual_event_values():
    parsed, scenario = build("delay")
    scope = scenario.initial_state.cards[0].scope
    for role in ("occurrence_time", "processing_time"):
        definition = FormalVariable(
            name=role,
            type="integer",
            role="input",
            unit=FormalUnit(kind="seconds", temporal_basis="elapsed"),
            domain=VariableDomain(minimum="0"),
        )
        for rule in scenario.rule_request.rules:
            rule.variables.append(definition)
        scenario.initial_state.variables[key(scope, role)] = SimulationVariable(
            definition=definition, scope=scope, value=0
        )
        scenario.banking_policy.bindings[role] = role
    result = run(scenario, parsed.content)
    assert result.status == "completed"
    assert result.final_state.variables[key(scope, "occurrence_time")].value == 1
    assert result.final_state.variables[key(scope, "processing_time")].value == 10
    duration = expression("sub", var("processing_time"), var("occurrence_time"))
    assert compute(duration, context(result.final_state, scope)) == 9
    compiler = prepare(scenario, parsed.content).admission.compiler
    assert compiler.compile(duration, scope_key(scope))[1] == "integer"
    scenario.time_representation = "absolute_seconds"
    scenario.epoch = "unix"
    assert run(scenario, parsed.content).status == "invalid_scenario"
