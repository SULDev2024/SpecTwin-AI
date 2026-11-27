"""Offline Z3, restricted compiler, grounding and integration regressions."""

import json
from types import SimpleNamespace

import pytest
import z3
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.document_processing.engine import parse_document
from app.knowledge_graph.construction import build_graph
from app.main import create_app
from app.schemas.formal import (
    FormalConstraint,
    FormalExpression,
    FormalUnit,
    FormalVariable,
    RuleScope,
    VariableDomain,
    VerificationRequest,
    VerificationResult,
)
from app.schemas.formal import (
    SolverStatus as S,
)
from app.schemas.intelligence import IntelligenceSettings
from app.services.verification_cli import main
from app.storage.graphs import GraphStore
from app.storage.intelligence import IntelligenceStore
from app.storage.verifications import VerificationStore
from app.verification.compiler import Compiler, exact, scope_key
from app.verification.fixtures import build, constant, expression, var
from app.verification.formalization import formalize
from app.verification.integration import coordinator_context, overlay, simulation_contract
from app.verification.solver import Outcome, Runner, classify_unknown, verify
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError


@pytest.mark.parametrize(
    "case,status,conflicts",
    [
        ("consistent", S.sat, 0),
        ("numeric_conflict", S.unsat, 1),
        ("compatible_bounds", S.sat, 0),
        ("boolean_conflict", S.sat, 1),
        ("exclusive", S.sat, 0),
        ("overlap", S.sat, 1),
        ("exception", S.sat, 0),
        ("precedence", S.sat, 0),
        ("different_scopes", S.sat, 0),
        ("multi_party", S.unsat, 1),
        ("unreachable", S.sat, 0),
        ("money", S.sat, 0),
        ("temporal", S.sat, 0),
        ("partial_numeric_conflict", S.sat, 1),
    ],
)
def test_actual_solver_fixtures(case, status, conflicts):
    parsed, request = build(case)
    result = verify(request, parsed.content)
    assert result.solver_status == status
    assert len(result.conflicts) == conflicts
    assert result.metrics.solver_queries > 0
    assert result.metrics.solver_seconds > 0
    assert result.live_requests == 0
    assert all(v == "source_grounded" for v in result.rule_statuses.values())
    assert result.formalization_qualification == "source_grounded_candidate"
    assert not result.coverage.exhaustive_semantic_verification
    if status == S.unsat:
        assert result.core and result.core.original_tracked_ids
        assert result.assignment is None
    else:
        assert result.assignment is not None


def test_actual_trigger_and_conditional_sat_distinction():
    parsed, request = build("boolean_conflict")
    result = verify(request, parsed.content)
    assert result.solver_status == S.sat
    assert "inconsistent" in result.formal_status
    witness = result.conflicts[0]
    assert {v.name: v.value for v in witness.triggering_state.values.values()} == {"eligible": True}
    assert len(witness.core.rule_ids) == 2
    assert witness.core.subset_minimal
    assert not witness.core.minimum_cardinality_claimed
    assert set(witness.core.requirement_ids) == {r.requirement_id for r in request.rules}


def test_partial_numeric_conflict_uses_actual_trigger():
    parsed, request = build("partial_numeric_conflict")
    result = verify(request, parsed.content)
    assert result.solver_status == S.sat
    values = {v.name: v.value for v in result.conflicts[0].triggering_state.values.values()}
    assert values["x"] > 5
    assert "y" not in values
    assert result.conflicts[0].core.trigger_constraints


def test_multi_party_core_no_pairwise_fabrication():
    parsed, request = build("multi_party")
    result = verify(request, parsed.content)
    assert len(result.core.rule_ids) == 3
    assert len(result.conflicts[0].core.rule_ids) == 3
    for a, b in [(0, 1), (0, 2), (1, 2)]:
        subset = request.model_copy(update={"rules": [request.rules[a], request.rules[b]]})
        checked = verify(subset, parsed.content)
        assert checked.solver_status == S.sat and not checked.conflicts


