"""Explicit development-only integration fixture; never a runtime fallback."""

import hashlib
from time import perf_counter

from app.integration.execution import ExecutionService, forbidden_provider
from app.schemas.formal import FormalRule
from app.schemas.integration import IntegrationRequest
from app.services.compact_context import CompactContext
from app.services.gemini import GeminiService
from app.verification.fixtures import build


def run_synthetic(documents, intelligence, settings, *, formats=None):
    if settings.app_env == "production":
        raise ValueError("Synthetic validation is development-only")
    parsed, model = build("boolean_conflict")
    raw = "".join(b.original_text for b in parsed.content.blocks).encode()
    if hashlib.sha256(raw).hexdigest() != parsed.content.fingerprint:
        raise ValueError("Fixture bytes differ")
    began = perf_counter()
    document = documents.ingest(raw, parsed.metadata.original_filename).document
    parse_seconds = perf_counter() - began
    context = CompactContext(document.content)
    sources = [
        s
        for s in context.sources
        if any(
            r.sources[0].source_id == context.references[s["id"]].source_id
            for r in document.content.requirements
        )
    ]

    def responses(stage, payload):
        if stage == "compact_extraction":
            return {
                "requirements": [
                    {
                        "original_id": r.explicit_id,
                        "source_ids": [s["id"]],
                        "statement": r.original_text,
                        "category": "business_rule",
                        "origin": "explicit",
                        "uncertainty": [],
                    }
                    for r, s in zip(document.content.requirements, sources)
                ],
                "descriptive_source_ids": [s["id"] for s in context.sources if s not in sources],
                "limitations": [
                    ("SYNTHETIC hand-authored semantic response, not actual Gemini analysis.")
                ],
            }
        if stage == "compact_individual":
            return {
                "assessments": [
                    {
                        "requirement_id": r["id"],
                        "outcomes": ["not_assessable"] * 10,
                        "issue_reasons": {},
                    }
                    for r in payload["requirements"]
                ],
                "findings": [],
                "limitations": ["SYNTHETIC assessments."],
            }
        if stage == "compact_global":
            return {
                "findings": [
                    {
                        "category": "contradiction",
                        "criterion": "consistency",
                        "requirement_ids": [r["id"] for r in payload["requirements"]],
                        "severity": "high",
                        "explanation": (
                            "SYNTHETIC candidate: incompatible mandatory Boolean outcomes "
                            "under a shared trigger."
                        ),
                        "impact": "Modeled implementation ambiguity; not a measured bank incident.",
                        "related_behavior": "Synthetic Boolean policy",
                        "evidence": [
                            {"source_id": s["id"], "quote": s["t"], "match": "exact"}
                            for s in sources
                        ],
                        "recommendation": {
                            "kind": "clarification",
                            "text": "Clarify the synthetic conflicting outcome.",
                        },
                    }
                ],
                "reviewed_section_ids": [h["id"] for h in payload["headings"]],
                "limitations": ["SYNTHETIC shared review, not independent semantic proof."],
                "clarification_questions": [],
            }
        if stage == "formalization_candidates":
            rules = []
            for req in payload["requirements"]:
                original = next(
                    r for r in model.rules if r.original_identifier == req["original_identifier"]
                )
                data = original.model_dump(mode="json")
                data.update(
                    rule_id=None,
                    requirement_id=req["requirement_id"],
                    original_statement=req["original_source_text"],
                )
                rules.append(FormalRule.model_validate(data).model_dump(mode="json"))
            return {
                "rules": rules,
                "unsupported": [],
                "limitations": [
                    ("SYNTHETIC conversion response; no live automatic formalization validation.")
                ],
            }
        raise ValueError("Unsupported synthetic phase")

    provider = GeminiService(
        settings, intelligence, client_factory=forbidden_provider, fixtures=responses
    )
    request = IntegrationRequest(
        document_id=document.content.document_id,
        mode="cache_only",
        formalization="cache_only",
        formats=formats or ["pdf", "json", "html", "docx", "md"],
    )
    return ExecutionService(
        documents, intelligence, settings, gemini=provider, formal_gemini=provider
    ).execute(request, synthetic=True, parsed_now=True, parse_seconds=parse_seconds)
