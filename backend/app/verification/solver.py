"""Bounded genuine Z3 execution, tracked cores and independently checked witnesses."""

import uuid
from dataclasses import dataclass
from itertools import combinations
from time import perf_counter

import z3
from app.document_processing.common import stable_id
from app.knowledge_graph.engine import GraphEngine
from app.schemas.formal import (
    AssignedValue,
    ConflictWitness,
    FormalCheck,
    SatisfyingAssignment,
    UnsatisfiableCore,
    VerificationCoverage,
    VerificationMetrics,
    VerificationResult,
)
from app.schemas.formal import (
    FormalizationStatus as F,
)
from app.schemas.formal import (
    SolverStatus as S,
)
from app.schemas.formal import (
    VariableType as T,
)
from app.verification.compiler import scope_key
from app.verification.validation import validate


@dataclass
class Entry:
    expression: object
    kind: str
    scope: str
    rule_id: str | None = None
    sources: tuple = ()


@dataclass
class Outcome:
    status: S
    reason: str | None = None
    model: object = None
    core_ids: tuple = ()


def rule_sources(rule):
    sources = list(rule.sources)
    for item in [*rule.exceptions, *rule.precedence]:
        sources.extend(item.sources)
    return tuple({r.source_id: r for r in sources}.values())


def classify_unknown(reason):
    return S.timeout if "timeout" in reason.lower() else S.unknown


class Runner:
    def __init__(self, compiler, configuration, metrics, started):
        self.compiler, self.config, self.metrics = compiler, configuration, metrics
        self.deadline = started + configuration.total_timeout_ms / 1000

    def query(self, entries):
        if len(entries) > self.config.max_constraints:
            self.metrics.query_budget_exhausted = True
            return Outcome(S.not_run, "tracked_constraint_budget_exhausted")
        remaining = int((self.deadline - perf_counter()) * 1000)
        if remaining <= 0:
            self.metrics.query_budget_exhausted = True
            return Outcome(S.timeout, "verification_wall_budget_exhausted")
        if self.metrics.solver_queries >= self.config.max_queries:
            self.metrics.query_budget_exhausted = True
            return Outcome(S.not_run, "solver_query_budget_exhausted")
        solver = z3.Solver(ctx=self.compiler.context)
        solver.set(
            timeout=max(1, min(remaining, self.config.timeout_ms)),
            rlimit=self.config.resource_limit,
            random_seed=0,
        )
        tags = {}
        for label, entry in entries.items():
            name = stable_id("track", label)
            tags[name] = label
            solver.assert_and_track(entry.expression, z3.Bool(name, ctx=self.compiler.context))
        remaining = int((self.deadline - perf_counter()) * 1000)
        if remaining <= 0:
            self.metrics.query_budget_exhausted = True
            return Outcome(S.timeout, "verification_wall_budget_exhausted")
        solver.set(timeout=max(1, min(remaining, self.config.timeout_ms)))
        started = perf_counter()
        status = solver.check()
        self.metrics.solver_seconds += perf_counter() - started
        self.metrics.solver_queries += 1
        if status == z3.sat:
            return Outcome(S.sat, model=solver.model())
        if status == z3.unsat:
            started = perf_counter()
            core = tuple(sorted(tags[str(tag)] for tag in solver.unsat_core()))
            self.metrics.core_extraction_seconds += perf_counter() - started
            return Outcome(S.unsat, core_ids=core)
        reason = solver.reason_unknown()
        return Outcome(classify_unknown(reason), reason)

    def core(self, outcome, entries, rules):
        started = perf_counter()
        original = list(outcome.core_ids)
        retained, checked, complete = list(original), 0, True
        for label in original:
            if checked >= self.config.minimize_core_checks:
                complete = False
                break
            checked += 1
            trial = self.query({k: entries[k] for k in retained if k != label})
            if trial.status == S.unsat:
                retained.remove(label)
            elif trial.status != S.sat:
                complete = False
        rule_ids = sorted({entries[k].rule_id for k in retained if entries[k].rule_id})
        sources = {r.source_id: r for k in retained for r in entries[k].sources}
        result = UnsatisfiableCore(
            original_tracked_ids=original,
            tracked_ids=retained,
            rule_ids=rule_ids,
            requirement_ids=sorted({rules[r].requirement_id for r in rule_ids}),
            domain_constraints=[k for k in retained if entries[k].kind == "domain"],
            initial_constraints=[k for k in retained if entries[k].kind == "initial"],
            trigger_constraints=[k for k in retained if entries[k].kind == "state"],
            sources=list(sources.values()),
            subset_minimal=complete,
        )
        self.metrics.core_extraction_seconds += perf_counter() - started
        return result


