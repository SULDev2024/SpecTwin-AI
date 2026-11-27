"""Deterministic validation and consolidation; never a semantic proof or majority vote."""

from itertools import combinations

from app.document_processing.common import DocumentError, stable_id
from app.document_processing.evidence import validate_reference
from app.schemas.intelligence import DefectFinding, EvidenceCitation, FindingDraft
from app.schemas.investigations import AgentDisagreement, EvidenceOutcome
from app.services.intelligence import deduplicate, ground


def validate_requirement(document, requirement):
    if not requirement.evidence:
        raise ValueError("Missing requirement evidence")
    for evidence in requirement.evidence:
        validate_reference(document, evidence.reference)
        grounded = ground(
            document,
            [
                EvidenceCitation(
                    source_id=evidence.cited_source_id,
                    quote=evidence.cited_quote,
                    match=evidence.match,
                )
            ],
        )[0]
        if grounded.reference != evidence.reference:
            raise ValueError("Requirement evidence range mismatch")
    if requirement.original_source_text != "\n".join(
        e.reference.quote for e in requirement.evidence
    ):
        raise ValueError("Original source reconstruction mismatch")


def challenge(document, candidate, requirement_ids):
    finding = candidate.finding
    try:
        DefectFinding.model_validate(finding.model_dump())
        if finding.verification_status.value != "source_validated_semantics_unverified":
            raise ValueError("Finding was already rejected")
        if not set(finding.requirement_ids) <= requirement_ids:
            raise ValueError("Unknown affected requirement identifier")
        if not finding.evidence:
            raise ValueError("Missing evidence")
        if any(
            not text.strip()
            for text in (
                finding.explanation,
                finding.impact,
                finding.related_behavior,
                finding.recommendation.text,
            )
        ):
            raise ValueError("Incomplete finding")
        citations = [
            EvidenceCitation(source_id=e.cited_source_id, quote=e.cited_quote, match=e.match)
            for e in finding.evidence
        ]
        FindingDraft.model_validate(
            {
                **{k: getattr(finding, k) for k in FindingDraft.model_fields if k != "evidence"},
                "evidence": citations,
            }
        )
        grounded = ground(document, citations)
        for actual, supplied in zip(grounded, finding.evidence):
            validate_reference(document, supplied.reference)
            if actual.reference != supplied.reference:
                raise ValueError("Evidence range mismatch")
        if finding.category in {"contradiction", "acceptance_mismatch", "api_inconsistency"}:
            if (
                len({(e.reference.block_id, e.reference.start, e.reference.end) for e in grounded})
                < 2
            ):
                raise ValueError("Conflicting behavior requires two distinct evidence spans")
    except (ValueError, DocumentError):
        return EvidenceOutcome(
            item_id=finding.finding_id,
            valid=False,
            reason="Invalid finding shape, identities, completeness or evidence",
        )
    return EvidenceOutcome(
        item_id=finding.finding_id,
        valid=True,
        reason="Source references validated; semantic correctness unverified",
        source_ids=tuple(e.reference.source_id for e in finding.evidence),
    )


def consolidate(candidates):
    unique = []
    duplicates = 0
    for candidate in candidates:
        for i, previous in enumerate(unique):
            merged = deduplicate(
                [previous.finding.model_copy(deep=True), candidate.finding.model_copy(deep=True)]
            )
            if len(merged) == 1:
                unique[i] = previous.model_copy(
                    update={
                        "finding": merged[0],
                        "originating_roles": tuple(
                            sorted(set(previous.originating_roles + candidate.originating_roles))
                        ),
                        "shared_inference_ids": tuple(
                            sorted(
                                set(previous.shared_inference_ids + candidate.shared_inference_ids)
                            )
                        ),
                        "request_ids": tuple(
                            sorted(set(previous.request_ids + candidate.request_ids))
                        ),
                    }
                )
                duplicates += 1
                break
        else:
            unique.append(candidate.model_copy(deep=True))
    return unique, duplicates


def disagreements(contributions, findings):
    result = []
    for left, right in combinations(contributions, 2):
        a = {
            (r.requirement_id, c.criterion): c.outcome for r in left.assessments for c in r.criteria
        }
        b = {
            (r.requirement_id, c.criterion): c.outcome
            for r in right.assessments
            for c in r.criteria
        }
        for key in sorted(a.keys() & b.keys()):
            if a[key] != b[key]:
                result.append(
                    AgentDisagreement(
                        disagreement_id=stable_id(
                            "disagreement", left.contribution_id, right.contribution_id, str(key)
                        ),
                        kind="assessment_outcome",
                        contribution_ids=(left.contribution_id, right.contribution_id),
                        requirement_ids=(key[0],),
                        source_ids=tuple(
                            sorted({s.source_id for s in left.sources + right.sources})
                        ),
                        summary="Different retained criterion outcomes; no majority resolution.",
                    )
                )
    for a, b in combinations(findings, 2):
        left, right = a.finding, b.finding
        sources = {e.reference.source_id for e in left.evidence}
        if (
            left.category == right.category
            and left.criterion == right.criterion
            and set(left.requirement_ids) == set(right.requirement_ids)
            and sources == {e.reference.source_id for e in right.evidence}
            and left.severity != right.severity
        ):
            result.append(
                AgentDisagreement(
                    disagreement_id=stable_id("disagreement", left.finding_id, right.finding_id),
                    kind="severity",
                    contribution_ids=tuple(
                        sorted(
                            {
                                c.contribution_id
                                for c in contributions
                                if c.role in a.originating_roles + b.originating_roles
                            }
                        )
                    ),
                    requirement_ids=tuple(left.requirement_ids),
                    source_ids=tuple(sorted(sources)),
                    summary="Same referenced behavior has different severities; unresolved.",
                )
            )
    return result
