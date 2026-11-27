"""Synthetic SpecFlow state, approval, source/version and persistence regression."""

import copy

import pytest
from app.corrections.engine import CorrectionService
from app.corrections.fixtures import approve, fixture
from app.corrections.revisions import diff
from app.document_processing.common import DocumentError
from app.schemas.corrections import (
    AlternativeRequest,
    ClarificationAnswer,
    CorrectionAlternative,
    CorrectionProvenance,
    HumanReview,
    RevalidationInput,
    RevisionPatch,
)
from app.services.analysis_cli import main as cli
from hypothesis import given
from hypothesis import strategies as st


@pytest.mark.parametrize(
    "case,kind,allowed",
    [
        ("ambiguity", "supported_defect", True),
        ("missing_information", "supported_defect", True),
        ("missing_semantic_inference", "unresolved_semantics", True),
        ("partial_support", "partially_supported_defect", True),
        ("duplicate", "duplicate_finding", False),
        ("fabricated_source", "rejected_finding", False),
        ("incorrect_quote", "rejected_finding", False),
    ],
)
def test_eligibility_preserves_actual_passport(tmp_path, case, kind, allowed):
    _, service, w, _ = fixture(tmp_path, case)
    assert w.eligibility.kind == kind and w.eligibility.draft_allowed == allowed
    assert w.passport.decision.status == w.eligibility.original_passport_status
    assert not w.approval and not w.proposal.proposed_text
    assert bool(w.questions) == allowed
    assert service.store.get(w.correction_id).finding == w.finding
    assert any(e.kind == "eligibility_assessed" for e in w.audit)


def test_apply_requires_exact_local_explicit_approval_and_retains_original(tmp_path):
    parsed, service, w, _ = fixture(tmp_path)
    original = parsed.model_dump_json()
    with pytest.raises(DocumentError, match="approval"):
        service.apply(w.correction_id, w.sequence)
    w = approve(service, w)
    assert not w.approval.organizational_authority_verified
    assert w.approval.reviewer == "synthetic-reviewer"
    before = copy.deepcopy(w.base_requirements)
    w = service.apply(w.correction_id, w.sequence)
    assert w.status == "revalidation_pending" and w.revision.parent_version == w.base_version
    assert w.revision.requirements != before and parsed.model_dump_json() == original
    assert w.derived_document.content.fingerprint != parsed.content.fingerprint
    assert (
        service.store.versions(parsed.content.document_id)[0]["revision_id"]
        == w.revision.revision_id
    )
    with pytest.raises(DocumentError):
        service.apply(w.correction_id, w.sequence)
    history = service.store.history(w.correction_id)
    assert len(history) == 3 and history[0].status == "awaiting_clarification"


@pytest.mark.parametrize(
    "action,state",
    [
        ("accept", "under_review"),
        ("reject", "rejected"),
        ("request_clarification", "awaiting_clarification"),
        ("defer", "deferred"),
        ("withdraw", "withdrawn"),
        ("submit", "under_review"),
    ],
)
def test_review_transitions_and_accept_is_not_approval(tmp_path, action, state):
    _, service, w, _ = fixture(tmp_path)
    w = service.review(
        w.correction_id,
        HumanReview(
            expected_sequence=w.sequence,
            action=action,
            reviewer="synthetic-reviewer",
            rationale="Explicit fixture action",
            provenance="synthetic_fixture",
        ),
    )
    assert w.status == state and w.approval is None
    with pytest.raises(DocumentError):
        service.apply(w.correction_id, w.sequence)


@pytest.mark.parametrize(
    "disposition,state",
    [
        ("custom", "clarification_received"),
        ("unresolved", "awaiting_clarification"),
        ("defer", "deferred"),
    ],
)
def test_clarification_custom_unresolved_and_resume(tmp_path, disposition, state):
    _, service, w, _ = fixture(tmp_path)
    resumed = CorrectionService(service.documents, service.intelligence)
    w = resumed.answer(
        w.correction_id,
        ClarificationAnswer(
            expected_sequence=w.sequence,
            question_id=w.questions[0].question_id,
            disposition=disposition,
            text="Fixture answer",
            reviewer="supplied-fixture-reviewer",
            provenance="synthetic_fixture",
        ),
    )
    assert w.status == state and w.answers[-1].reviewer == "supplied-fixture-reviewer"
    assert w.answers[-1].text == "Fixture answer" and not w.approval