@pytest.mark.parametrize(
    "case,formal_status",
    [
        ("unsupported", "unsupported_formalization"),
        ("invalid_source", "invalid_formalization"),
        ("ambiguous_precedence", "clarification_required_partial_model"),
    ],
)
def test_unsupported_invalid_and_ambiguous(case, formal_status):
    parsed, request = build(case)
    result = verify(request, parsed.content)
    assert result.formal_status == formal_status
    assert result.issues
    assert not result.conflicts
    if case != "ambiguous_precedence":
        assert result.metrics.solver_queries == 0 and result.solver_status == S.not_run


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "call", "function": "__import__"},
        {"op": "eval", "value": "1+1"},
        {"op": "import", "name": "os"},
        {"op": "var", "name": "x.__class__"},
        {"op": "eq", "args": []},
        {"op": "const", "value": 0.1, "value_type": "rational"},
        {"op": "const", "value": True, "value_type": "integer", "code": "print('bad')"},
        {"op": "var", "name": "x", "value": "unexpected"},
    ],
)
def test_malicious_or_malformed_ast_rejected(payload):
    with pytest.raises(ValidationError):
        FormalExpression.model_validate(payload)


@pytest.mark.parametrize(
    "value", ["NaN", "Infinity", "1/0", "1e100", "__import__('os')", "9" * 81, True, 0.1]
)
def test_exact_numbers_reject_invalid_values(value):
    with pytest.raises(ValueError):
        exact(value)


@pytest.mark.parametrize(
    "change",
    [
        "undefined",
        "type",
        "unit",
        "currency",
        "multiply",
        "divide",
        "zero",
        "integer_fraction",
        "constant_type",
    ],
)
def test_compiler_rejects_unsafe_or_incompatible_expressions(change):
    parsed, request = build()
    rule = request.rules[0]
    if change == "undefined":
        value = expression("eq", var("unknown"), constant(5))
    elif change == "type":
        value = expression("and", var("x"), constant(True))
    elif change in {"unit", "currency"}:
        value = expression(
            "eq",
            var("x"),
            constant(
                5,
                unit=FormalUnit(
                    kind="count" if change == "unit" else "money_minor",
                    currency=None if change == "unit" else "USD",
                ),
            ),
        )
    elif change == "multiply":
        value = expression("eq", expression("mul", var("x"), var("x")), constant(5))
    elif change == "divide":
        value = expression("eq", expression("div", var("x"), var("x")), constant(5))
    elif change == "zero":
        value = expression("eq", expression("div", var("x"), constant(0)), constant(5))
    elif change == "integer_fraction":
        value = expression("eq", var("x"), constant("0.10", type="integer"))
    else:
        value = expression("eq", var("x"), constant(True, type="integer"))
    rule.consequence.expression = value
    result = verify(request, parsed.content)
    assert result.formal_status == "invalid_formalization"
    assert result.metrics.solver_queries == 0


def test_exact_money_and_unconstrained_assignments():
    parsed, request = build("money")
    request.rules[0].variables.append(FormalVariable(name="unused", type="boolean"))
    result = verify(request, parsed.content)
    assert result.solver_status == S.sat
    amounts = [v for v in result.assignment.values.values() if v.name == "amount"]
    assert len(amounts) == 1 and amounts[0].value == "3/10"
    assert amounts[0].unit.currency == "KZT"
    assert any(n.endswith(":unused") for n in result.assignment.unassigned)
    assert not any(v.model_completion for v in result.assignment.values.values())


def test_assumption_gate_and_review_policy():
    parsed, request = build()
    rule = request.rules[0]
    rule.consequence.expression.args[1] = constant(
        777, assumption="Synthetic scenario constant 777"
    )
    blocked = verify(request, parsed.content)
    assert blocked.formal_status == "invalid_formalization"
    rule.assumptions = ["Synthetic scenario constant 777"]
    blocked = verify(request, parsed.content)
    assert rule.rule_id in blocked.coverage.skipped_rule_ids
    request.allow_assumptions = True
    admitted = verify(request, parsed.content)
    assert admitted.solver_status == S.sat
    assert admitted.formalization_qualification == "assumption_dependent"
    request.policy = "human_reviewed_only"
    checked = verify(request, parsed.content)
    assert checked.solver_status == S.not_run
    for rule in request.rules:
        rule.provenance.human_reviewed = True
        rule.provenance.reviewer = "synthetic-review-attribution-test"
    assert verify(request, parsed.content).solver_status == S.sat


