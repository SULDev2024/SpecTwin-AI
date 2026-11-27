"""Generic synthetic inputs, never official-sample semantic substitutes."""

from app.document_processing.engine import parse_document


def synthetic_document(count=8):
    lines = ["# Synthetic graph fixture", "", "REQ-1: The system shall retain a record."]
    for i in range(2, count + 1):
        lines.extend(["", f"REQ-{i}: The system shall process records; depends on REQ-{i - 1}."])
    lines.extend(["", "AC-1: tests REQ-2; a retained record is observable."])
    return parse_document("\n".join(lines).encode(), "synthetic-graph.md")


def semantic_fixture(*, explicit_test=True):
    """Hand-authored grounded Stage 3 contract for API/business/test impact validation."""
    from datetime import UTC, datetime

    from app.schemas.intelligence import (
        AnalysisCoverage,
        AnalysisRequest,
        AnalysisResult,
        EvidenceReference,
        SemanticRequirement,
    )

    text = (
        b"# SYNTHETIC semantic graph fixture\n\n"
        b"REQ-1: The system shall retain a selected setting.\n\n"
        b"REQ-2: The system shall read the setting; depends on REQ-1.\n\n"
        b"AC-1: tests REQ-2; the retained setting is returned.\n\n"
        b"REQ-3: API GET /settings implements REQ-2.\n\n"
        b"BR-1: The retention business rule constrains REQ-2.\n\n"
        b"REQ-4: The system shall retain an unrelated display preference."
    )
    if not explicit_test:
        text = text.replace(b"tests REQ-2", b"checks setting behavior")
    parsed = parse_document(text, "synthetic-semantic.md")
    categories = [
        "functional",
        "functional",
        "acceptance_criterion",
        "api",
        "business_rule",
        "functional",
    ]
    requirements = []
    for i, (candidate, category) in enumerate(zip(parsed.content.requirements, categories)):
        requirements.append(
            SemanticRequirement(
                requirement_id=f"synthetic-{i}",
                original_identifier=candidate.explicit_id,
                original_source_text=candidate.original_text,
                statement=candidate.original_text,
                category=category,
                interpretation="explicit",
                actor=None,
                preconditions=[],
                expected_behavior=None,
                constraints=[],
                related_requirement_ids=[],
                uncertainty=[],
                evidence=[
                    EvidenceReference(
                        cited_source_id=r.source_id, reference=r, cited_quote=r.quote, match="exact"
                    )
                    for r in candidate.sources
                ],
                extraction_method="fixture_replay",
            )
        )
    analysis = AnalysisResult(
        analysis_id="analysis_" + "5" * 32,
        request=AnalysisRequest(document_id=parsed.content.document_id, mode="fixture"),
        status="completed",
        document_fingerprint=parsed.content.fingerprint,
        parser_version=parsed.content.parser_version,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        requirements=requirements,
        coverage=AnalysisCoverage(total_source_blocks=len(parsed.content.blocks)),
        limitations=["SYNTHETIC hand-authored contract; no Gemini reasoning measured."],
    )
    return parsed, analysis
