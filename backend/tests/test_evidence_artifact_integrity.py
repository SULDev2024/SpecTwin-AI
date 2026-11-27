"""Reject altered cores, witness pins and review/assumption upgrades."""

import pytest
from app.evidence_verification.engine import run
from app.evidence_verification.fixtures import build


@pytest.mark.parametrize(
    "mutation",
    [
        "core_source",
        "core_requirement",
        "unknown_rule",
        "pin_type",
        "pin_scope",
        "review_upgrade",
        "assumptions",
    ],
)
def test_altered_actual_artifact_is_withheld(mutation):
    parsed, request, context = build("mandatory_boolean")
    verification = context["verifications"][0].model_copy(deep=True)
    witness = verification.conflicts[0]
    if mutation == "core_source":
        witness.core.sources[0].quote = "fabricated core quotation"
    elif mutation == "core_requirement":
        witness.core.requirement_ids = ["wrong_requirement"]
    elif mutation == "unknown_rule":
        witness.rule_ids = ["rule_" + "0" * 32]
    elif mutation == "pin_type":
        from app.schemas.formal import VariableType

        next(iter(witness.triggering_state.values.values())).type = VariableType.integer
    elif mutation == "pin_scope":
        from app.schemas.formal import RuleScope

        next(iter(witness.triggering_state.values.values())).scope = RuleScope(
            kind="entity", card="unrelated"
        )
    elif mutation == "review_upgrade":
        verification.formalization_qualification = "human_reviewed"
    else:
        verification.assumptions = ["undeclared assumption"]
    passport = run(request, parsed.content, verifications=[verification]).passports[0]
    assert passport.decision.status == "verification_incomplete"
    assert not passport.evidence