def test_source_and_requirement_ownership():
    parsed, request = build()
    other, _ = build("generated", size=3)
    for change in ["fingerprint", "document", "requirement", "original", "source"]:
        copied = request.model_copy(deep=True)
        if change == "fingerprint":
            copied.document_fingerprint = "0" * 64
        elif change == "document":
            copied.document_id = other.content.document_id
        elif change == "requirement":
            copied.rules[0].requirement_id = "unknown"
        elif change == "original":
            copied.rules[0].original_statement = "Interpreted replacement"
        else:
            copied.rules[0].sources = [other.content.requirements[0].sources[0]]
        result = verify(copied, parsed.content)
        assert result.solver_status == S.not_run and result.formal_status == "invalid_formalization"


@pytest.mark.parametrize("limit", ["depth", "nodes", "variables", "rules"])
def test_configurable_complexity_limits(limit):
    parsed, request = build("boolean_conflict")
    if limit == "depth":
        request.configuration.max_expression_depth = 1
    elif limit == "nodes":
        request.configuration.max_expression_nodes = 1
    elif limit == "variables":
        request.configuration.max_variables = 1
    else:
        request.configuration.max_rules = 1
    result = verify(request, parsed.content)
    assert result.formal_status == "invalid_formalization"
    assert result.metrics.solver_queries == 0


@pytest.mark.parametrize(
    "reason,status",
    [
        ("timeout", S.timeout),
        ("canceled", S.unknown),
        ("max. resource limit exceeded", S.unknown),
        ("incomplete quantifiers", S.unknown),
    ],
)
def test_unknown_classification(reason, status):
    assert classify_unknown(reason) == status


def test_solver_unknown_not_converted_to_sat(monkeypatch):
    parsed, request = build()
    # Explicit intercepted solver outcome to verify unknown propagation, not a real solver claim.
    monkeypatch.setattr(Runner, "query", lambda *args: Outcome(S.unknown, "synthetic_unknown"))
    result = verify(request, parsed.content)
    assert result.solver_status == S.unknown
    assert result.assignment is None and result.core is None
    assert result.formal_status == "solver_unknown"


def test_timeout_and_real_budget_limits(monkeypatch):
    parsed, request = build()
    request.configuration.max_queries = 1
    result = verify(request, parsed.content)
    assert result.metrics.solver_queries == 1
    assert result.metrics.query_budget_exhausted
    assert not result.coverage.conflict_search_complete
    monkeypatch.setattr(Runner, "query", lambda *args: Outcome(S.timeout, "synthetic_timeout"))
    result = verify(request, parsed.content)
    assert result.solver_status == S.timeout and result.assignment is None


def test_actual_resource_limit_is_reported():
    parsed, request = build("multi_party")
    request.configuration.resource_limit = 1
    result = verify(request, parsed.content)
    assert result.solver_status == S.unknown and result.reason_unknown
    assert result.assignment is None


def test_core_minimization_budget_is_honest():
    parsed, request = build("numeric_conflict")
    request.configuration.minimize_core_checks = 0
    result = verify(request, parsed.content)
    assert not result.core.subset_minimal
    assert result.core.tracked_ids == result.core.original_tracked_ids


def test_reachability_redundancy_and_implication():
    parsed, request = build("unreachable")
    result = verify(request, parsed.content)
    assert all(c.status == S.unsat for c in result.checks if c.operation == "reachability")
    parsed, request = build("compatible_bounds")
    request.additional_checks = True
    result = verify(request, parsed.content)
    redundant = next(
        c
        for c in result.checks
        if c.operation == "redundancy" and c.rule_ids == [request.rules[1].rule_id]
    )
    assert redundant.status == S.unsat
    assert any(c.operation == "implication" and c.status == S.unsat for c in result.checks)