def assignment(model, compiler, guards, rules, *, scope=None, input_only=False):
    values, unassigned = {}, []
    for key, variable in sorted(compiler.variables.items()):
        if (scope is not None and key[0] != scope) or (input_only and variable.role != "input"):
            continue
        name = ":".join(key)
        value = model[compiler.symbols[key]]
        if value is None:
            unassigned.append(name)
            continue
        if variable.type == T.boolean:
            converted = z3.is_true(value)
        elif variable.type == T.integer:
            converted = value.as_long()
        elif variable.type == T.rational:
            converted = f"{value.numerator_as_long()}/{value.denominator_as_long()}"
        else:
            converted = value.as_string()
        values[name] = AssignedValue(
            name=variable.name,
            scope=compiler.scopes[key[0]],
            type=variable.type,
            unit=variable.unit,
            value=converted,
        )
    applicable = [
        r.rule_id
        for r in rules
        if (scope is None or scope_key(r.scope) == scope)
        and z3.is_true(model.evaluate(guards[r.rule_id], model_completion=False))
    ]
    return SatisfyingAssignment(
        values=values,
        unassigned=unassigned,
        applicable_rule_ids=applicable,
        assumptions=sorted({a for r in rules for a in r.assumptions}),
    )


def verification_identity(request, document, context_version=None):
    return stable_id(
        "formal_input",
        request.model_dump(mode="json"),
        document.parser_version,
        z3.get_version_string(),
        context_version,
    )


