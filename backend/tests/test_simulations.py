"""Real SimPy execution, exact evaluator/Z3 agreement and offline artifact integration."""

from types import SimpleNamespace

import pytest
import simpy
import z3
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.knowledge_graph.construction import build_graph
from app.main import create_app
from app.schemas.formal import FormalVariable
from app.schemas.intelligence import IntelligenceSettings
from app.schemas.simulations import (
    EventInput,
    SimulationEvent,
    SimulationScenario,
    SimulationState,
    SimulationVariable,
    TransitionAssignment,
    TransitionMapping,
)
from app.schemas.simulations import (
    SimulationEventType as E,
)
from app.services.simulation_cli import main
from app.simulation.engine import run
from app.simulation.evaluator import compute, context, key
from app.simulation.fixtures import CASES, build, scheduled
from app.simulation.integration import from_witness
from app.simulation.scenarios import (
    boundaries,
    compare,
    content_matches,
    rule_boundaries,
    seeded_updates,
)
from app.simulation.validation import prepare
from app.storage.graphs import GraphStore
from app.storage.intelligence import IntelligenceStore
from app.storage.simulations import SimulationStore
from app.verification.compiler import Compiler, scope_key
from app.verification.fixtures import build as formal_fixture
from app.verification.fixtures import constant, expression
from app.verification.solver import verify
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from pydantic import ValidationError


def field(result, name, card=0):
    scope = result.final_state.cards[card].scope
    return result.final_state.variables[key(scope, name)].value


@pytest.mark.parametrize("case", CASES)
def test_real_simpy_synthetic_families(case, monkeypatch):
    parsed, scenario = build(case)
    calls = []
    real = simpy.Environment

    class ObservedEnvironment(real):
        def process(self, generator):
            calls.append("process")
            return super().process(generator)

        def timeout(self, delay, value=None):
            calls.append(("timeout", delay))
            return super().timeout(delay, value)

    monkeypatch.setattr(simpy, "Environment", ObservedEnvironment)
    result = run(scenario, parsed.content)
    assert result.live_requests == 0 and content_matches(result)
    if case in {"invalid_initial", "unsupported"}:
        assert result.metrics.executed_events == 0 and not calls
        assert result.status == (
            "invalid_scenario" if case == "invalid_initial" else "unsupported_formalization"
        )
    else:
        assert calls[0] == "process" and any(
            c[0] == "timeout" for c in calls if isinstance(c, tuple)
        )
        assert result.metrics.executed_events == len(result.timeline.entries)
        assert (
            result.metrics.virtual_duration
            == scenario.events[result.metrics.executed_events - 1].at
        )
        assert result.status == (
            "blocked_by_unresolved_conflict"
            if case in {"conflicting_notifications", "conflicting_updates", "missing_precedence"}
            else "completed"
        )
    assert result.coverage.document_coverage_claimed is False
    assert result.coverage.exhaustive_behavioral_testing is False


def test_atomic_conflict_and_real_partial_state():
    parsed, scenario = build("conflicting_notifications")
    result = run(scenario, parsed.content)
    assert result.metrics.observed_conflicts == 1
    assert field(result, "spent") == 100 and field(result, "count") == 1
    assert len(result.final_state.transactions) == len(result.final_state.notifications) == 1
    conflict_event = result.timeline.entries[1]
    assert not conflict_event.committed and not conflict_event.added_transactions
    assert conflict_event.state_after_hash == conflict_event.state_before_hash
    assert {p.value for p in conflict_event.conflicts[0].proposals} == {True, False}
    assert conflict_event.evaluation_state[key(scenario.events[0].event.scope, "spent")] == 101
    assert result.coverage.incomplete_scenarios == 1


@pytest.mark.parametrize(
    "case,spent,count,notifications",
    [
        ("threshold", 101, 1, 1),
        ("exception", 101, 2, 2),
        ("threshold_modification", 100, 1, 2),
        ("refund", 60, 1, 1),
        ("declined", 100, 1, 1),
        ("duplicate", 100, 1, 1),
        ("period", 100, 1, 2),
        ("delay", 100, 1, 1),
        ("money_boundary", 100, 1, 1),
    ],
)
def test_independently_calculated_banking_results(case, spent, count, notifications):
    parsed, scenario = build(case)
    result = run(scenario, parsed.content)
    assert field(result, "spent") == spent
    assert field(result, "count") == count
    assert len(result.final_state.notifications) == notifications