def test_alternative_selection_and_specific_numerical_consent(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    target = w.proposal.requirement_ids[0]
    alternative = CorrectionAlternative(
        wording={target: "The value shall be 77."},
        intended_behavior="Synthetic explicit limit",
        assumptions=["Reviewer policy choice"],
        sources=w.proposal.sources,
        provenance=CorrectionProvenance(method="synthetic_fixture", author="fixture-author"),
    )
    w = service.add_alternative(
        w.correction_id, AlternativeRequest(expected_sequence=w.sequence, alternative=alternative)
    )
    with pytest.raises(DocumentError):
        service.review(
            w.correction_id,
            HumanReview(
                expected_sequence=w.sequence,
                action="approve",
                reviewer="fixture",
                rationale="Approve",
                alternative_id=w.proposal.alternatives[0].alternative_id,
                provenance="synthetic_fixture",
            ),
        )
    w = service.review(
        w.correction_id,
        HumanReview(
            expected_sequence=w.sequence,
            action="approve",
            reviewer="fixture",
            rationale="Explicitly choose new numeric policy",
            approve_substantive=True,
            alternative_id=w.proposal.alternatives[0].alternative_id,
            provenance="synthetic_fixture",
        ),
    )
    assert w.status == "approved" and w.diffs[0].change_kind == "substantive"
    assert "77" in w.diffs[0].protected_tokens_after


def test_stale_overlapping_approved_proposals_never_choose_winner(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    other = service.create(w.request)
    a, b = approve(service, w), approve(service, other)
    service.apply(a.correction_id, a.sequence)
    with pytest.raises(DocumentError) as exc:
        service.apply(b.correction_id, b.sequence)
    assert exc.value.code == "conflicting_revision"
    assert service.store.get(b.correction_id).status == "approved"


@pytest.mark.parametrize(
    "change,code",
    [
        ("version", "stale_patch"),
        ("text", "stale_patch"),
        ("target", "stale_patch"),
        ("duplicate", "conflicting_patches"),
    ],
)
def test_invalid_patch_versions_targets_and_duplicate_targets(tmp_path, change, code):
    _, service, w, _ = fixture(tmp_path)
    target = w.proposal.requirement_ids[0]
    p = RevisionPatch(
        requirement_id=target,
        expected_text=w.base_requirements[target],
        expected_version=w.base_version,
        replacement=["Explicit custom wording"],
        rationale="Fixture",
    )
    if change == "version":
        p.expected_version = "0" * 64
    elif change == "text":
        p.expected_text = "Unrelated old text"
    elif change == "target":
        p.requirement_id = "other-document-requirement"
    patches = [p, p] if change == "duplicate" else [p]
    with pytest.raises(DocumentError) as exc:
        service.review(
            w.correction_id,
            HumanReview(
                expected_sequence=w.sequence,
                action="approve",
                reviewer="fixture",
                rationale="Fixture",
                patches=patches,
                approve_substantive=True,
                provenance="synthetic_fixture",
            ),
        )
    assert exc.value.code == code
    assert not service.store.get(w.correction_id).decisions


def test_optimistic_sequence_checksum_and_rejected_review_guards(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    with pytest.raises(DocumentError):
        service.answer(
            w.correction_id,
            ClarificationAnswer(
                expected_sequence=100,
                question_id=w.questions[0].question_id,
                disposition="unresolved",
                reviewer="fixture",
                provenance="synthetic_fixture",
            ),
        )
    with service.intelligence.connection() as db:
        db.execute("UPDATE correction_workspaces SET body='{}' WHERE id=?", (w.correction_id,))
    with pytest.raises(DocumentError):
        service.store.get(w.correction_id)


def test_insufficient_revalidation_is_partial_not_resolved(tmp_path):
    parsed, service, w, _ = fixture(tmp_path)
    w = approve(service, w)
    w = service.apply(w.correction_id, w.sequence)
    w = service.revalidate(w.correction_id, RevalidationInput(expected_sequence=w.sequence))
    assert w.status == "revalidation_partial"
    assert w.revalidation.formal_status == "insufficient_information"
    assert w.revalidation.semantic_status == "not_run"
    assert not w.revalidation.passport_ids
    assert w.passport.document_fingerprint == parsed.content.fingerprint


@given(st.text(alphabet="abc012 /", min_size=1, max_size=60).filter(lambda x: x.strip()))
def test_diff_is_deterministic_and_preserves_exact_before(text):
    p = RevisionPatch(
        requirement_id="req",
        expected_text=text,
        expected_version="0" * 64,
        replacement=[text + " clarified"],
        rationale="Synthetic",
    )
    assert diff(p) == diff(p)
    assert diff(p).before == text and diff(p).semantic_equivalence == "not_established"


def test_cli_demo_export_guards_and_no_live_flag(tmp_path):
    output = tmp_path / "workspace.json"
    args = ["correct", "demo", "--store", str(tmp_path / "store"), "--output", str(output)]
    assert cli(args) == 0 and output.exists()
    assert cli(args) == 2
    args[-1] = str(tmp_path / ".env")
    assert cli(args) == 2
    assert not (tmp_path / ".env").exists()


def test_cli_demo_parsed_export_supports_real_saved_workspace_inspection(tmp_path):
    import json

    parsed, output, inspected = (
        tmp_path / x for x in ("parsed.json", "workspace.json", "inspected.json")
    )
    namespace = tmp_path / "offline-store"
    assert (
        cli(
            [
                "correct",
                "demo",
                "--store",
                str(namespace),
                "--parsed-output",
                str(parsed),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    identity = json.loads(output.read_bytes())["correction_id"]
    assert (
        cli(
            [
                "correct",
                "inspect",
                "--parsed",
                str(parsed),
                "--store",
                str(namespace),
                "--id",
                identity,
                "--output",
                str(inspected),
            ]
        )
        == 0
    )
    assert json.loads(inspected.read_bytes())["correction_id"] == identity
