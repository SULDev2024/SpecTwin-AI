"""Only explicit FORMAL annotations are extracted; ordinary prose stays unsupported."""

import re

from app.schemas.formal import (
    FormalCondition,
    FormalConstraint,
    FormalExpression,
    FormalizationProvenance,
    FormalRule,
    FormalUnit,
    FormalVariable,
    RuleScope,
    VerificationRequest,
)

ANNOTATION = re.compile(
    r"[A-Za-z]+-\d+: FORMAL global (?P<name>[A-Za-z][A-Za-z0-9_]{0,63}) "
    r"(?P<type>integer|rational|boolean) (?P<unit>dimensionless|count) "
    r"(?P<op><=|>=|==|!=|<|>) (?P<value>true|false|-?\d+(?:\.\d+|/\d+)?)\.?"
)


def formalize(document):
    rules, unsupported = [], []
    for candidate in document.requirements:
        match = ANNOTATION.fullmatch(candidate.original_text.strip())
        if match is None:
            unsupported.append(candidate.candidate_id)
            continue
        data = match.groupdict()
        value = {"true": True, "false": False}.get(data["value"], data["value"])
        variable = FormalVariable(
            name=data["name"], type=data["type"], unit=FormalUnit(kind=data["unit"])
        )
        rules.append(
            FormalRule(
                requirement_id=candidate.candidate_id,
                original_identifier=candidate.explicit_id,
                original_statement=candidate.original_text,
                sources=candidate.sources,
                variables=[variable],
                scope=RuleScope(kind="global"),
                condition=FormalCondition(
                    expression=FormalExpression(op="const", value=True, value_type="boolean")
                ),
                consequence=FormalConstraint(
                    expression=FormalExpression(
                        op={"<=": "le", ">=": "ge", "==": "eq", "!=": "ne", "<": "lt", ">": "gt"}[
                            data["op"]
                        ],
                        args=[
                            FormalExpression(op="var", name=data["name"]),
                            FormalExpression(
                                op="const", value=value, value_type=data["type"], unit=variable.unit
                            ),
                        ],
                    )
                ),
                provenance=FormalizationProvenance(
                    method="deterministic",
                    description="Explicit FORMAL annotation grammar; no natural-language proof.",
                ),
            )
        )
    return VerificationRequest(
        document_id=document.document_id,
        document_fingerprint=document.fingerprint,
        rules=rules,
        unsupported_requirement_ids=unsupported,
    )