@pytest.mark.parametrize("case", ["multiple_customers", "multiple_cards"])
def test_scope_isolation(case):
    parsed, scenario = build(case)
    result = run(scenario, parsed.content)
    assert [field(result, "spent", i) for i in range(2)] == [100, 99]
    assert [field(result, "count", i) for i in range(2)] == [1, 0]
    assert len({c.scope.model_dump_json() for c in result.final_state.cards}) == 2


def test_period_and_delayed_processing_have_explicit_semantics():
    parsed, scenario = build("delay")
    result = run(scenario, parsed.content)
    record = result.final_state.transactions[0]
    assert (record.occurrence_time, record.processing_time) == (1, 10)
    assert (record.occurrence_period, record.processing_period) == ("P1", "P2")
    assert result.metrics.virtual_duration == 10
    alternative = scenario.model_copy(deep=True)
    alternative.banking_policy.period_accounting = "occurrence_period"
    alternative.label = "Synthetic occurrence-period alternative"
    other = run(alternative, parsed.content)
    assert field(other, "spent") == 0 and not other.final_state.notifications


def test_explicit_policy_missing_no_success_and_no_stale_send():
    parsed, scenario = build("refund")
    scenario.banking_policy.refund_accounting = None
    result = run(scenario, parsed.content)
    assert result.status == "partial" and field(result, "spent") == 100
    assert result.timeline.entries[-1].warnings
    parsed, scenario = build("threshold")
    scenario.rule_request.rules = [scenario.rule_request.rules[0]]
    scenario.initial_state.variables[key(scenario.events[0].event.scope, "spent")].value = 100
    result = run(scenario, parsed.content)
    assert result.status == "partial"
    assert (
        len(result.final_state.notifications) == 1
    )  # Old send=true cannot authorize another send.
    assert not result.timeline.entries[-1].added_notifications


def test_duplicate_alternatives_and_payload_validation():
    parsed, scenario = build("duplicate")
    original = run(scenario, parsed.content)
    assert original.timeline.entries[-1].outcome == "duplicate_ignored"
    scenario.banking_policy.duplicate_handling = "process_again"
    result = run(scenario, parsed.content)
    assert field(result, "spent") == 200 and len(result.final_state.transactions) == 2
    scenario.events[1].event.input.amount_minor = 101
    invalid = run(scenario, parsed.content)
    assert invalid.status == "partial" and field(invalid, "spent") == 100


def test_declared_same_time_order_and_alternative_orderings():
    parsed, scenario = build("refund")
    scenario.events[1].at = 1
    scenario.events[1].event.input.processing_time = 1
    scenario.events[1].event.input.occurrence_time = 1
    assert run(scenario, parsed.content).status == "invalid_scenario"
    scenario.configuration.ordering = "declared_order"
    result = run(scenario, parsed.content)
    assert result.status == "completed" and field(result, "spent") == 60
    assert [e.virtual_time for e in result.timeline.entries] == [1, 1]
    scenario.events.reverse()
    other = run(scenario, parsed.content)
    assert other.status == "partial" and field(other, "spent") == 0
    assert other.timeline.entries[0].violations


def test_explicit_priority_and_no_hidden_priority():
    parsed, scenario = build("refund")
    scenario.events[1].at = 1
    scenario.events[1].event.input.processing_time = 1
    scenario.events[1].event.input.occurrence_time = 1
    scenario.configuration.ordering = "explicit_priority"
    assert run(scenario, parsed.content).status == "invalid_scenario"
    scenario.events[0].priority, scenario.events[1].priority = -1, 1
    assert run(scenario, parsed.content).status == "completed"
    scenario.events[0].priority, scenario.events[1].priority = 1, -1
    assert run(scenario, parsed.content).status == "partial"


