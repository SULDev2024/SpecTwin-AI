"""Typed model/recommendation claims for the existing independent Stage 8 reviewer."""

import json

from app.document_processing.common import stable_id
from app.schemas.evidence import EvidenceClaim, FindingIntake


def review_candidates(analysis, formal_rules=(), corrections=()):
    values = []
    for finding in analysis.findings:
        source_ids = [e.reference.source_id for e in finding.evidence]
        requirements = set(finding.requirement_ids)
        claims = [
            EvidenceClaim(
                claim_id=stable_id("claim", finding.finding_id, "semantic-13a.1"),
                kind="semantic_interpretation",
                text=finding.explanation,
                requirement_ids=finding.requirement_ids,
                source_ids=source_ids,
            )
        ]
        rules = [r for r in formal_rules if r.requirement_id in requirements]
        if rules:
            text = (
                "Candidate claim: the following structured interpretation "
                "preserves the original meaning, scope, conditions and explicit "
                "exceptions. "
            ) + json.dumps([r.model_dump(mode="json") for r in rules], ensure_ascii=False)
            if len(text) <= 6000:
                claims.append(
                    EvidenceClaim(
                        claim_id=stable_id("claim", finding.finding_id, "formal-13a.1", text),
                        kind="semantic_interpretation",
                        text=text,
                        requirement_ids=finding.requirement_ids,
                        source_ids=source_ids,
                        assumptions=list({a for r in rules for a in r.assumptions}),
                    )
                )
        for correction in corrections:
            if (
                correction.finding.finding_id == finding.finding_id
                and correction.proposal.proposed_text
            ):
                text = (
                    "Candidate claim: the supplied correction adds no unsupported "
                    "business assumption. "
                ) + json.dumps(
                    {
                        "wording": correction.proposal.proposed_text,
                        "assumptions": correction.proposal.assumptions,
                    },
                    ensure_ascii=False,
                )
                if len(text) <= 6000:
                    claims.append(
                        EvidenceClaim(
                            claim_id=stable_id(
                                "claim", finding.finding_id, "correction-13a.1", text
                            ),
                            kind="recommendation",
                            text=text,
                            requirement_ids=finding.requirement_ids,
                            source_ids=source_ids,
                        )
                    )
        values.append(FindingIntake(finding=finding, claims=claims))
    return values
