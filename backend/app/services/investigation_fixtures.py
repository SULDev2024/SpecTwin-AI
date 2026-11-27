"""Generic hand-authored SYNTHETIC software fixtures, never model-quality evidence."""

from app.document_processing.engine import parse_document
from app.services.compact_context import CompactContext
from app.services.gemini import InferenceError

CASES = {
    "consistent": ("Reject values above 100 units.", "Given 101 units, reject the request.", None),
    "limits": ("Reject values above 100 units.", "Accept values up to 200 units.", "contradiction"),
    "ambiguous": ("Respond quickly.", "Show a helpful error.", "ambiguity"),
    "missing_acceptance": (
        "Store the selected setting.",
        "Return a success result.",
        "unverifiable",
    ),
    "api": (
        "GET /settings reads settings.",
        "GET /settings changes settings.",
        "api_inconsistency",
    ),
    "invalid_evidence": ("Record the selected setting.", "Return the stored value.", "ambiguity"),
    "cross_section": (
        "Retain records for 30 days.",
        "Delete records after 7 days.",
        "contradiction",
    ),
}


def build(name):
    if name not in CASES:
        raise InferenceError("fixture_missing", "Unknown synthetic investigation fixture.")
    a, b, defect = CASES[name]
    text = (
        "# SYNTHETIC investigation fixture\n\nREQ-A "
        + a
        + "\n\n## Separate section\n\nREQ-B "
        + b
        + "\n"
    )
    parsed = parse_document(text.encode(), "synthetic-" + name + ".md")
    context = CompactContext(parsed.content)
    sources = [s for s in context.sources if s["t"].startswith("REQ-")]
    category = "api" if name == "api" else "business_rule"
    extraction = {
        "requirements": [
            {
                "original_id": "REQ-" + letter,
                "source_ids": [s["id"]],
                "statement": s["t"].strip(),
                "category": category,
                "origin": "explicit",
                "uncertainty": [],
            }
            for letter, s in zip(("A", "B"), sources)
        ],
        "descriptive_source_ids": [],
        "limitations": ["SYNTHETIC manually authored response; not Gemini analysis."],
    }
    findings = []
    if defect:
        evidence = [
            {"source_id": s["id"], "quote": s["t"], "match": "exact"}
            for s in (sources if defect in {"contradiction", "api_inconsistency"} else sources[:1])
        ]
        if name == "invalid_evidence":
            evidence[0]["source_id"] = "S999999"
        findings.append(
            {
                "category": defect,
                "criterion": "consistency"
                if defect in {"contradiction", "api_inconsistency"}
                else "verifiability"
                if defect == "unverifiable"
                else "unambiguity",
                "requirement_ids": ["R1", "R2"] if len(evidence) == 2 else ["R1"],
                "severity": "medium",
                "explanation": "SYNTHETIC candidate for orchestration testing.",
                "impact": "SYNTHETIC implementation uncertainty.",
                "related_behavior": name,
                "evidence": evidence,
                "recommendation": {
                    "kind": "clarification",
                    "text": "SYNTHETIC clarification proposal.",
                },
            }
        )
    individual = {
        "assessments": [
            {
                "requirement_id": "R" + str(i + 1),
                "outcomes": ["not_assessable"] * 10,
                "issue_reasons": {},
            }
            for i in range(2)
        ],
        "findings": findings if name != "cross_section" else [],
        "limitations": ["SYNTHETIC software fixture."],
    }
    global_review = {
        "findings": findings if name == "cross_section" else [],
        "reviewed_section_ids": list(context.sections.values()),
        "limitations": ["SYNTHETIC software fixture."],
        "clarification_questions": [],
    }
    return parsed, {
        "provenance": "synthetic_fixture",
        "document_fingerprint": parsed.content.fingerprint,
        "responses": {
            "compact_extraction": extraction,
            "compact_individual": individual,
            "compact_global": global_review,
        },
    }


def load(name, document):
    parsed, fixture = build(name)
    if document.fingerprint != parsed.content.fingerprint:
        raise InferenceError("fixture_mismatch", "Synthetic fixture does not match this document.")
    expected = CompactContext(parsed.content).sources
    if CompactContext(document).sources != expected:
        raise InferenceError("fixture_mismatch", "Synthetic fixture source layout differs.")
    return lambda stage, _: fixture["responses"][stage]