@pytest.mark.parametrize("limit", ["events", "time", "wall", "timeline", "state", "export"])
def test_resource_limits_preserve_truthful_partial_results(limit):
    parsed, scenario = build()
    config = scenario.configuration
    if limit == "events":
        config.max_events = 1
    elif limit == "time":
        config.max_virtual_time = 1
    elif limit == "wall":
        config.max_wall_seconds = 0.000001
    elif limit == "timeline":
        config.max_timeline_bytes = 1000
    elif limit == "state":
        config.max_state_variables = 1
    else:
        config.max_export_bytes = 1000
    result = run(scenario, parsed.content)
    assert result.status == ("invalid_scenario" if limit == "state" else "resource_limit_reached")
    assert result.metrics.executed_events <= 1
    assert result.metrics.skipped_events == len(scenario.events) - len(result.timeline.entries)
    assert result.coverage.completed_scenarios == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "execute", "scope": {"kind": "global"}},
        {"type": "purchase_completed", "scope": {"kind": "global"}},
        {"type": "rule_check", "scope": {"kind": "global"}, "input": {"code": "bad"}},
        {"type": "state_update", "scope": {"kind": "global"}, "input": {"updates": []}},
        {"type": "rule_check", "scope": {"kind": "global"}, "input": {"amount_minor": 1}},
    ],
)
def test_malicious_or_incomplete_events_rejected(payload):
    with pytest.raises(ValidationError):
        SimulationEvent.model_validate(payload)


@pytest.mark.parametrize("amount", [-1, 0.1, 100.0, "100", True, 10**31])
def test_money_event_inputs_are_strict(amount):
    with pytest.raises(ValidationError):
        EventInput(amount_minor=amount)


@pytest.mark.parametrize(
    "change",
    [
        "currency",
        "owner",
        "scope",
        "source",
        "fingerprint",
        "undefined_update",
        "malicious_ast",
        "units",
        "duplicate_event",
    ],
)
def test_invalid_scenario_data_never_executes(change):
    parsed, scenario = build()
    if change == "currency":
        scenario.events[0].event.input.currency = "USD"
    elif change == "owner":
        scenario.initial_state.cards[0].customer_id = "unknown"
    elif change == "scope":
        scenario.events[0].event.scope.account = "unknown"
    elif change == "source":
        scenario.rule_request.rules[0].sources[0].quote = "fabricated evidence"
    elif change == "fingerprint":
        scenario.rule_request.document_fingerprint = "0" * 64
    elif change == "undefined_update":
        scenario.events = [
            scheduled(
                E.update,
                scenario.initial_state.cards[0].scope,
                0,
                0,
                updates=[{"variable": "unknown", "value": 1}],
            )
        ]
    elif change == "malicious_ast":
        raw = scenario.model_dump(mode="json")
        raw["rule_request"]["rules"][0]["condition"]["expression"] = {"op": "call", "name": "os"}
        with pytest.raises(ValidationError):
            SimulationScenario.model_validate(raw)
        return
    elif change == "units":
        next(iter(scenario.initial_state.variables.values())).definition.unit.currency = "USD"
    else:
        scenario.events[1].event_id = scenario.events[0].event_id
    result = run(scenario, parsed.content)
    assert result.status == "invalid_scenario" and result.metrics.executed_events == 0


def test_compatible_constraints_are_check_only_not_conflicting_assignments():
    parsed, request = formal_fixture("compatible_bounds")
    scope = request.rules[0].scope
    definition = request.rules[0].variables[0]
    scenario = build()[1].model_copy(deep=True)
    scenario.rule_request = request
    scenario.initial_state = SimulationState(
        variables={
            key(scope, "x"): SimulationVariable(definition=definition, scope=scope, value=50)
        }
    )
    scenario.events = [scheduled(E.check, scope, 0, 0)]
    scenario.banking_policy = None
    result = run(scenario, parsed.content)
    assert result.status == "completed" and not result.metrics.observed_conflicts
    assert len(result.coverage.check_only_rules) == 2
    assert not result.timeline.entries[0].committed
    scenario.initial_state.variables[key(scope, "x")].value = None
    assert run(scenario, parsed.content).status == "partial"


