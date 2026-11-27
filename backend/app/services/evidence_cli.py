"""Offline passports and future live-review preparation; never authorizes live requests."""

import argparse
import json
from pathlib import Path

from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.evidence_verification.engine import run
from app.evidence_verification.fixtures import build
from app.schemas.documents import ParsedDocument
from app.schemas.evidence import EvidenceVerificationRequest, EvidenceVerificationRun
from app.schemas.formal import VerificationResult
from app.schemas.graphs import KnowledgeGraph
from app.schemas.intelligence import AnalysisResult
from app.schemas.investigations import InvestigationResult


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "run",
            "demo",
            "cache-only",
            "prepare-live",
            "passport",
            "unsupported",
            "clarifications",
            "mathematical",
            "behavioral",
            "disagreements",
            "export",
        ],
    )
    parser.add_argument("input", help="Parsed document, saved run, or synthetic demo name")
    parser.add_argument("--request", type=Path)
    parser.add_argument("--verification", type=Path, action="append", default=[])
    parser.add_argument("--simulation", type=Path, action="append", default=[])
    parser.add_argument("--graph", type=Path)
    parser.add_argument("--analysis", type=Path)
    parser.add_argument("--investigation", type=Path)
    parser.add_argument("--finding-id")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    def load(path, schema):
        if path is None or path.stat().st_size > 20_000_000:
            raise ValueError("Missing or oversized artifact")
        return schema.model_validate_json(path.read_bytes())

    try:
        if args.output.exists():
            raise ValueError("Refusing to overwrite existing evidence export")
        if args.command in {"run", "demo", "cache-only", "prepare-live"}:
            if args.command == "demo":
                document, request, context = build(args.input)
            else:
                document = load(Path(args.input), ParsedDocument)
                request = load(args.request, EvidenceVerificationRequest)
                from app.schemas.simulations import SimulationResult

                context = dict(
                    verifications=[load(p, VerificationResult) for p in args.verification],
                    simulations=[load(p, SimulationResult) for p in args.simulation],
                )
                for name, schema in (
                    ("graph", KnowledgeGraph),
                    ("analysis", AnalysisResult),
                    ("investigation", InvestigationResult),
                ):
                    context[name] = (
                        load(getattr(args, name), schema) if getattr(args, name) else None
                    )
            if request.mode == "live" and args.command != "prepare-live":
                raise ValueError(
                    "CLI execution is offline; live review requires future authorization"
                )
            if args.command == "prepare-live":
                from app.core.config import Settings
                from app.evidence_verification.engine import intake_candidates
                from app.evidence_verification.semantic import review_payload
                from app.schemas.evidence import SemanticReviewResponse
                from app.services.evidence_prompts import metadata
                from app.services.gemini import GeminiService

                candidates = intake_candidates(
                    request, context.get("analysis"), context.get("investigation")
                )
                pending = [
                    (claim, {e.cited_source_id for e in c.finding.evidence})
                    for c in candidates
                    for claim in c.claims
                ]
                batches = []
                preparation = GeminiService(Settings(), None)
                for offset in range(
                    0, min(len(pending), request.batch_size * 10), request.batch_size
                ):
                    batch = pending[offset : offset + request.batch_size]
                    payload, _ = review_payload(
                        document.content,
                        [c for c, _ in batch],
                        set().union(*(s for _, s in batch)),
                        request.max_context_characters,
                    )
                    system, prompt, generation, estimate = preparation.prepare(
                        "evidence_semantic_review",
                        payload,
                        SemanticReviewResponse,
                        request.output_language,
                    )
                    batches.append(
                        dict(
                            system=system,
                            prompt=prompt,
                            generation=generation,
                            estimated_input_tokens=estimate,
                            provider_requests=0,
                        )
                    )
                value = dict(
                    status="prepared_not_executed",
                    prompt_version="8.0.0",
                    document_id=document.content.document_id,
                    findings=len(request.candidates),
                    request_budget=request.max_requests,
                    live_enabled=False,
                    provider_requests=0,
                    prompt_metadata=metadata(),
                    batches=batches,
                    unprepared_claim_ids=[
                        c.claim_id for c, _ in pending[request.batch_size * 10 :]
                    ],
                    required_authorization=(
                        "Future explicit authorization and trusted server gate required"
                    ),
                )
            else:
                gemini = None
                if args.command == "cache-only":
                    from app.core.config import Settings
                    from app.services.gemini import GeminiService
                    from app.storage.intelligence import IntelligenceStore

                    settings = Settings()
                    request.mode = "cache_only"
                    gemini = GeminiService(
                        settings,
                        IntelligenceStore(
                            settings.intelligence_storage_root, settings.intelligence_limits
                        ),
                    )
                value = run(request, document.content, **context, gemini=gemini).model_dump(
                    mode="json"
                )
        else:
            result = load(Path(args.input), EvidenceVerificationRun)
            values = [
                p
                for p in result.passports
                if not args.finding_id or p.finding_id == args.finding_id
            ]
            value = {
                "passport": lambda: [p.model_dump(mode="json") for p in values],
                "unsupported": lambda: [
                    p.model_dump(mode="json")
                    for p in values
                    if p.decision.status
                    in {
                        "rejected_unsupported_claim",
                        "insufficient_evidence",
                        "verification_incomplete",
                    }
                ],
                "clarifications": lambda: [
                    r.model_dump(mode="json") for p in values for r in p.human_review
                ],
                "mathematical": lambda: [
                    e.model_dump(mode="json")
                    for p in values
                    for e in p.evidence
                    if e.method == "z3"
                ],
                "behavioral": lambda: [
                    e.model_dump(mode="json")
                    for p in values
                    for e in p.evidence
                    if e.method == "simpy"
                ],
                "disagreements": lambda: [
                    d.model_dump(mode="json") for p in values for d in p.disagreements
                ],
                "export": lambda: result.model_dump(mode="json"),
            }[args.command]()
        atomic_json(args.output, json.dumps(value, ensure_ascii=False, indent=2))
        print(json.dumps(dict(status="ok", live_requests=0)))
        return 0
    except (ValueError, OSError, DocumentError):
        print(
            json.dumps(
                dict(
                    status="failed", message="Invalid, incompatible or unavailable evidence input."
                )
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