def test_permissions_do_not_become_obligations():
    parsed, request = build("boolean_conflict")
    request.rules[0].modality = "permitted"
    result = verify(request, parsed.content)
    assert result.solver_status == S.sat and not result.conflicts
    request.rules[1].modality = "permitted"
    assert verify(request, parsed.content).formal_status == "unsupported_verification"


def test_scope_ambiguity_and_precedence_cycle():
    parsed, request = build("boolean_conflict")
    request.rules[0].scope = RuleScope(kind="ambiguous")
    result = verify(request, parsed.content)
    assert not result.conflicts and result.coverage.skipped_rule_ids
    parsed, request = build("precedence")
    p = (
        request.rules[1]
        .precedence[0]
        .model_copy(update={"higher_rule_id": request.rules[1].rule_id})
    )
    request.rules[0].precedence = [p]
    assert verify(request, parsed.content).formal_status == "invalid_formalization"


def test_initial_state_and_domain_core_mapping():
    parsed, request = build("boolean_conflict")
    request.initial_constraints = [
        FormalConstraint(
            constraint_id="initial_eligibility",
            scope=request.rules[0].scope,
            expression=expression("eq", var("eligible"), constant(False)),
            sources=request.rules[0].sources,
        )
    ]
    assert not verify(request, parsed.content).conflicts
    request.initial_constraints[0].expression = expression("eq", var("send"), constant(False))
    assert verify(request, parsed.content).formal_status == "invalid_formalization"
    parsed, request = build()
    for rule in request.rules:
        rule.variables[0].domain = VariableDomain(minimum="10", maximum="5")
    result = verify(request, parsed.content)
    assert result.solver_status == S.unsat and result.core.domain_constraints
    assert not result.core.rule_ids


@given(st.integers(min_value=-100, max_value=100), st.integers(min_value=-100, max_value=100))
@settings(max_examples=30, deadline=None)
def test_integer_interval_property(low, high):
    parsed = parse_document(
        (
            f"REQ-1: FORMAL global x integer dimensionless >= {low}\n\n"
            f"REQ-2: FORMAL global x integer dimensionless <= {high}"
        ).encode(),
        "synthetic-interval.md",
    )
    request = formalize(parsed.content)
    request.configuration.max_queries = 1
    result = verify(request, parsed.content)
    assert result.solver_status == (S.sat if low <= high else S.unsat)


def test_explicit_annotation_and_unstructured_boundaries():
    parsed = parse_document(
        b"REQ-1: FORMAL global x rational dimensionless == 0.10\n\n"
        b"REQ-2: The system should be fast.",
        "synthetic.md",
    )
    request = formalize(parsed.content)
    assert len(request.rules) == 1 and len(request.unsupported_requirement_ids) == 1
    assert verify(request, parsed.content).solver_status == S.sat


def test_persistence_identity_overlay_and_historical_graph(tmp_path):
    parsed, request = build("numeric_conflict")
    intelligence = IntelligenceStore(tmp_path, IntelligenceSettings())
    documents = SimpleNamespace(get=lambda _: parsed)
    graph_store = GraphStore(intelligence, documents)
    graph = graph_store.save(build_graph(parsed.content, mode="synthetic"))
    before = graph.model_dump_json()
    request.graph_id = graph.graph_id
    store = VerificationStore(intelligence, documents)
    result = store.run(request)
    assert result.overlay and result.overlay.associations
    assert graph_store.get(graph.graph_id).model_dump_json() == before
    assert store.get(result.verification_id) == result
    assert store.list()[0]["verification_id"] == result.verification_id
    assert coordinator_context(result)["core"]
    assert simulation_contract(result)["simulation_executed"] is False
    changed = request.model_copy(deep=True)
    changed.configuration.timeout_ms = 100
    assert store.run(changed).verification_id != result.verification_id
    with intelligence.connection() as db:
        assert db.execute("SELECT count(*) FROM verification_overlays").fetchone()[0] == 2
        db.execute("UPDATE verifications SET body='{}'")
    with pytest.raises(DocumentError):
        store.get(result.verification_id)