def test_actual_z3_witness_injection_and_observed_event_trigger():
    parsed, request = formal_fixture("boolean_conflict")
    verification = verify(request, parsed.content)
    converted = from_witness(verification)
    assert converted.status == "witness_initialized"
    scenario = converted.scenario
    result = run(scenario, parsed.content, verification=verification)
    assert result.status == "blocked_by_unresolved_conflict"
    assert result.reachability == "witness_initialized_not_event_sequence_reachable"
    assert result.metrics.observed_conflicts == 1
    scope = request.rules[0].scope
    assert result.timeline.entries[0].evaluation_state[key(scope, "eligible")] is True
    scenario.provenance.kind = "human_authored"
    scenario.provenance.description = "Explicit test event changes eligible from false to true."
    scenario.initial_state.variables[key(scope, "eligible")].value = False
    scenario.events = [
        scheduled(E.update, scope, 1, 0, updates=[{"variable": "eligible", "value": True}])
    ]
    observed = run(scenario, parsed.content, verification=verification)
    assert observed.reachability == "trigger_observed_during_execution"
    assert observed.metrics.executed_events == 1
    assert observed.final_state.variables[key(scope, "eligible")].value is False  # atomic abort


def test_unsupported_witness_and_missing_state_are_not_filled():
    parsed, request = formal_fixture("unreachable")
    result = verify(request, parsed.content)
    assert from_witness(result).status == "unsupported"
    parsed, request = formal_fixture("numeric_conflict")
    result = verify(request, parsed.content)
    assert (
        from_witness(result).status == "unsupported"
    )  # inequalities are not executable assignments
    parsed, request = formal_fixture("boolean_conflict")
    for rule in request.rules:
        rule.variables.append(FormalVariable(name="unassigned_input", type="boolean", role="input"))
    result = verify(request, parsed.content)
    assert from_witness(result).status == "unsupported"


@given(st.integers(-100, 100), st.integers(1, 100))
@hypothesis_settings(max_examples=30, deadline=None)
def test_exact_evaluator_agrees_with_z3(a, b):
    _, request = formal_fixture()
    compiler = Compiler(request.rules)
    scope = scope_key(request.rules[0].scope)
    for op in ("add", "sub", "mul", "div", "lt", "le", "eq", "ne"):
        node = expression(op, constant(a), constant(b))
        concrete = compute(node, {})
        compiled, _, _ = compiler.compile(node, scope)
        expected = (
            z3.BoolVal(concrete, ctx=compiler.context)
            if type(concrete) is bool
            else (z3.RealVal(str(concrete), ctx=compiler.context))
        )
        solver = z3.Solver(ctx=compiler.context)
        solver.add(compiled != expected)
        assert solver.check() == z3.unsat


@pytest.mark.parametrize("case", ["threshold", "exception"])
def test_concrete_conditions_exceptions_agree_with_compiled_guards(case):
    parsed, scenario = build(case)
    preparation = prepare(scenario, parsed.content)
    compiler = preparation.admission.compiler
    result = run(scenario, parsed.content)
    for entry in result.timeline.entries:
        scope = entry.scheduled.event.scope
        variables = dict(context(scenario.initial_state, scope))
        for variable_key, value in entry.evaluation_state.items():
            definition = scenario.initial_state.variables[variable_key].definition
            from app.simulation.evaluator import decode

            variables[definition.name] = decode(definition, value, allow_unknown=True)
        pins = []
        for (symbol_scope, name), definition in compiler.variables.items():
            if symbol_scope != scope_key(scope) or definition.role != "input":
                continue
            value = variables[name]
            literal = (
                z3.BoolVal(value, ctx=compiler.context)
                if definition.type == "boolean"
                else (
                    z3.StringVal(value, ctx=compiler.context)
                    if definition.type == "enum"
                    else z3.IntVal(value, ctx=compiler.context)
                )
            )
            pins.append(compiler.symbols[(symbol_scope, name)] == literal)
        for evaluation in entry.evaluations:
            solver = z3.Solver(ctx=compiler.context)
            solver.add(
                *pins,
                preparation.admission.guards[evaluation.rule_id]
                != z3.BoolVal(evaluation.applicable, ctx=compiler.context),
            )
            assert solver.check() == z3.unsat


def test_rule_derived_boundaries_seeded_generation_and_replay_hashes():
    parsed, scenario = build()
    scope = scenario.initial_state.cards[0].scope
    generated = boundaries(scenario, scope, "spent", 100)
    assert [s.events[0].event.input.updates[0].value for s in generated] == [99, 100, 101]
    assert len(boundaries(scenario, scope, "spent", 0)) == 2
    assert rule_boundaries(scenario, scenario.rule_request.rules[0].rule_id)
    a = seeded_updates(scenario, scope, "spent", [99, 100, 101], 8, 42)
    b = seeded_updates(scenario, scope, "spent", [99, 100, 101], 8, 42)
    assert a == b and a.seed == 42
    left, right = run(a, parsed.content), run(b, parsed.content)
    assert left.substantive_hash == right.substantive_hash
    assert left.simulation_id != right.simulation_id


