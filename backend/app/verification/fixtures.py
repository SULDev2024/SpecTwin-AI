"""Generic hand-authored synthetic rules; all result values come from the real solver."""

from app.document_processing.engine import parse_document
from app.schemas.formal import (
    FormalCondition,
    FormalConstraint,
    FormalExpression,
    FormalizationProvenance,
    FormalizationStatus,
    FormalRule,
    FormalUnit,
    FormalVariable,
    RuleException,
    RulePrecedence,
    RuleScope,
    VariableDomain,
    VerificationRequest,
)

CASES = (
    "consistent",
    "numeric_conflict",
    "compatible_bounds",
    "boolean_conflict",
    "exclusive",
    "overlap",
    "exception",
    "ambiguous_precedence",
    "precedence",
    "different_scopes",
    "multi_party",
    "unreachable",
    "money",
    "unsupported",
    "invalid_source",
    "malicious",
    "partial_numeric_conflict",
    "temporal",
)


def var(name):
    return FormalExpression(op="var", name=name)


def constant(value, type=None, unit=None, assumption=None):
    return FormalExpression(
        op="const",
        value=value,
        value_type=type
        or (
            "boolean"
            if isinstance(value, bool)
            else "integer"
            if isinstance(value, int)
            else "rational"
        ),
        unit=unit,
        assumption=assumption,
    )


def expression(op, *args):
    return FormalExpression(op=op, args=list(args))


def build(case="consistent", size=2):
    if case not in CASES and case != "generated":
        raise ValueError("Unknown synthetic fixture")
    count = 3 if case == "multi_party" else size if case == "generated" else 2
    descriptions = [
        "The value x shall be between 0 and 100000 and 200000; limits 5 and 10 apply. "
        "Input eligible may be true or false; outcome send may be true or false. "
        "A threshold change is an explicit exception and has explicit precedence. "
        "KZT monetary values are exact: 0.10, 0.20, 0.30; 30 minor units. "
        "Occurrence seconds use UTC unix; event times 0, 5, 10."
        for _ in range(count)
    ]
    parsed = parse_document(
        (
            "# SYNTHETIC formal verification\n\n"
            + "\n\n".join(f"REQ-{i + 1}: {text}" for i, text in enumerate(descriptions))
        ).encode(),
        "synthetic-formal.md",
    )
    candidates = parsed.content.requirements
    scope = RuleScope(kind="global")
    x = FormalVariable(name="x", type="integer")
    eligible = FormalVariable(name="eligible", type="boolean", role="input")
    send = FormalVariable(name="send", type="boolean")
    rules = []
    for i, candidate in enumerate(candidates):
        condition = constant(True)
        variables = [x]
        consequence = expression("le", var("x"), constant(100000 if i == 0 else 200000))
        if case == "numeric_conflict":
            consequence = expression(
                "ge" if i == 0 else "le", var("x"), constant(10 if i == 0 else 5)
            )
        elif case in {
            "boolean_conflict",
            "exclusive",
            "overlap",
            "exception",
            "ambiguous_precedence",
            "precedence",
            "different_scopes",
        }:
            variables = [eligible, send]
            condition = expression("eq", var("eligible"), constant(not (case == "exclusive" and i)))
            consequence = expression("eq", var("send"), constant(i == 0))
        elif case == "multi_party":
            # Every pair is satisfiable; all three together are UNSAT.
            y = FormalVariable(name="y", type="integer")
            variables = [x, y]
            consequence = [
                expression("ge", var("x"), constant(5)),
                expression("ge", var("y"), constant(5)),
                expression("lt", expression("add", var("x"), var("y")), constant(10)),
            ][i]
        elif case == "unreachable":
            variables = [
                FormalVariable(
                    name="x",
                    type="integer",
                    role="input",
                    domain=VariableDomain(minimum="0", maximum="5"),
                ),
                send,
            ]
            condition = expression("gt", var("x"), constant(10))
            consequence = expression("eq", var("send"), constant(i == 0))
        elif case == "money":
            unit = FormalUnit(kind="money_major", currency="KZT")
            variables = [FormalVariable(name="amount", type="rational", unit=unit)]
            consequence = (
                expression(
                    "eq",
                    var("amount"),
                    expression("add", constant("0.10", unit=unit), constant("0.20", unit=unit)),
                )
                if i == 0
                else (expression("eq", var("amount"), constant("0.30", unit=unit)))
            )
        elif case == "partial_numeric_conflict":
            variables = [
                FormalVariable(name="x", type="integer", role="input"),
                FormalVariable(name="y", type="integer"),
            ]
            condition = expression("ge", var("x"), constant(0))
            consequence = (
                expression("ge", var("y"), var("x"))
                if i == 0
                else (expression("le", var("y"), constant(5)))
            )
        elif case == "temporal":
            unit = FormalUnit(
                kind="seconds", temporal_basis="occurrence", timezone="UTC", convention="unix"
            )
            variables = [FormalVariable(name="event", type="integer", unit=unit)]
            consequence = expression(
                "ge" if i == 0 else "le", var("event"), constant(0 if i == 0 else 10, unit=unit)
            )
        elif case == "generated":
            variables = [FormalVariable(name=f"value_{i}", type="integer")]
            consequence = expression("le", var(f"value_{i}"), constant(100000))
        rules.append(
            FormalRule(
                requirement_id=candidate.candidate_id,
                original_identifier=candidate.explicit_id,
                original_statement=candidate.original_text,
                sources=candidate.sources,
                variables=variables,
                condition=FormalCondition(expression=condition),
                consequence=FormalConstraint(expression=consequence),
                scope=scope,
                provenance=FormalizationProvenance(
                    method="synthetic",
                    description="Hand-authored generic SYNTHETIC fixture; not Gemini extraction.",
                ),
            )
        )
    if case == "exception":
        rules[0].condition = FormalCondition(expression=constant(True))
        rules[0].consequence.expression = expression("eq", var("send"), constant(False))
        rules[1].consequence.expression = expression("eq", var("send"), constant(True))
        rules[0].exceptions = [
            RuleException(
                condition=rules[1].condition,
                documented=True,
                rationale="Explicit synthetic exception suspends this rule for eligible state.",
                sources=rules[0].sources,
            )
        ]
    if case in {"precedence", "ambiguous_precedence"}:
        rules[1].precedence = [
            RulePrecedence(
                higher_rule_id=rules[0].rule_id,
                documented=case == "precedence",
                sources=rules[1].sources,
                rationale="Explicit synthetic priority."
                if case == "precedence"
                else "Priority is unresolved; this candidate must not suppress another rule.",
            )
        ]
    if case == "different_scopes":
        rules[0].scope = RuleScope(kind="entity", card="selected_card")
        rules[1].scope = RuleScope(kind="entity", customer="selected_customer")
    if case == "unsupported":
        for rule in rules:
            rule.status = FormalizationStatus.unsupported
            rule.uncertainty = ["Arbitrary natural-language timing is not formalized."]
    if case == "invalid_source":
        rules[0].sources = [rules[0].sources[0].model_copy(update={"quote": "fabricated"})]
    if case == "malicious":
        # Deliberately invalid payload is returned separately; it never enters the compiler.
        return parsed, {"op": "call", "function": "__import__", "args": []}
    request = VerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        rules=rules,
    )
    return parsed, request
