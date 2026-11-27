"""Actual SimPy processes: stage event facts, propose, validate, resolve, atomically commit."""

import uuid
from time import perf_counter

import simpy
from app.document_processing.common import stable_id
from app.schemas.simulations import (
    VERSION,
    CommittedTransition,
    RuleEvaluation,
    SimulationConflict,
    SimulationCoverage,
    SimulationMetrics,
    SimulationResult,
    SimulationTimeline,
    SimulationViolation,
    SimulationWarning,
    StateSnapshot,
    TimelineEntry,
)
from app.schemas.simulations import (
    SimulationStatus as S,
)
from app.simulation.banking import adapt, notification_effects, proposal
from app.simulation.evaluator import (
    MissingValue,
    UnsupportedBehavior,
    compute,
    context,
    decode,
    encode,
    key,
)
from app.simulation.validation import prepare
from app.storage.intelligence import canonical_hash


def state_hash(state):
    return canonical_hash(
        {
            "values": {k: v.value for k, v in state.variables.items()},
            "transactions": len(state.transactions),
            "notifications": len(state.notifications),
        }
    )


def snapshot(state, sequence, at):
    return StateSnapshot(
        after_sequence=sequence,
        virtual_time=at,
        values={k: v.value for k, v in state.variables.items()},
        transaction_count=len(state.transactions),
        notification_count=len(state.notifications),
    )


def context_version(graph=None, analysis=None, investigation=None, verification=None):
    return {
        name: canonical_hash(value.model_dump(mode="json"))
        for name, value in (
            ("graph", graph),
            ("analysis", analysis),
            ("investigation", investigation),
            ("verification", verification),
        )
        if value is not None
    }


def input_identity(scenario, document, version=None):
    return stable_id(
        "simulation_input",
        scenario.model_dump(mode="json", exclude={"scenario_id"}),
        document.fingerprint,
        document.parser_version,
        VERSION,
        simpy.__version__,
        version or {},
    )


def substantive(result):
    return {
        "status": result.status,
        "state": result.final_state.model_dump(mode="json"),
        "timeline": result.timeline.model_dump(mode="json"),
        "coverage": result.coverage.model_dump(mode="json"),
        "warnings": [w.model_dump(mode="json") for w in result.warnings],
        "reachability": result.reachability,
    }


