"""Create an explicitly SYNTHETIC replay set, not Gemini-generated analysis."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.document_processing.cli import atomic_json  # noqa: E402
from app.document_processing.common import stable_id  # noqa: E402
from app.document_processing.engine import parse_document  # noqa: E402
from app.schemas.intelligence import (
    EvidenceCitation,  # noqa: E402
    QualityCriterion,  # noqa: E402
)
from app.services.intelligence import ground  # noqa: E402

TEXT = (
    "# Synthetic limits\n\nREQ-1 The service must reject spending above 100 KZT.\n\n"
    "## Acceptance\n\nAC-1 The service must accept spending of 150 KZT.\n"
)


def build_fixture():
    parsed = parse_document(TEXT.encode(), "synthetic-intelligence.md")
    document = parsed.content
    blocks = [b for b in document.blocks if b.original_text.startswith(("REQ-1", "AC-1"))]
    requirements = []
    ids = []
    for index, block in enumerate(blocks, 1):
        citation = {
            "source_id": block.source.source_id,
            "quote": block.original_text,
            "match": "exact",
        }
        draft = {
            "key": f"R{index}",
            "original_identifier": "REQ-1" if index == 1 else "AC-1",
            "statement": block.original_text.strip(),
            "category": "business_rule" if index == 1 else "acceptance_criterion",
            "interpretation": "explicit",
            "actor": "service",
            "preconditions": [],
            "expected_behavior": block.original_text.strip(),
            "constraints": [],
            "related_keys": [],
            "uncertainty": [],
            "evidence": [citation],
        }
        requirements.append(draft)
        evidence = ground(document, [EvidenceCitation(**citation)])
        ids.append(
            stable_id(
                "semantic",
                document.document_id,
                draft["statement"],
                [(e.reference.source_id, e.reference.quote) for e in evidence],
            )
        )
    assessments = [
        {
            "requirement_id": identity,
            "criteria": [
                {
                    "criterion": criterion.value,
                    "outcome": "not_assessable"
                    if criterion.value in {"feasibility", "necessity", "consistency"}
                    else "satisfied",
                    "reason": "Synthetic fixture assertion; no live model judgment.",
                }
                for criterion in QualityCriterion
            ],
        }
        for identity in ids
    ]
    finding = {
        "category": "contradiction",
        "criterion": "consistency",
        "requirement_ids": ids,
        "severity": "high",
        "explanation": "Синтетический пример конфликтующих порогов.",
        "impact": "Синтетический пример неоднозначного решения о приёме операции.",
        "related_behavior": "synthetic spending acceptance",
        "evidence": [r["evidence"][0] for r in requirements],
        "recommendation": {"kind": "clarification", "text": "Уточнить правило порога."},
    }
    return parsed, {
        "provenance": "synthetic_fixture",
        "document_fingerprint": document.fingerprint,
        "responses": {
            "extraction": {
                "requirements": requirements,
                "descriptive_source_ids": [],
                "limitations": ["Synthetic replay, not live inference."],
            },
            "individual": {
                "assessments": assessments,
                "findings": [],
                "limitations": ["Synthetic replay, not live inference."],
            },
            "global": {
                "findings": [finding],
                "reviewed_section_ids": [s.section_id for s in document.sections],
                "limitations": ["Synthetic replay, not live inference."],
                "clarification_questions": [],
            },
        },
    }


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1] / "data" / "fixtures" / "intelligence"
    parsed, fixture = build_fixture()
    atomic_json(root / "synthetic.parsed.json", parsed.model_dump_json(indent=2))
    atomic_json(root / "synthetic.json", json.dumps(fixture, ensure_ascii=False, indent=2))
    print("Created labeled synthetic fixtures; Gemini requests: 0")
