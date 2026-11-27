"""Deterministic, domain-checked scenario generation and same-input policy comparison."""

import random
from time import perf_counter

from app.document_processing.common import DocumentError, stable_id
from app.schemas.simulations import ScenarioComparison
from app.simulation.evaluator import decode, key
from app.simulation.fixtures import reconfigure, scheduled
from app.storage.intelligence import canonical_hash


def boundaries(scenario, scope, variable, threshold, step=1):
    definition = scenario.initial_state.variables[key(scope, variable)].definition
    if (
        definition.type != "integer"
        or type(threshold) is not int
        or type(step) is not int
        or step <= 0
    ):
        raise ValueError(
            "Boundary generation requires an explicit integer quantum and integer variable"
        )
    results = []
    for offset in (-step, 0, step):
        value = threshold + offset
        try:
            decode(definition, value)
        except ValueError:
            continue  # Exclude invalid boundary candidates; never clamp them into the domain.
        event = scheduled(
            "state_update", scope, 0, 0, updates=[{"variable": variable, "value": value}]
        )
        provenance = scenario.provenance.model_copy(
            update={
                "kind": "rule_derived",
                "description": "Caller-selected boundary/quantum; domain-checked values.",
            }
        )
        results.append(
            reconfigure(scenario, label=f"Boundary {value}", events=[event], provenance=provenance)
        )
    return results


def rule_boundaries(scenario, rule_id, step=1, max_cases=30):
    from app.schemas.formal import Operator as O
    from app.simulation.evaluator import compute, context
    from app.verification.compiler import walk

    if not 1 <= max_cases <= 100:
        raise ValueError("Boundary case limit must be between 1 and 100")
    rule = next((r for r in scenario.rule_request.rules if r.rule_id == rule_id), None)
    if rule is None:
        raise ValueError("Unknown boundary source rule")
    results, seen = [], set()
    for node, _ in walk(rule.condition.expression):
        if node.op not in {O.lt, O.le, O.gt, O.ge} or node.args[0].op != O.var:
            continue
        variable = node.args[0].name
        definition = scenario.initial_state.variables[key(rule.scope, variable)].definition
        if definition.type != "integer" or definition.role != "input":
            continue
        threshold = compute(node.args[1], context(scenario.initial_state, rule.scope))
        if type(threshold) is not int or (variable, threshold) in seen:
            continue
        seen.add((variable, threshold))
        results.extend(boundaries(scenario, rule.scope, variable, threshold, step))
        if len(results) >= max_cases:
            return results[:max_cases]
    return results


def seeded_updates(scenario, scope, variable, values, count, seed):
    if (
        type(count) is not int
        or not 1 <= count <= 10000
        or type(seed) is not int
        or not 0 <= seed < 2**32
    ):
        raise ValueError("Invalid bounded seeded generation parameters")
    if not values or len(values) > 1000:
        raise ValueError("Provide a bounded nonempty candidate value set")
    definition = scenario.initial_state.variables[key(scope, variable)].definition
    for value in values:
        decode(definition, value)
    generator = random.Random(seed)
    events = [
        scheduled(
            "state_update",
            scope,
            i,
            i,
            updates=[{"variable": variable, "value": generator.choice(values)}],
        )
        for i in range(count)
    ]
    return reconfigure(
        scenario,
        events=events,
        seed=seed,
        provenance=scenario.provenance.model_copy(
            update={
                "kind": "seeded_synthetic",
                "description": "Seeded explicit state updates, not inferred banking events.",
            }
        ),
    )