def test_cross_document_graph_overlay_rejected():
    parsed, request = build()
    other, _ = build("generated", size=3)
    with pytest.raises(ValueError):
        overlay(verify(request, parsed.content), build_graph(other.content))


def test_api_offline_typed_endpoints_and_limits(tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("Provider must never be initialized")

    config = Settings(
        _env_file=None,
        gemini_api_key="",
        app_env="test",
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "ai",
    )
    client = TestClient(create_app(config, ai_client_factory=forbidden))
    content = (
        b"REQ-1: FORMAL global x integer count >= 10\n\nREQ-2: FORMAL global x integer count <= 5"
    )
    data = client.post("/api/v1/documents/upload", files={"file": ("synthetic.md", content)}).json()
    from app.schemas.documents import ParsedDocument

    parsed = ParsedDocument.model_validate(data["document"])
    request = formalize(parsed.content).model_dump(mode="json")
    graph_response = client.post("/api/v1/graphs", json={"document_id": request["document_id"]})
    request["graph_id"] = graph_response.json()["graph_id"]
    response = client.post("/api/v1/verifications/validate", json=request)
    assert response.status_code == 200 and response.json()["solver_executed"] is False
    response = client.post("/api/v1/verifications", json=request)
    assert response.status_code == 201 and response.json()["solver_status"] == "unsat"
    overlays = client.get("/api/v1/graphs/" + request["graph_id"] + "/verifications")
    assert overlays.status_code == 200 and len(overlays.json()) == 1
    root = "/api/v1/verifications/" + response.json()["verification_id"]
    for suffix in [
        "",
        "/rules",
        "/conflicts",
        "/witnesses",
        "/core",
        "/assignment",
        "/coverage",
        "/metrics",
        "/export",
        "/coordinator",
        "/simulation-contract",
        "/overlay",
    ]:
        assert client.get(root + suffix).status_code == 200
    assert client.get("/api/v1/verifications").status_code == 200
    assert client.get("/api/v1/verifications/../../invalid").status_code == 404
    assert client.get("/api/v1/verifications/invalid").status_code == 404
    assert client.get(root + "/rules?limit=0").status_code == 422
    request["rules"][0]["condition"]["expression"] = {"op": "call", "name": "__import__"}
    assert client.post("/api/v1/verifications", json=request).status_code == 422
    assert client.post("/api/v1/verifications", content=b" " * 2_000_001).status_code == 413


@pytest.mark.parametrize(
    "command",
    [
        "status",
        "rules",
        "core",
        "witnesses",
        "assignments",
        "coverage",
        "metrics",
        "export",
        "coordinator",
        "simulation-contract",
    ],
)
def test_cli_retrieval_offline(tmp_path, command):
    parsed, request = build("numeric_conflict")
    path, output = tmp_path / "result.json", tmp_path / "output.json"
    path.write_text(verify(request, parsed.content).model_dump_json(), encoding="utf-8")
    assert main([command, str(path), "--output", str(output)]) == 0
    assert json.loads(output.read_bytes()) is not None or command == "assignments"


def test_cli_run_validate_formalize_demo(tmp_path):
    parsed, request = build()
    document, rules, output = [tmp_path / n for n in ("doc.json", "request.json", "result.json")]
    document.write_text(parsed.model_dump_json(), encoding="utf-8")
    rules.write_text(request.model_dump_json(), encoding="utf-8")
    for command in ["validate", "run"]:
        assert main([command, str(document), "--rules", str(rules), "--output", str(output)]) == 0
    assert main(["formalize", str(document), "--output", str(output)]) == 0
    assert main(["demo", "numeric_conflict", "--output", str(output)]) == 0
    assert VerificationResult.model_validate_json(output.read_bytes()).solver_status == S.unsat
    assert main(["demo", "malicious", "--output", str(output)]) == 1
    assert main(["demo", "consistent", "--output", str(tmp_path / ".env")]) == 1


@pytest.mark.parametrize(
    "op",
    [
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "and",
        "or",
        "not",
        "implies",
        "ite",
        "add",
        "sub",
        "mul",
        "div",
    ],
)
def test_allowlisted_operator_compilation(op):
    _, request = build()
    compiler = Compiler(request.rules)
    scope = scope_key(request.rules[0].scope)
    numeric = (
        expression(op, constant(5), constant(10))
        if op in {"eq", "ne", "lt", "le", "gt", "ge", "add", "sub", "mul", "div"}
        else None
    )
    node = numeric or (
        expression("not", constant(False))
        if op == "not"
        else expression("ite", constant(True), constant(5), constant(10))
        if op == "ite"
        else expression(op, constant(True), constant(False))
    )
    value, _, _ = compiler.compile(node, scope)
    solver = z3.Solver(ctx=compiler.context)
    # Independently calculated exact results from literals 5 and 10.
    expected = {
        "eq": False,
        "ne": True,
        "lt": True,
        "le": True,
        "gt": False,
        "ge": False,
        "and": False,
        "or": True,
        "not": True,
        "implies": False,
        "ite": 5,
        "add": 15,
        "sub": -5,
        "mul": 50,
        "div": "1/2",
    }[op]
    expected_z3 = (
        z3.BoolVal(expected, ctx=compiler.context)
        if type(expected) is bool
        else z3.RealVal(str(expected), ctx=compiler.context)
    )
    solver.add(value != expected_z3)
    assert solver.check() == z3.unsat


@pytest.mark.parametrize("period", [False, True])
def test_finite_enumerations_and_explicit_periods(period):
    parsed = parse_document(
        b"REQ-1: status active inactive; period Jan Feb UTC calendar_month.\n\n"
        b"REQ-2: status active inactive; period Jan Feb UTC calendar_month.",
        "synthetic-enum.md",
    )
    _, template = build()
    unit = (
        FormalUnit(enumeration="state")
        if not period
        else FormalUnit(
            kind="period", enumeration="months", timezone="UTC", convention="calendar_month"
        )
    )
    members = ["Jan", "Feb"] if period else ["active", "inactive"]
    rules = []
    for i, candidate in enumerate(parsed.content.requirements):
        rule = template.rules[i].model_copy(deep=True)
        rule.requirement_id = candidate.candidate_id
        rule.original_identifier = candidate.explicit_id
        rule.original_statement = candidate.original_text
        rule.sources = candidate.sources
        rule.variables = [
            FormalVariable(
                name="state", type="enum", unit=unit, domain=VariableDomain(values=members)
            )
        ]
        rule.consequence.expression = expression(
            "eq", var("state"), constant(members[i], type="enum", unit=unit)
        )
        rules.append(rule)
    request = VerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        rules=rules,
    )
    result = verify(request, parsed.content)
    assert result.solver_status == S.unsat and len(result.core.rule_ids) == 2