def test_policy_comparison_same_events_first_divergence_not_automatic_correction():
    parsed, scenario = build("refund")
    alternative = scenario.model_copy(deep=True)
    alternative.label = "SYNTHETIC no-refund-aggregation alternative"
    alternative.banking_policy.refund_accounting = "none"
    result = compare(scenario, alternative, lambda s: run(s, parsed.content))
    assert result.first_divergence == 2
    assert field(result.original, "spent") == 60 and field(result.alternative, "spent") == 100
    assert not result.alternative_approved_by_bank
    alternative.events.reverse()
    with pytest.raises(DocumentError):
        compare(scenario, alternative, lambda s: run(s, parsed.content))


def test_timeline_delta_reconstruction_and_evidence_registry():
    parsed, scenario = build("period")
    result = run(scenario, parsed.content)
    values = {k: v.value for k, v in scenario.initial_state.variables.items()}
    for entry in result.timeline.entries:
        assert all(source in result.evidence for source in entry.source_ids)
        for delta in entry.committed:
            assert values[delta.variable_key] == delta.old_value
            values[delta.variable_key] = delta.value
    assert values == {k: v.value for k, v in result.final_state.variables.items()}
    assert result.timeline.snapshots[-1].values == values
    assert [n.period for n in result.final_state.notifications] == ["P1", "P2"]


def test_store_append_only_replay_comparison_graph_and_corruption(tmp_path, monkeypatch):
    parsed, scenario = build("refund")
    documents = SimpleNamespace(get=lambda _: parsed)
    intelligence = IntelligenceStore(tmp_path, IntelligenceSettings())
    graph_store = GraphStore(intelligence, documents)
    graph = graph_store.save(build_graph(parsed.content, mode="synthetic"))
    snapshot = graph.model_dump_json()
    scenario.rule_request.graph_id = graph.graph_id
    store = SimulationStore(intelligence, documents)
    original = store.run(scenario)
    replayed = store.replay(original.simulation_id)
    assert replayed.substantive_match
    assert replayed.replay.simulation_id != original.simulation_id
    assert store.get(original.simulation_id) == original
    assert graph_store.get(graph.graph_id).model_dump_json() == snapshot
    assert len(store.for_graph(graph.graph_id)) == 2
    alternative = scenario.model_copy(deep=True)
    alternative.label = "Alternative synthetic refund policy"
    alternative.banking_policy.refund_accounting = "none"
    compared = store.compare(scenario, alternative)
    assert store.comparison(compared.comparison_id) == compared
    assert len(store.list()) == 4
    altered = original.model_copy(deep=True)
    altered.metrics.wall_seconds += 1
    with pytest.raises(DocumentError):
        store.save(altered)
    monkeypatch.setattr(
        simpy.Environment,
        "run",
        lambda *a: (_ for _ in ()).throw(AssertionError("GET must not rerun a simulation")),
    )
    assert store.get(original.simulation_id) == original
    with intelligence.connection() as db:
        db.execute("UPDATE simulations SET body='{}' WHERE id=?", (original.simulation_id,))
    with pytest.raises(DocumentError):
        store.get(original.simulation_id)


