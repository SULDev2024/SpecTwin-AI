"""Offline SpecFlow CLI. JSON inputs record explicit supplied local actions."""

import argparse
import json
from pathlib import Path

from app.core.config import Settings
from app.corrections.engine import CorrectionService
from app.corrections.fixtures import fixture
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.corrections import (
    AlternativeRequest,
    ClarificationAnswer,
    CorrectionRequest,
    HumanReview,
    RevalidationInput,
)
from app.services.analysis_cli import ParsedArtifactRepository
from app.storage.intelligence import IntelligenceStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "create",
            "inspect",
            "questions",
            "alternatives",
            "editorial",
            "add-alternative",
            "answer",
            "review",
            "diff",
            "impact",
            "apply",
            "revalidate",
            "comparison",
            "history",
            "export",
            "versions",
            "demo",
        ],
    )
    parser.add_argument("--parsed", type=Path)
    parser.add_argument(
        "--parsed-output", type=Path, help="Optional new parsed source export for demo"
    )
    parser.add_argument("--input", type=Path)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--id")
    parser.add_argument("--sequence", type=int)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", default="ambiguity")
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.store.resolve() == args.output.resolve():
            raise ValueError("Existing/unsafe output")
        if args.parsed_output and args.parsed_output.exists():
            raise ValueError("Parsed output already exists")
        if any(
            p.lower()
            in {
                "stage03-validation",
                "stage03b-validation",
                "stage03c-validation",
                "stage03d-validation",
                "stage03e-validation",
            }
            for p in args.store.resolve().parts
        ):
            raise ValueError("Historical ledger is immutable")
        if args.command == "demo":
            parsed, _, value, _ = fixture(args.store, args.case)
            if args.parsed_output:
                atomic_json(args.parsed_output, parsed.model_dump_json(indent=2))
        else:
            if not args.parsed:
                raise ValueError("Parsed source required")
            documents = ParsedArtifactRepository(args.parsed)
            settings = Settings(_env_file=None)
            service = CorrectionService(
                documents, IntelligenceStore(args.store, settings.intelligence_limits)
            )
            models = dict(
                create=CorrectionRequest,
                answer=ClarificationAnswer,
                review=HumanReview,
                revalidate=RevalidationInput,
                **{"add-alternative": AlternativeRequest},
            )
            if args.command in models:
                if not args.input or args.input.stat().st_size > 2_000_000:
                    raise ValueError("Bounded typed input required")
                request = models[args.command].model_validate_json(args.input.read_bytes())
                operation = dict(
                    create=service.create,
                    answer=service.answer,
                    review=service.review,
                    revalidate=service.revalidate,
                    **{"add-alternative": service.add_alternative},
                )[args.command]
                value = (
                    operation(request) if args.command == "create" else operation(args.id, request)
                )
            elif args.command in {"apply", "editorial"}:
                if not args.sequence:
                    raise ValueError("Expected sequence required")
                value = (service.apply if args.command == "apply" else service.editorial)(
                    args.id, args.sequence
                )
            elif args.command == "versions":
                value = service.store.versions(documents.document.content.document_id)
            elif args.command == "history":
                value = service.store.history(args.id)
            else:
                w = service.store.get(args.id)
                value = dict(
                    inspect=w,
                    export=w,
                    questions=w.questions,
                    alternatives=w.proposal.alternatives,
                    diff=w.diffs,
                    impact=w.impact,
                    comparison=w.comparison,
                )[args.command]

        def encode(value):
            return value.model_dump(mode="json") if hasattr(value, "model_dump") else value

        atomic_json(args.output, json.dumps(value, default=encode, ensure_ascii=False, indent=2))
        print(json.dumps(dict(status="ok", live_requests=0)))
        return 0
    except (ValueError, OSError, DocumentError):
        print(
            json.dumps(dict(status="failed", message="Invalid, stale or unsafe correction input."))
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