def verify(request, document, *, graph=None, analysis=None, investigation=None):
    started, metrics = perf_counter(), VerificationMetrics()
    admitted = validate(
        request, document, graph=graph, analysis=analysis, investigation=investigation
    )
    metrics.compilation_seconds = perf_counter() - started
    rules = {r.rule_id: r for r in admitted.rules}
    mandatory = [r for r in admitted.rules if r.modality == "mandatory"]
    context_version = {
        "analysis": analysis.model_dump(mode="json") if analysis else None,
        "investigation": investigation.model_dump(mode="json") if investigation else None,
        "graph": graph.graph_id if graph else None,
    }
    input_identity = verification_identity(request, document, context_version)
    result = VerificationResult(
        verification_id=stable_id("verification", input_identity, uuid.uuid4().hex),
        input_identity=input_identity,
        request=request,
        document_fingerprint=document.fingerprint,
        parser_version=document.parser_version,
        solver_version=z3.get_version_string(),
        solver_status=S.not_run,
        formal_status="invalid_formalization",
        rules=request.rules,
        rule_statuses=admitted.statuses,
        issues=admitted.issues,
        coverage=VerificationCoverage(
            available_requirement_ids=sorted(admitted.anchors),
            formalized_requirement_ids=sorted({r.requirement_id for r in mandatory}),
            unsupported_requirement_ids=sorted(
                set(admitted.anchors) - {r.requirement_id for r in mandatory}
            ),
            skipped_rule_ids=sorted(
                set(r.rule_id for r in request.rules) - {r.rule_id for r in mandatory}
            ),
            total_submitted_rules=len(request.rules),
            executed_rules=0,
        ),
        metrics=metrics,
        assumptions=sorted(
            {a for r in request.rules for a in r.assumptions}
            | {a for c in request.initial_constraints for a in c.assumptions}
        ),
        limitations=[
            "Solver truth is about the supplied formal model, not natural-language accuracy.",
            "Unreviewed formalizations remain source-grounded candidates.",
            "Scopes are compared only when their complete explicit dimensions match.",
            "Permitted outcomes are not compiled as mandatory outcomes.",
            "Conflict search is bounded; pairs and supplied/grouped multi-party sets only.",
            "No arbitrary calendar, temporal logic, simulation or live inference.",
        ],
    )
    if any(i.severity == "error" for i in admitted.issues) or admitted.compiler is None:
        result.coverage.formalized_requirement_ids = []
        result.coverage.skipped_rule_ids = sorted(r.rule_id for r in request.rules)
        result.coverage.unsupported_requirement_ids = sorted(admitted.anchors)
        result.metrics.elapsed_seconds = perf_counter() - started
        return result
    result.formalization_qualification = (
        "assumption_dependent"
        if result.assumptions
        else (
            "mixed_or_incomplete"
            if result.coverage.skipped_rule_ids
            else "human_reviewed"
            if all(s == F.human_reviewed for s in admitted.statuses.values()) and admitted.rules
            else "source_grounded_candidate"
        )
    )
    if not mandatory:
        result.formal_status = (
            "clarification_required" if request.rules else "insufficient_information"
        )
        if request.rules and all(s == F.unsupported for s in admitted.statuses.values()):
            result.formal_status = "unsupported_formalization"
        elif request.rules and all(r.modality == "permitted" for r in request.rules):
            result.formal_status = "unsupported_verification"
        result.metrics.elapsed_seconds = perf_counter() - started
        return result
    compiler = admitted.compiler
    runner = Runner(compiler, request.configuration, metrics, started)
    background = {}
    for label, expression in compiler.domains().items():
        _, scope, name, _ = label.split(":")
        refs = {
            ref.source_id: ref
            for r in admitted.rules
            if scope_key(r.scope) == scope and any(v.name == name for v in r.variables)
            for ref in rule_sources(r)
        }
        background[label] = Entry(expression, "domain", scope, sources=tuple(refs.values()))
    for constraint in request.initial_constraints:
        label = "initial:" + constraint.constraint_id
        background[label] = Entry(
            admitted.initial[label],
            "initial",
            scope_key(constraint.scope),
            sources=tuple(constraint.sources),
        )
    business = {
        "rule:" + r.rule_id: Entry(
            z3.Implies(admitted.guards[r.rule_id], admitted.consequences[r.rule_id]),
            "rule",
            scope_key(r.scope),
            r.rule_id,
            rule_sources(r),
        )
        for r in mandatory
    }
    metrics.variable_count = len(compiler.variables)
    metrics.constraint_count = len(background) + len(business)
    base_entries = background | business
    base = runner.query(base_entries)
    result.solver_status, result.reason_unknown = base.status, base.reason
    result.coverage.executed_rules = len(mandatory) if base.status != S.not_run else 0
    if base.status == S.sat:
        result.assignment = assignment(base.model, compiler, admitted.guards, admitted.rules)
    elif base.status == S.unsat:
        result.core = runner.core(base, base_entries, rules)
    checks = result.checks
    groups = set()
    priority_groups = set()
    if result.core and result.core.rule_ids:
        priority_groups.add(tuple(sorted(result.core.rule_ids)))
        groups.update(priority_groups)
    for rule in mandatory:
        groups.add((rule.rule_id,))
    by_scope = {}
    for rule in mandatory:
        by_scope.setdefault(scope_key(rule.scope), []).append(rule.rule_id)
    for same_scope in by_scope.values():
        groups.update(tuple(sorted(pair)) for pair in combinations(same_scope, 2))
        if len(same_scope) > 2:
            groups.add(tuple(sorted(same_scope)))
    for group in request.candidate_rule_sets:
        if group:
            groups.add(tuple(sorted(group)))
            priority_groups.add(tuple(sorted(group)))
    if graph:
        for finding in GraphEngine(graph, document).contradictions():
            affected = set(finding.payload.get("requirement_ids", []))
            group = tuple(sorted(r.rule_id for r in mandatory if r.requirement_id in affected))
            if group:
                groups.add(group)
                priority_groups.add(group)
    found_cores = set()
    for group in sorted(groups, key=lambda g: (g not in priority_groups, len(g) == 1, len(g), g)):
        if metrics.query_budget_exhausted:
            break
        if any(r not in rules or rules[r].modality != "mandatory" for r in group):
            continue
        scopes = {scope_key(rules[r].scope) for r in group}
        if len(scopes) != 1:
            checks.append(
                FormalCheck(
                    operation="overlap",
                    rule_ids=list(group),
                    status=S.not_run,
                    interpretation="scope_alignment_required",
                )
            )
            continue
        scope = next(iter(scopes))
        scoped_background = {k: v for k, v in background.items() if v.scope == scope}
        activations = {
            "activation:" + r: Entry(
                admitted.guards[r], "activation", scope, r, rule_sources(rules[r])
            )
            for r in group
        }
        reach = runner.query(scoped_background | activations)
        checks.append(
            FormalCheck(
                operation="overlap",
                rule_ids=list(group),
                status=reach.status,
                reason_unknown=reach.reason,
                interpretation="mutually_exclusive_or_unreachable"
                if reach.status == S.unsat
                else "overlapping_conditions"
                if reach.status == S.sat
                else "not_established",
            )
        )
        if reach.status != S.sat:
            continue
        witness_started = perf_counter()
        outputs = [
            (key, sym)
            for key, sym in compiler.symbols.items()
            if key[0] == scope and compiler.variables[key].role == "outcome"
        ]
        output_domains = {
            k: v
            for k, v in scoped_background.items()
            if v.kind == "domain" and compiler.variables[(scope, k.split(":")[2])].role == "outcome"
        }
        input_background = {k: v for k, v in scoped_background.items() if k not in output_domains}
        requirements = [admitted.consequences[r] for r in group] + [
            e.expression for e in output_domains.values()
        ]
        feasible = z3.And(*requirements)
        if outputs:
            feasible = z3.Exists([sym for _, sym in outputs], feasible)
        bad = Entry(z3.Not(feasible), "conflict_search", scope)
        search = runner.query(input_background | activations | {"incompatible_outcomes": bad})
        checks.append(
            FormalCheck(
                operation="conflict_search",
                rule_ids=list(group),
                status=search.status,
                reason_unknown=search.reason,
                interpretation="trigger_found"
                if search.status == S.sat
                else "no_conflict_in_this_set"
                if search.status == S.unsat
                else "not_established",
            )
        )
        if search.status == S.sat:
            pins = {}
            for key, symbol in compiler.symbols.items():
                if key[0] == scope and compiler.variables[key].role == "input":
                    value = search.model[symbol]
                    if value is not None:
                        pins["state:" + ":".join(key)] = Entry(symbol == value, "state", scope)
            consequences = {
                "rule:" + r: Entry(
                    admitted.consequences[r], "rule", scope, r, rule_sources(rules[r])
                )
                for r in group
            }
            entries = scoped_background | activations | pins | consequences
            confirmation = runner.query(entries)
            if confirmation.status == S.unsat:
                core = runner.core(confirmation, entries, rules)
                core_key = tuple(core.rule_ids)
                if core_key and core_key not in found_cores:
                    found_cores.add(core_key)
                    result.conflicts.append(
                        ConflictWitness(
                            rule_ids=core.rule_ids,
                            core=core,
                            scope=compiler.scopes[scope],
                            triggering_state=assignment(
                                search.model,
                                compiler,
                                admitted.guards,
                                admitted.rules,
                                scope=scope,
                                input_only=True,
                            ),
                            qualification="Incompatible formal consequences at an actual reachable "
                            "modeled input state; semantic interpretation remains qualified.",
                        )
                    )
            else:
                checks.append(
                    FormalCheck(
                        operation="witness_confirmation",
                        rule_ids=list(group),
                        status=confirmation.status,
                        reason_unknown=confirmation.reason,
                        interpretation="no_confirmed_witness",
                    )
                )
        metrics.witness_seconds += perf_counter() - witness_started
    for rule in mandatory:
        scope = scope_key(rule.scope)
        entries = {k: v for k, v in background.items() if v.scope == scope}
        entries["activation:" + rule.rule_id] = Entry(
            admitted.guards[rule.rule_id], "activation", scope, rule.rule_id, rule_sources(rule)
        )
        outcome = runner.query(entries)
        checks.append(
            FormalCheck(
                operation="reachability",
                rule_ids=[rule.rule_id],
                status=outcome.status,
                reason_unknown=outcome.reason,
                interpretation="unreachable_condition_vacuous_rule"
                if outcome.status == S.unsat
                else "condition_reachable"
                if outcome.status == S.sat
                else "not_established",
            )
        )
    if request.additional_checks and not metrics.query_budget_exhausted:
        for rule in mandatory:
            label = "rule:" + rule.rule_id
            entries = {k: e for k, e in base_entries.items() if k != label}
            entries["negated:" + rule.rule_id] = Entry(
                z3.Not(business[label].expression), "probe", scope_key(rule.scope)
            )
            outcome = runner.query(entries)
            checks.append(
                FormalCheck(
                    operation="redundancy",
                    rule_ids=[rule.rule_id],
                    status=outcome.status,
                    reason_unknown=outcome.reason,
                    interpretation="entailed_or_vacuous_if_background_inconsistent"
                    if outcome.status == S.unsat
                    else "not_entailed"
                    if outcome.status == S.sat
                    else "not_established",
                )
            )
        for a, b in combinations(mandatory, 2):
            if a.scope != b.scope or metrics.query_budget_exhausted:
                continue
            probe = z3.Not(
                z3.Implies(
                    business["rule:" + a.rule_id].expression,
                    business["rule:" + b.rule_id].expression,
                )
            )
            outcome = runner.query(
                background | {"implication_probe": Entry(probe, "probe", scope_key(a.scope))}
            )
            checks.append(
                FormalCheck(
                    operation="implication",
                    rule_ids=[a.rule_id, b.rule_id],
                    status=outcome.status,
                    reason_unknown=outcome.reason,
                    interpretation="formal_implication"
                    if outcome.status == S.unsat
                    else "counterexample_exists"
                    if outcome.status == S.sat
                    else "not_established",
                )
            )
    incomplete = (
        base.status not in {S.sat, S.unsat}
        or metrics.query_budget_exhausted
        or any(c.status in {S.unknown, S.timeout, S.not_run} for c in checks)
    )
    if base.status in {S.unknown, S.timeout, S.not_run}:
        result.formal_status = "solver_" + base.status.value
    elif result.conflicts or base.status == S.unsat:
        result.formal_status = "formally_inconsistent_under_supplied_formalization"
    elif incomplete:
        result.formal_status = "satisfiable_model_conflict_search_incomplete"
    else:
        result.formal_status = "formally_satisfiable"
    if result.assumptions:
        result.limitations.append(
            "Assumption-dependent result; assumptions were explicitly admitted."
        )
    if result.coverage.skipped_rule_ids:
        result.limitations.append(
            "Skipped formalizations prevent any whole-submission consistency claim."
        )
        if result.formal_status == "formally_satisfiable":
            result.formal_status = "clarification_required_partial_model"
    result.coverage.conflict_search_complete = (
        not incomplete and not result.coverage.skipped_rule_ids
    )
    metrics.elapsed_seconds = perf_counter() - started
    return result