def run(scenario, document, *, graph=None, analysis=None, investigation=None, verification=None):
    started = perf_counter()
    scenario = scenario.model_copy(deep=True)
    scenario.scenario_id = stable_id(
        "scenario", scenario.model_dump(mode="json", exclude={"scenario_id"})
    )
    prepared = prepare(
        scenario,
        document,
        graph=graph,
        analysis=analysis,
        investigation=investigation,
        verification=verification,
    )
    state = scenario.initial_state.model_copy(deep=True)
    assignments = prepared.assignments
    rules = prepared.admission.rules if prepared.admission else []
    coverage = SimulationCoverage(
        total_rules=len(scenario.rule_request.rules),
        executable_rules=sorted(r.rule_id for r in rules if assignments.get(r.rule_id)),
        check_only_rules=sorted(r.rule_id for r in rules if not assignments.get(r.rule_id)),
        unsupported_rules=sorted(
            set(r.rule_id for r in scenario.rule_request.rules) - {r.rule_id for r in rules}
        ),
    )
    result = SimulationResult(
        simulation_id=stable_id("simulation", uuid.uuid4().hex),
        scenario=scenario,
        input_identity=input_identity(
            scenario, document, context_version(graph, analysis, investigation, verification)
        ),
        context_version=context_version(graph, analysis, investigation, verification),
        simpy_version=simpy.__version__,
        status=S(prepared.error_status) if prepared.error_status else S.completed,
        final_state=state,
        timeline=SimulationTimeline(entries=[], snapshots=[snapshot(state, 0, 0)]),
        metrics=SimulationMetrics(scheduled_events=len(scenario.events)),
        coverage=coverage,
        warnings=prepared.warnings,
        evidence=prepared.evidence,
        substantive_hash="",
    )
    if scenario.provenance.kind == "witness_initialized":
        result.reachability = "witness_initialized_not_event_sequence_reachable"
    bits, config = scenario.configuration.max_numeric_bits, scenario.configuration
    evaluated, activated = set(), set()
    timeline_bytes = 0
    base_bytes = len(scenario.model_dump_json().encode()) + 2 * len(
        state.model_dump_json().encode()
    )
    env = simpy.Environment(initial_time=0)

    def values(scope, working):
        return {k: v.value for k, v in working.variables.items() if v.scope == scope}

    def apply(working, proposals):
        for item in proposals:
            variable = working.variables[item.variable_key]
            raw = item.value
            validated = decode(variable.definition, raw, bits=bits)
            variable.value = encode(validated, variable.definition)

    def process(scheduled):
        nonlocal timeline_bytes
        result.metrics.attempted_events += 1
        before = state_hash(state)
        evaluation_state = {}
        proposals, committed, evaluations, conflicts, violations, warnings = [], [], [], [], [], []
        transactions, notifications = [], []
        outcome = "processed"
        # Copy only the variable records. History is append-only and never modified speculatively.
        working = state.model_copy(
            update={
                "variables": {
                    k: v.model_copy() if v.scope == scheduled.event.scope else v
                    for k, v in state.variables.items()
                }
            }
        )
        read = None
        active_rules = []
        try:
            adapted = adapt(scheduled, working, scenario.banking_policy)
            proposals.extend(adapted.proposals)
            apply(working, adapted.proposals)
            read = context(working, scheduled.event.scope, bits)
            evaluation_state = values(scheduled.event.scope, working)
            matching = {r.rule_id: r for r in rules if r.scope == scheduled.event.scope}
            if not matching:
                raise UnsupportedBehavior("No admitted rule matches the event's exact scope")
            active, visiting, reasons = {}, set(), {}

            def applicable(identity):
                if identity in active:
                    return active[identity]
                if identity in visiting or identity not in matching:
                    raise UnsupportedBehavior("Precedence scope/target cannot be aligned")
                visiting.add(identity)
                rule = matching[identity]
                answer = compute(rule.condition.expression, read, bits)
                reason = "condition_applicable" if answer else "condition_false"
                if answer:
                    answer = not any(
                        compute(e.condition.expression, read, bits) for e in rule.exceptions
                    )
                    if not answer:
                        reason = "suppressed_by_explicit_exception"
                if answer:
                    answer = not any(applicable(p.higher_rule_id) for p in rule.precedence)
                    if not answer:
                        reason = "suppressed_by_explicit_precedence"
                active[identity] = answer
                reasons[identity] = reason
                visiting.remove(identity)
                return answer

            decision_proposals = []
            evaluation_started = perf_counter()
            if not adapted.skip_rules:
                for identity, rule in sorted(matching.items()):
                    evaluated.add(identity)
                    enabled = applicable(identity)
                    mapping = assignments.get(identity, [])
                    if (
                        identity in prepared.mapping_events
                        and scheduled.event.type not in (prepared.mapping_events[identity])
                    ):
                        mapping = []
                    mode = (
                        "permission"
                        if rule.modality == "permitted"
                        else ("executable" if mapping else "check_only")
                    )
                    evaluations.append(
                        RuleEvaluation(
                            rule_id=identity,
                            applicable=enabled,
                            mode=mode,
                            reason=reasons[identity],
                        )
                    )
                    if not enabled:
                        continue
                    activated.add(identity)
                    if rule.modality == "permitted":
                        continue
                    active_rules.append(rule)
                    for assignment in mapping:
                        target = working.variables[key(rule.scope, assignment.variable)].definition
                        computed = compute(assignment.expression, read, bits)
                        try:
                            value = encode(computed, target)
                        except ValueError:
                            value = encode(computed)
                        decision_proposals.append(
                            proposal(
                                working,
                                rule.scope,
                                assignment.variable,
                                value,
                                "rule",
                                "Validated formal outcome or explicit transition mapping",
                                prepared.mapping_sources.get(
                                    identity, [r.source_id for r in rule.sources]
                                ),
                                identity,
                            )
                        )
            result.metrics.rule_evaluation_seconds += perf_counter() - evaluation_started
            proposals.extend(decision_proposals)

            def competing(items):
                grouped = {}
                for item in items:
                    definition = working.variables[item.variable_key].definition
                    try:
                        value = decode(definition, item.value, bits=bits)
                    except (ValueError, MissingValue) as exc:
                        violations.append(
                            SimulationViolation(
                                code="invalid_state_transition",
                                message=str(exc),
                                event_id=scheduled.event_id,
                                rule_id=item.rule_id,
                                proposal=item,
                                source_ids=item.source_ids,
                            )
                        )
                        continue
                    grouped.setdefault(item.variable_key, []).append((item, value))
                for variable_key, entries in grouped.items():
                    if any(value != entries[0][1] for _, value in entries[1:]):
                        items = [item for item, _ in entries]
                        conflicts.append(
                            SimulationConflict(
                                conflict_id=stable_id(
                                    "conflict",
                                    scheduled.event_id,
                                    variable_key,
                                    [p.model_dump(mode="json") for p in items],
                                ),
                                event_id=scheduled.event_id,
                                scope=scheduled.event.scope,
                                variable_keys=[variable_key],
                                rule_ids=sorted({p.rule_id for p in items if p.rule_id}),
                                proposals=items,
                                evaluation_state=evaluation_state,
                                source_ids=sorted({s for p in items for s in p.source_ids}),
                                verification_id=scenario.verification_id,
                            )
                        )
                return grouped

            groups = competing(decision_proposals)
            if not conflicts and not violations and not adapted.skip_rules:
                effect = notification_effects(
                    scheduled, working, decision_proposals, scenario.banking_policy
                )
                proposals.extend(effect.proposals)
                groups = competing(decision_proposals + effect.proposals)
                notifications = effect.notifications
            if not conflicts and not violations:
                action_changes = [entries[0][0] for entries in groups.values()]
                apply(working, action_changes)
                outcome_values = dict(read)
                for variable in working.variables.values():
                    if (
                        variable.scope == scheduled.event.scope
                        and variable.definition.role == "outcome"
                    ):
                        outcome_values[variable.definition.name] = decode(
                            variable.definition, variable.value, allow_unknown=True, bits=bits
                        )
                for rule in active_rules:
                    checked = compute(rule.consequence.expression, outcome_values, bits)
                    next(
                        e for e in evaluations if e.rule_id == rule.rule_id
                    ).consequence_satisfied = checked
                    if not checked:
                        violations.append(
                            SimulationViolation(
                                code="requirement_violation",
                                message="Active formal consequence is false for this outcome.",
                                event_id=scheduled.event_id,
                                rule_id=rule.rule_id,
                                source_ids=[r.source_id for r in rule.sources],
                            )
                        )
                if not violations:
                    for variable_key, variable in working.variables.items():
                        old = state.variables[variable_key].value
                        if old != variable.value:
                            related = [p for p in proposals if p.variable_key == variable_key]
                            committed.append(
                                CommittedTransition(
                                    variable_key=variable_key,
                                    old_value=old,
                                    value=variable.value,
                                    origins=sorted({p.origin for p in related}),
                                    rule_ids=sorted({p.rule_id for p in related if p.rule_id}),
                                )
                            )
                    transactions = adapted.transactions
                    outcome = adapted.outcome
            if conflicts:
                outcome = "unresolved_conflict_no_commit"
            elif violations:
                outcome = "invalid_or_violating_transition_no_commit"
        except (MissingValue, UnsupportedBehavior) as exc:
            warnings.append(
                SimulationWarning(
                    code="unsupported_or_missing_behavior",
                    message=str(exc),
                    event_id=scheduled.event_id,
                )
            )
            outcome = "unsupported_no_commit"
        except ValueError as exc:
            violations.append(
                SimulationViolation(
                    code="invalid_state_transition", message=str(exc), event_id=scheduled.event_id
                )
            )
            outcome = "invalid_transition_no_commit"
        if conflicts or violations or warnings:
            committed, transactions, notifications = [], [], []
        timeline_started = perf_counter()
        source_ids = sorted(
            {s for p in proposals for s in p.source_ids}
            | {r.source_id for rule in active_rules for r in rule.sources}
        )
        entry = TimelineEntry(
            event_id=scheduled.event_id,
            sequence=len(result.timeline.entries) + 1,
            virtual_time=int(env.now),
            scheduled=scheduled,
            state_before_hash=before,
            evaluation_state=evaluation_state,
            evaluations=evaluations,
            proposals=proposals,
            committed=committed,
            conflicts=conflicts,
            violations=violations,
            warnings=warnings,
            added_transactions=transactions,
            added_notifications=notifications,
            state_after_hash=before,
            source_ids=source_ids,
            outcome=outcome,
        )
        entry_bytes = len(entry.model_dump_json().encode())
        if timeline_bytes + entry_bytes > config.max_timeline_bytes or (
            base_bytes + 2 * (timeline_bytes + entry_bytes) > config.max_export_bytes
        ):
            result.status = S.resource
            result.warnings.append(
                SimulationWarning(
                    code="timeline_resource_limit",
                    message="Timeline/export budget reached; event was not committed.",
                    event_id=scheduled.event_id,
                )
            )
            return False
        if committed or transactions or notifications:
            for change in committed:
                state.variables[change.variable_key].value = change.value
            state.transactions.extend(transactions)
            state.notifications.extend(notifications)
        entry.state_after_hash = state_hash(state)
        result.timeline.entries.append(entry)
        timeline_bytes += entry_bytes
        result.metrics.timeline_seconds += perf_counter() - timeline_started
        result.metrics.executed_events += 1
        result.metrics.committed_transitions += len(committed)
        result.metrics.observed_conflicts += len(conflicts)
        result.metrics.observed_violations += len(violations)
        if conflicts or violations or warnings:
            result.metrics.unresolved_transitions += 1
            if conflicts:
                result.status = (
                    S.blocked if config.conflict_policy == "stop" else S.observed_conflicts
                )
            else:
                result.status = S.partial
        if len(result.timeline.entries) % config.snapshot_interval == 0:
            result.timeline.snapshots.append(snapshot(state, entry.sequence, int(env.now)))
        return not ((conflicts or violations or warnings) and config.conflict_policy == "stop")

    def driver():
        ordered = sorted(
            enumerate(scenario.events),
            key=lambda pair: (
                pair[1].at,
                pair[1].priority if config.ordering == "explicit_priority" else 0,
                pair[0],
            ),
        )
        for _, scheduled in ordered:
            if (
                result.metrics.executed_events >= config.max_events
                or scheduled.at > config.max_virtual_time
                or perf_counter() - started >= config.max_wall_seconds
            ):
                result.status = S.resource
                result.warnings.append(
                    SimulationWarning(
                        code="execution_resource_limit",
                        message="Event count, virtual time or measured wall-clock budget reached.",
                    )
                )
                return
            yield env.timeout(scheduled.at - env.now)
            if not process(scheduled):
                return

    if not prepared.error_status:
        if not scenario.events:
            result.status = S.insufficient
            result.warnings.append(
                SimulationWarning(code="no_events", message="No events were scheduled.")
            )
        elif base_bytes > config.max_export_bytes:
            result.status = S.resource
            result.warnings.append(
                SimulationWarning(
                    code="initial_export_limit",
                    message="Initial scenario/state exceeds the configured export budget.",
                )
            )
        else:
            env.process(driver())
            try:
                env.run()
            except (ArithmeticError, RuntimeError):
                result.status = S.failed
                result.warnings.append(
                    SimulationWarning(
                        code="execution_failed",
                        message="Execution failed safely; recorded partial state is preserved.",
                    )
                )
    result.metrics.virtual_duration = int(env.now)
    result.metrics.skipped_events = len(scenario.events) - result.metrics.executed_events
    coverage.evaluated_rules, coverage.activated_rules = sorted(evaluated), sorted(activated)
    if result.status == S.completed and coverage.unsupported_rules:
        result.status = S.partial
    if result.status == S.completed:
        coverage.completed_scenarios, coverage.incomplete_scenarios = 1, 0
    if result.timeline.entries and result.timeline.snapshots[-1].after_sequence != len(
        result.timeline.entries
    ):
        result.timeline.snapshots.append(
            snapshot(state, len(result.timeline.entries), int(env.now))
        )
    result.metrics.wall_seconds = perf_counter() - started
    if verification is not None and scenario.witness_index is not None:
        from app.simulation.integration import observed_trigger

        if observed_trigger(result, verification, scenario.witness_index):
            result.reachability = "trigger_observed_during_execution"
    result.substantive_hash = canonical_hash(substantive(result))
    if graph:
        result.graph_overlay = {
            "version": VERSION,
            "graph_id": graph.graph_id,
            "simulation_id": result.simulation_id,
            "relationship": "MODELED_SIMULATION_FOR",
            "requirement_ids": sorted({r.requirement_id for r in rules}),
            "rule_ids": sorted(r.rule_id for r in rules),
            "verification_id": scenario.verification_id,
            "provenance": scenario.provenance.model_dump(mode="json"),
            "real_world_defect_proven": False,
            "node_ids": [
                n.node_id
                for n in graph.nodes
                if (n.payload.get("requirement_id") or n.payload.get("candidate_id"))
                in {r.requirement_id for r in rules}
                or set(n.payload.get("requirement_ids", [])) & {r.requirement_id for r in rules}
            ],
            "source_ids": sorted(prepared.evidence),
            "assumptions": [a.model_dump(mode="json") for a in scenario.assumptions],
            "witness_index": scenario.witness_index,
        }
    return result