def test_temporal_basis_and_missing_calendar_rejected():
    with pytest.raises(ValidationError):
        FormalUnit(kind="seconds", temporal_basis="occurrence")
    with pytest.raises(ValidationError):
        FormalUnit(kind="period", enumeration="months")
    parsed, request = build("temporal")
    request.rules[0].consequence.expression.args[1].unit.temporal_basis = "processing"
    assert verify(request, parsed.content).formal_status == "invalid_formalization"


def test_inclusive_exclusive_boundary():
    parsed = parse_document(
        b"REQ-1: FORMAL global x integer count >= 10\n\nREQ-2: FORMAL global x integer count <= 10",
        "synthetic-boundary.md",
    )
    request = formalize(parsed.content)
    assert verify(request, parsed.content).solver_status == S.sat
    request.rules[1].consequence.expression.op = __import__(
        "app.schemas.formal", fromlist=["Operator"]
    ).Operator.lt
    result = verify(request, parsed.content)
    assert result.solver_status == S.unsat


def test_persisted_version_invalidation_without_solver_rerun(tmp_path, monkeypatch):
    parsed, request = build()
    documents = SimpleNamespace(get=lambda _: parsed)
    store = VerificationStore(IntelligenceStore(tmp_path, IntelligenceSettings()), documents)
    result = store.run(request)
    monkeypatch.setattr(
        Runner,
        "query",
        lambda *a: (_ for _ in ()).throw(AssertionError("Retrieval must not run a solver")),
    )
    assert store.get(result.verification_id) == result
    changed = parsed.model_copy(deep=True)
    changed.content.fingerprint = "0" * 64
    documents.get = lambda _: changed
    with pytest.raises(DocumentError):
        store.get(result.verification_id)