def compare(original, alternative, execute, *, source_lineage=None):
    started = perf_counter()
    for attribute in (
        "initial_state",
        "events",
        "configuration",
        "seed",
        "time_representation",
        "timezone",
        "epoch",
    ):
        a, b = getattr(original, attribute), getattr(alternative, attribute)
        if a != b:
            raise DocumentError(
                "incompatible_comparison",
                "Comparison needs identical initial state, "
                "events, ordering, clock, seed and resource configuration.",
                409,
            )
    if (
        original.rule_request.document_id != alternative.rule_request.document_id
        or original.rule_request.document_fingerprint
        != alternative.rule_request.document_fingerprint
    ):
        if not source_lineage or source_lineage != (
            original.rule_request.document_id,
            original.rule_request.document_fingerprint,
            alternative.rule_request.document_id,
            alternative.rule_request.document_fingerprint,
        ):
            raise DocumentError(
                "incompatible_comparison", "Comparison source versions differ.", 409
            )
    if original.label == alternative.label:
        raise DocumentError(
            "incompatible_comparison", "Original and alternative labels must differ.", 409
        )
    left, right = execute(original), execute(alternative)

    def behavior(entry):
        if entry is None:
            return None
        return {
            "outcome": entry.outcome,
            "changes": [(c.variable_key, c.old_value, c.value) for c in entry.committed],
            "conflicts": [
                (c.variable_keys, [(p.variable_key, p.value) for p in c.proposals])
                for c in entry.conflicts
            ],
            "violations": [v.code for v in entry.violations],
            "transactions": [t.model_dump(mode="json") for t in entry.added_transactions],
            "notifications": [
                n.model_dump(mode="json", exclude={"rule_ids", "source_ids"})
                for n in entry.added_notifications
            ],
        }

    first, activations = None, {}
    for index in range(max(len(left.timeline.entries), len(right.timeline.entries))):
        a = left.timeline.entries[index] if index < len(left.timeline.entries) else None
        b = right.timeline.entries[index] if index < len(right.timeline.entries) else None
        active_a = [e.rule_id for e in a.evaluations if e.applicable] if a else []
        active_b = [e.rule_id for e in b.evaluations if e.applicable] if b else []
        if active_a != active_b:
            activations[str(index + 1)] = {"original": active_a, "alternative": active_b}
        if first is None and behavior(a) != behavior(b):
            first = index + 1
    if first is None and left.status != right.status:
        first = 0
    differences = {}
    for variable_key in sorted(set(left.final_state.variables) | set(right.final_state.variables)):
        a = left.final_state.variables.get(variable_key)
        b = right.final_state.variables.get(variable_key)
        if (a.value if a else None) != (b.value if b else None):
            differences[variable_key] = {
                "original": a.value if a else None,
                "alternative": b.value if b else None,
            }
    return ScenarioComparison(
        comparison_id=stable_id("comparison", left.simulation_id, right.simulation_id),
        original=left,
        alternative=right,
        first_divergence=first,
        state_differences=differences,
        comparison_seconds=perf_counter() - started,
        rule_activation_differences=activations,
        status="unsupported_comparison"
        if any(
            r.status
            in {
                "invalid_scenario",
                "insufficient_information",
                "unsupported_formalization",
                "execution_failed",
            }
            for r in (left, right)
        )
        else "compared",
    )


def content_matches(result):
    from app.simulation.engine import substantive

    if canonical_hash(substantive(result)) != result.substantive_hash:
        return False
    entries, metrics = result.timeline.entries, result.metrics
    if (
        metrics.executed_events != len(entries)
        or metrics.scheduled_events != len(result.scenario.events)
        or metrics.skipped_events != metrics.scheduled_events - metrics.executed_events
        or metrics.attempted_events < metrics.executed_events
        or metrics.observed_conflicts != sum(len(e.conflicts) for e in entries)
        or metrics.observed_violations != sum(len(e.violations) for e in entries)
    ):
        return False
    values = {k: v.value for k, v in result.scenario.initial_state.variables.items()}
    transactions = list(result.scenario.initial_state.transactions)
    notifications = list(result.scenario.initial_state.notifications)
    for sequence, entry in enumerate(entries, 1):
        if (
            entry.sequence != sequence
            or entry.virtual_time != entry.scheduled.at
            or ((entry.conflicts or entry.violations or entry.warnings) and entry.committed)
        ):
            return False
        for change in entry.committed:
            if change.variable_key not in values or values[change.variable_key] != change.old_value:
                return False
            values[change.variable_key] = change.value
        transactions.extend(entry.added_transactions)
        notifications.extend(entry.added_notifications)
    return (
        values == {k: v.value for k, v in result.final_state.variables.items()}
        and transactions == result.final_state.transactions
        and notifications == result.final_state.notifications
    )