def test_api_offline_endpoints_replay_comparison_and_body_limits(tmp_path):

    def forbidden(*args, **kwargs):
        raise AssertionError("No provider may initialize")

    config = Settings(
        _env_file=None,
        app_env="test",
        gemini_api_key="",
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "ai",
    )
    client = TestClient(create_app(config, ai_client_factory=forbidden))
    parsed, scenario = build("refund")
    from app.storage.documents import DocumentRepository

    # Store exactly the synthetic source bytes using the normal document repository.
    # Original source is recovered from the fixture builder's block line positions below.
    lines = [""] * max(b.source.location.line_end for b in parsed.content.blocks)
    for block in parsed.content.blocks:
        segment = block.original_text.splitlines()
        start = block.source.location.line_start - 1
        lines[start : start + len(segment)] = segment
    uploaded = (
        DocumentRepository(config.document_storage_root)
        .ingest(("\n".join(lines) + "\n").encode(), "synthetic-simulation.md")
        .document
    )
    assert uploaded.content.document_id == parsed.content.document_id
    graph = client.post("/api/v1/graphs", json={"document_id": parsed.content.document_id}).json()
    scenario.rule_request.graph_id = graph["graph_id"]
    response = client.post("/api/v1/simulations/validate", json=scenario.model_dump(mode="json"))
    assert response.status_code == 200 and not response.json()["simpy_executed"]
    response = client.post("/api/v1/simulations", json=scenario.model_dump(mode="json"))
    assert response.status_code == 201 and response.json()["status"] == "completed"
    identity = response.json()["simulation_id"]
    root = "/api/v1/simulations/" + identity
    for suffix in [
        "",
        "/timeline",
        "/states",
        "/conflicts",
        "/violations",
        "/coverage",
        "/metrics",
        "/export",
        "/coordinator",
    ]:
        assert client.get(root + suffix).status_code == 200
    assert client.get("/api/v1/simulations").status_code == 200
    assert client.get("/api/v1/graphs/" + graph["graph_id"] + "/simulations").json()
    assert client.post(root + "/replay").json()["substantive_match"]
    assert (
        client.post(root + "/replay", json={"configuration": {"max_events": 1}}).status_code == 422
    )
    alternative = scenario.model_copy(deep=True)
    alternative.label = "Synthetic alternative"
    alternative.banking_policy.refund_accounting = "none"
    comparison = client.post(
        "/api/v1/simulations/compare",
        json={
            "original": scenario.model_dump(mode="json"),
            "alternative": alternative.model_dump(mode="json"),
        },
    )
    assert comparison.status_code == 201 and comparison.json()["first_divergence"] == 2
    assert (
        client.get(
            "/api/v1/simulations/comparisons/" + comparison.json()["comparison_id"]
        ).status_code
        == 200
    )
    assert client.get("/api/v1/simulations/invalid").status_code == 404
    assert client.get(root + "/timeline?limit=0").status_code == 422
    for endpoint in ["/api/v1/simulations", root + "/replay"]:
        assert client.post(endpoint, content=b" " * 2_000_001).status_code == 413


@pytest.mark.parametrize(
    "command",
    [
        "timeline",
        "states",
        "conflicts",
        "violations",
        "coverage",
        "metrics",
        "export",
        "coordinator",
    ],
)
def test_cli_offline_inspection(tmp_path, command):
    parsed, scenario = build()
    source, output = tmp_path / "result.json", tmp_path / "output.json"
    source.write_text(run(scenario, parsed.content).model_dump_json(), encoding="utf-8")
    assert main([command, str(source), "--output", str(output)]) == 0
    assert output.exists()


def test_cli_execution_and_replay(tmp_path):
    parsed, scenario = build("refund")
    document, scenario_file, alternative_file = [
        tmp_path / n for n in ["doc.json", "scenario.json", "alt.json"]
    ]
    document.write_text(parsed.model_dump_json(), encoding="utf-8")
    scenario_file.write_text(scenario.model_dump_json(), encoding="utf-8")
    alternative = scenario.model_copy(deep=True)
    alternative.label = "Alternative synthetic refund model"
    alternative.banking_policy.refund_accounting = "none"
    alternative_file.write_text(alternative.model_dump_json(), encoding="utf-8")
    result = tmp_path / "run.json"
    assert (
        main(["run", str(document), "--scenario", str(scenario_file), "--output", str(result)]) == 0
    )
    assert (
        main(
            [
                "replay",
                str(document),
                "--result",
                str(result),
                "--output",
                str(tmp_path / "replay.json"),
            ]
        )
        == 0
    )


def generic_scenario(parsed, request, initial):
    from app.schemas.simulations import ScenarioProvenance

    variables = {}
    for rule in request.rules:
        for definition in rule.variables:
            variables[key(rule.scope, definition.name)] = SimulationVariable(
                definition=definition, scope=rule.scope, value=initial.get(definition.name)
            )
    return SimulationScenario(
        label="Synthetic generic formal execution",
        rule_request=request,
        initial_state=SimulationState(variables=variables),
        events=[scheduled(E.check, request.rules[0].scope, 0, 0)],
        provenance=ScenarioProvenance(
            kind="synthetic", description="Explicit generic model fixture."
        ),
    )


