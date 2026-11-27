"""Negative approval, split/removal, stale artifacts and adversarial input boundaries."""

import pytest
from app.corrections.engine import eligibility
from app.corrections.fixtures import approve, fixture
from app.document_processing.common import DocumentError
from app.schemas.corrections import ClarificationAnswer, HumanReview, RevisionPatch
from pydantic import ValidationError


@pytest.mark.parametrize("case", ["duplicate", "incorrect_quote", "fabricated_source"])
def test_rejected_or_duplicate_cannot_be_approved(tmp_path, case):
    _, service, w, _ = fixture(tmp_path, case)
    with pytest.raises(DocumentError):
        approve(service, w)
    assert not service.store.get(w.correction_id).approval


@pytest.mark.parametrize("case", ["empty_custom", "question", "alternative", "provenance"])
def test_invalid_clarification_does_not_mutate_workspace(tmp_path, case):
    _, service, w, _ = fixture(tmp_path)
    value = dict(
        expected_sequence=w.sequence,
        question_id=w.questions[0].question_id,
        disposition="custom",
        text="",
        reviewer="fixture",
        provenance="synthetic_fixture",
    )
    if case == "question":
        value.update(question_id="unknown", text="answer")
    elif case == "alternative":
        value.update(disposition="alternative", alternative_id="unknown", text="answer")
    elif case == "provenance":
        value.update(provenance="human_authored", text="answer")
    with pytest.raises(DocumentError):
        service.answer(w.correction_id, ClarificationAnswer(**value))
    assert service.store.get(w.correction_id).sequence == w.sequence


def test_empty_approval_and_changed_approved_patch_are_refused(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    with pytest.raises(DocumentError):
        service.review(
            w.correction_id,
            HumanReview(
                expected_sequence=w.sequence,
                action="approve",
                reviewer="fixture",
                rationale="No text supplied",
                provenance="synthetic_fixture",
            ),
        )
    w = approve(service, w)
    expected = w.sequence
    w.patches[0].replacement = ["Changed after review"]
    w.sequence += 1
    service.store.save(w, expected)
    with pytest.raises(DocumentError) as exc:
        service.apply(w.correction_id, w.sequence)
    assert exc.value.code == "approval_mismatch"


@pytest.mark.parametrize(
    "operation,replacement",
    [("split", ["First explicit behavior", "Second explicit behavior"]), ("remove", [])],
)
def test_split_and_removal_require_explicit_approval_and_retain_history(
    tmp_path, operation, replacement
):
    _, service, w, _ = fixture(tmp_path)
    target = w.proposal.requirement_ids[0]
    patch = RevisionPatch(
        operation=operation,
        requirement_id=target,
        expected_text=w.base_requirements[target],
        expected_version=w.base_version,
        replacement=replacement,
        rationale="Explicit synthetic operation",
    )
    request = HumanReview(
        expected_sequence=w.sequence,
        action="approve",
        reviewer="fixture",
        rationale="Explicit fixture scope",
        provenance="synthetic_fixture",
        patches=[patch],
        approve_substantive=True,
        approve_removal=False,
    )
    if operation == "remove":
        with pytest.raises(DocumentError):
            service.review(w.correction_id, request)
        request.approve_removal = True
    w = service.review(w.correction_id, request)
    w = service.apply(w.correction_id, w.sequence)
    assert w.revision.changes[0].before == patch.expected_text
    assert w.revision.changes[0].after == replacement
    assert w.plan.changed_source_ids and w.plan.unchanged_text_requirement_ids
    assert w.passport.passport_id in w.plan.stale_artifacts
    assert not w.plan.reusable_artifacts


@pytest.mark.parametrize(
    "data",
    [
        dict(operation="split", replacement=["Only one"]),
        dict(operation="remove", replacement=["Unexpected text"]),
        dict(operation="replace", replacement=[""]),
    ],
)
def test_invalid_operation_shapes(data):
    with pytest.raises(ValidationError):
        RevisionPatch(
            requirement_id="r",
            expected_text="Before",
            expected_version="0" * 64,
            rationale="Fixture",
            **data,
        )


def test_unsupported_formalization_eligibility_is_not_model_support(tmp_path):
    _, _, w, _ = fixture(tmp_path)
    passport = w.passport.model_copy(deep=True)
    passport.decision.status = "insufficient_evidence"
    passport.decision.dimensions["formalization_quality"] = "unsupported"
    value = eligibility(passport)
    assert value.kind == "unsupported_formalization"
    assert value.draft_allowed and not value.application_allowed_without_review


def test_safe_editorial_template_never_approves_business_meaning(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    w = service.editorial(w.correction_id, w.sequence)
    assert w.proposal.alternatives and not w.approval
    alternative = w.proposal.alternatives[-1]
    assert alternative.provenance.method == "deterministic"
    assert all(
        wording == w.proposal.original_text[r].strip() for r, wording in alternative.wording.items()
    )


def test_malicious_formal_code_never_reaches_execution():
    from app.schemas.formal import FormalExpression

    with pytest.raises(ValidationError):
        FormalExpression.model_validate(dict(op="call", function="__import__", args=[]))
