"""Structured overlays and deterministic textual diffs; no native-document rewriting."""

import difflib
import re

from app.document_processing.common import DocumentError, stable_id
from app.document_processing.engine import parse_document
from app.schemas.corrections import DocumentRevision, RequirementRevision, RevisionDiff
from app.storage.intelligence import canonical_hash


def diff(patch):
    before, after = patch.expected_text, "\n".join(patch.replacement)
    tokens = r"(?:\d+(?:[.,]\d+)*|\b[A-Z]{3}\b|/[A-Za-z0-9_./{}-]+)"
    a, b = re.findall(tokens, before), re.findall(tokens, after)
    changes = list(difflib.ndiff(before.splitlines(), after.splitlines()))
    kind = "editorial" if before.strip() == after.strip() else "substantive"
    dimensions = ["text"]
    if a != b:
        dimensions.append("numerical_currency_date_or_api_token")
    for name, pattern in (
        ("conditions", r"(?i)\b(if|when|unless|если|при)\b"),
        ("exceptions", r"(?i)\b(except|unless|exception|кроме|исключение)\b"),
        ("scope", r"(?i)\b(per|each|account|customer|card|карт|счет|клиент)\w*"),
    ):
        if re.findall(pattern, before) != re.findall(pattern, after):
            dimensions.append(name)
    if patch.operation in {"add_acceptance", "update_technical", "split", "remove"}:
        dimensions.append(patch.operation)
    return RevisionDiff(
        requirement_id=patch.requirement_id,
        before=before,
        after=patch.replacement,
        unified_diff="\n".join(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile="original",
                tofile="proposed",
                lineterm="",
            )
        ),
        added=[c[2:] for c in changes if c.startswith("+ ")],
        removed=[c[2:] for c in changes if c.startswith("- ")],
        protected_tokens_before=a,
        protected_tokens_after=b,
        change_kind=kind,
        changed_dimensions=dimensions,
    )


def validate_patches(workspace, patches):
    if not patches:
        raise DocumentError("missing_patch", "An explicit patch is required.", 422)
    seen = set()
    for patch in patches:
        if patch.requirement_id in seen:
            raise DocumentError(
                "conflicting_patches", "Multiple patches target one requirement.", 409
            )
        seen.add(patch.requirement_id)
        if (
            patch.expected_version != workspace.base_version
            or workspace.base_requirements.get(patch.requirement_id) != patch.expected_text
        ):
            raise DocumentError(
                "stale_patch", "Patch version or expected original text differs.", 409
            )
        if patch.requirement_id not in workspace.proposal.requirement_ids:
            raise DocumentError(
                "unrelated_patch", "Patch target is not approved finding scope.", 409
            )
    return [diff(p) for p in patches]


def construct(workspace):
    validate_patches(workspace, workspace.patches)
    state = dict(workspace.base_requirements)
    changes = []
    for patch in workspace.patches:
        state.pop(patch.requirement_id)
        for i, text in enumerate(patch.replacement):
            identity = (
                patch.requirement_id
                if i == 0
                else stable_id("revised_requirement", patch.requirement_id, i, text)
            )
            state[identity] = text
        changes.append(
            RequirementRevision(
                logical_id=patch.requirement_id,
                original_id=patch.requirement_id,
                before=patch.expected_text,
                after=patch.replacement,
                historical_sources=workspace.requirement_sources[patch.requirement_id],
            )
        )
    fingerprint = canonical_hash(
        dict(
            document_id=workspace.request.document_id,
            original=workspace.request.document_fingerprint,
            requirements=state,
        )
    )
    revision = DocumentRevision(
        revision_id=stable_id(
            "revision", workspace.base_version, fingerprint, workspace.approval.approval_id
        ),
        document_id=workspace.request.document_id,
        original_fingerprint=workspace.request.document_fingerprint,
        parent_version=workspace.base_version,
        fingerprint=fingerprint,
        requirements=state,
        patches=workspace.patches,
        changes=changes,
        author=workspace.approval.reviewer,
        rationale=workspace.decisions[-1].review.rationale,
        proposal_id=workspace.proposal.proposal_id,
        approval_id=workspace.approval.approval_id,
    )
    # A derived machine-readable source, not a layout-preserving edit or a full document rewrite.
    text = "# SpecFlow structured revision\n\n" + "\n\n".join(
        f"REQ-{i + 1}: {wording}" for i, wording in enumerate(state.values())
    )
    return revision, parse_document(text.encode(), "specflow-derived.md")