def test_explicit_precedence_suppresses_no_arbitrary_winner():
    parsed, request = formal_fixture("precedence")
    scenario = generic_scenario(parsed, request, {"eligible": True, "send": None})
    result = run(scenario, parsed.content)
    assert result.status == "completed" and not result.metrics.observed_conflicts
    assert result.final_state.variables[key(request.rules[0].scope, "send")].value is True
    assert any(
        e.reason == "suppressed_by_explicit_precedence"
        for e in result.timeline.entries[0].evaluations
    )


def test_explicit_mapping_executes_constraint_without_inventing_a_value():
    parsed, request = formal_fixture("compatible_bounds")
    scenario = generic_scenario(parsed, request, {"x": 50})
    scenario.mappings = [
        TransitionMapping(
            rule_id=request.rules[0].rule_id,
            assignments=[TransitionAssignment(variable="x", expression=constant(5))],
            event_types=[E.check],
            sources=request.rules[0].sources,
        )
    ]
    result = run(scenario, parsed.content)
    assert result.status == "completed"
    assert result.final_state.variables[key(request.rules[0].scope, "x")].value == 5
    assert result.timeline.entries[0].committed


def test_invalid_fractional_proposal_preserved_without_rounding():
    parsed, request = formal_fixture("compatible_bounds")
    scenario = generic_scenario(parsed, request, {"x": 50})
    scenario.mappings = [
        TransitionMapping(
            rule_id=request.rules[0].rule_id,
            assignments=[
                TransitionAssignment(
                    variable="x", expression=expression("div", constant(5), constant(10))
                )
            ],
            event_types=[E.check],
            sources=request.rules[0].sources,
        )
    ]
    result = run(scenario, parsed.content)
    assert result.status == "partial"
    assert any(p.value == "1/2" for p in result.timeline.entries[0].proposals)
    assert result.timeline.entries[0].violations and not result.timeline.entries[0].committed
    assert result.final_state.variables[key(request.rules[0].scope, "x")].value == 50


def test_preserve_continue_isolates_the_unresolved_scope():
    parsed, scenario = build("conflicting_notifications", customers=2)
    scope = scenario.initial_state.cards[1].scope
    scenario.events.append(
        scheduled(
            E.purchase_completed,
            scope,
            3,
            2,
            transaction_id="other_customer_tx",
            amount_minor=100,
            currency="KZT",
            occurrence_time=3,
            processing_time=3,
            occurrence_period="P1",
            processing_period="P1",
        )
    )
    scenario.configuration.conflict_policy = "preserve_continue"
    result = run(scenario, parsed.content)
    assert result.status == "completed_with_observed_conflicts"
    assert result.metrics.executed_events == 3 and result.metrics.unresolved_transitions == 1
    assert field(result, "spent", 0) == field(result, "spent", 1) == 100
    assert len(result.final_state.transactions) == 2
    assert result.coverage.completed_scenarios == 0


def test_card_state_and_initiation_are_explicit_inputs():
    parsed, scenario = build()
    scope = scenario.initial_state.cards[0].scope
    scenario.events = [
        scheduled(
            E.card_state, scope, 0, 0, updates=[{"variable": "card_status", "value": "blocked"}]
        ),
        scheduled(
            E.purchase_initiated,
            scope,
            1,
            1,
            transaction_id="initiated",
            amount_minor=100,
            currency="KZT",
            occurrence_time=1,
            processing_time=1,
            occurrence_period="P1",
            processing_period="P1",
        ),
    ]
    result = run(scenario, parsed.content)
    assert result.status == "completed" and field(result, "spent") == 0
    assert field(result, "card_status") == "blocked"
    assert not result.final_state.notifications
    assert result.final_state.transactions[0].status == "purchase_initiated"