def test_input_identity_stable_and_executions_distinct():
    parsed, request = build()
    a, b = verify(request, parsed.content), verify(request, parsed.content)
    assert a.input_identity == b.input_identity
    assert a.verification_id != b.verification_id
    request.configuration.timeout_ms += 1
    assert verify(request, parsed.content).input_identity != a.input_identity


def test_graph_finding_and_investigation_provenance_preserved():
    from pathlib import Path

    from app.schemas.documents import ParsedDocument
    from app.schemas.formal import FormalCondition, FormalRule
    from app.schemas.investigations import InvestigationResult

    folder = Path("docs/artifacts/stage-04")
    parsed = ParsedDocument.model_validate_json(
        (folder / "synthetic-limits.parsed.json").read_bytes()
    )
    investigation = InvestigationResult.model_validate(
        json.loads((folder / "limits.json").read_bytes())["investigation"]
    )
    graph = build_graph(parsed.content, mode="synthetic", investigation=investigation)
    snapshot = graph.model_dump_json()
    _, template = build()
    rules = []
    for i, requirement in enumerate(investigation.analysis.requirements):
        data = template.rules[i].model_dump(mode="json", exclude={"rule_id"})
        data.update(
            requirement_id=requirement.requirement_id,
            original_identifier=requirement.original_identifier,
            original_statement=requirement.original_source_text,
            sources=[e.reference.model_dump(mode="json") for e in requirement.evidence],
        )
        rule = FormalRule.model_validate(data)
        rule.variables = [
            FormalVariable(name="amount", type="integer", role="input"),
            FormalVariable(name="approved", type="boolean"),
        ]
        rule.condition = FormalCondition(
            expression=expression(
                "gt" if i == 0 else "le", var("amount"), constant(100 if i == 0 else 200)
            )
        )
        rule.consequence.expression = expression("eq", var("approved"), constant(i == 1))
        rules.append(rule)
    request = VerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        graph_id=graph.graph_id,
        rules=rules,
        investigation_id=investigation.investigation_id,
    )
    result = verify(request, parsed.content, graph=graph, investigation=investigation)
    result.overlay = overlay(result, graph)
    assert result.solver_status == S.sat and result.conflicts
    assert any(
        a["node_id"] == n.node_id
        for a in result.overlay.associations
        for n in graph.nodes
        if n.type == "DefectFinding"
    )
    assert graph.model_dump_json() == snapshot
    assert graph.metadata.input_provenance["investigation"]["accepted_findings"]
    assert result.overlay.semantic_correctness == "not_independently_verified"


def test_constraint_limit_and_parallel_private_contexts():
    from concurrent.futures import ThreadPoolExecutor

    parsed, request = build("numeric_conflict")
    limited = request.model_copy(deep=True)
    limited.configuration.max_constraints = 1
    assert verify(limited, parsed.content).formal_status == "invalid_formalization"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: verify(request, parsed.content), range(4)))
    assert all(r.solver_status == S.unsat and r.conflicts for r in results)


@pytest.mark.parametrize("token", ["1,000", "0,30", "100 000", "2026-11-26", "−5"])
def test_ambiguous_numeric_not_split_into_grounding_constants(token):
    from app.verification.validation import numeric_literals

    assert numeric_literals(token) == set()


def test_actual_core_prioritized_before_exhaustive_inventory():
    parsed, request = build("generated", size=24)
    last = request.rules[-1]
    last.variables = [FormalVariable(name="value_0", type="integer")]
    last.consequence.expression = expression("ge", var("value_0"), constant(200000))
    request.configuration.max_queries = 16
    result = verify(request, parsed.content)
    assert result.solver_status == S.unsat and result.core
    assert result.conflicts and len(result.conflicts[0].core.rule_ids) == 2
    assert result.metrics.query_budget_exhausted