def test_no_rules_no_events_and_missing_timezone_are_explicit():
    parsed, scenario = build()
    empty = scenario.model_copy(deep=True)
    empty.rule_request.rules = []
    result = run(empty, parsed.content)
    assert result.status == "insufficient_information" and not result.timeline.entries
    empty = scenario.model_copy(update={"events": []}, deep=True)
    assert run(empty, parsed.content).status == "insufficient_information"
    scenario.timezone = None
    assert run(scenario, parsed.content).status == "invalid_scenario"


def test_runtime_failure_preserves_actual_history_and_redacts_exception(monkeypatch):
    import app.simulation.engine as engine

    parsed, scenario = build()
    actual = engine.adapt

    def fail_second(event, *args):
        if event.at == 2:
            raise RuntimeError("synthetic-sensitive-debug-path")
        return actual(event, *args)

    monkeypatch.setattr(engine, "adapt", fail_second)
    result = engine.run(scenario, parsed.content)
    assert result.status == "execution_failed" and result.metrics.executed_events == 1
    assert result.metrics.attempted_events == 2 and field(result, "spent") == 100
    assert "synthetic-sensitive-debug-path" not in result.model_dump_json()


def test_scenario_snapshot_is_not_aliased_and_version_identity_changes():
    parsed, scenario = build()
    before = scenario.model_dump_json()
    result = run(scenario, parsed.content)
    assert scenario.model_dump_json() == before
    original_label = result.scenario.label
    scenario.label = "Changed caller-owned label"
    other = run(scenario, parsed.content)
    assert result.scenario.label == original_label
    assert result.scenario.scenario_id != other.scenario.scenario_id
    assert result.input_identity != other.input_identity


@pytest.mark.parametrize("op", ["and", "or", "not", "implies", "ite"])
def test_boolean_evaluator_cross_checks(op):
    _, request = formal_fixture()
    compiler = Compiler(request.rules)
    node = (
        expression(op, constant(True), constant(False))
        if op not in {"not", "ite"}
        else (
            expression("not", constant(False))
            if op == "not"
            else expression("ite", constant(False), constant(5), constant(10))
        )
    )
    concrete = compute(node, {})
    compiled, _, _ = compiler.compile(node, scope_key(request.rules[0].scope))
    expected = (
        z3.BoolVal(concrete, ctx=compiler.context)
        if type(concrete) is bool
        else (z3.IntVal(concrete, ctx=compiler.context))
    )
    solver = z3.Solver(ctx=compiler.context)
    solver.add(compiled != expected)
    assert solver.check() == z3.unsat


def test_cli_validation_comparison_witness_and_env_guard(tmp_path):
    parsed, scenario = build("refund")
    document, scenario_file, alternative_file = [
        tmp_path / n for n in ("doc.json", "scenario.json", "alt.json")
    ]
    document.write_text(parsed.model_dump_json(), encoding="utf-8")
    scenario_file.write_text(scenario.model_dump_json(), encoding="utf-8")
    alternative = scenario.model_copy(deep=True)
    alternative.label = "Alternative synthetic refund model"
    alternative.banking_policy.refund_accounting = "none"
    alternative_file.write_text(alternative.model_dump_json(), encoding="utf-8")
    result = tmp_path / "run.json"
    assert (
        main(["run", str(document), "--scenario", str(scenario_file), "--output", str(result)]) == 0
    )
    assert (
        main(
            [
                "validate",
                str(document),
                "--scenario",
                str(scenario_file),
                "--output",
                str(tmp_path / "valid.json"),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "compare",
                str(document),
                "--scenario",
                str(scenario_file),
                "--alternative",
                str(alternative_file),
                "--output",
                str(tmp_path / "comparison.json"),
            ]
        )
        == 0
    )
    assert main(["demo", "threshold", "--output", str(tmp_path / "demo.json")]) == 0
    assert main(["demo", "threshold", "--output", str(tmp_path / ".env")]) == 1
    assert (
        main(["run", str(document), "--scenario", str(scenario_file), "--output", str(result)]) == 1
    )
    p, request = formal_fixture("boolean_conflict")
    document.write_text(p.model_dump_json(), encoding="utf-8")
    verification = tmp_path / "verification.json"
    verification.write_text(verify(request, p.content).model_dump_json(), encoding="utf-8")
    assert (
        main(
            [
                "witness",
                str(document),
                "--verification",
                str(verification),
                "--output",
                str(tmp_path / "witness.json"),
            ]
        )
        == 0
    )
