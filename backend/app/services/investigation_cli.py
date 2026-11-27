"""Investigation commands, dispatched by the existing analysis CLI."""

import argparse
import json
from pathlib import Path

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.investigations import InvestigationRequest
from app.services.analysis_cli import ParsedArtifactRepository
from app.services.gemini import GeminiService, InferenceError
from app.services.investigation_fixtures import build, load
from app.services.investigations import InvestigationService
from app.storage.intelligence import IntelligenceStore
from app.storage.investigations import InvestigationStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("parsed_document", type=Path)
    run.add_argument("--mode", choices=["cache_only", "fixture", "live"], default="cache_only")
    run.add_argument("--enable-live", action="store_true")
    run.add_argument("--fixture-name")
    run.add_argument("--max-requests", type=int, default=3)
    run.add_argument("--resume")
    run.add_argument("--output", type=Path, required=True)
    for field in ("status", "agents", "contributions", "events", "findings", "coverage", "usage"):
        commands.add_parser(field).add_argument("investigation_id")
    fixture = commands.add_parser("fixture")
    fixture.add_argument("name")
    fixture.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        settings = Settings()
        if args.command == "fixture":
            if settings.app_env == "production":
                raise ValueError("Fixture tooling is development-only")
            parsed, _ = build(args.name)
            atomic_json(args.output, parsed.model_dump_json(indent=2))
            print(
                json.dumps(
                    {"provenance": "synthetic_fixture", "document_id": parsed.content.document_id}
                )
            )
            return 0
        store = IntelligenceStore(settings.intelligence_storage_root, settings.intelligence_limits)
        if args.command != "run":
            state = InvestigationStore(store).get(args.investigation_id)
            field = {"agents": "executions", "findings": "accepted_findings"}.get(
                args.command, args.command
            )
            value = (
                state.model_dump(mode="json")
                if field == "status"
                else state.model_dump(mode="json")[field]
            )
            print(json.dumps(value, ensure_ascii=True, indent=2))
            return 0
        documents = ParsedArtifactRepository(args.parsed_document)
        fixtures = None
        if args.mode == "fixture":
            if settings.app_env == "production":
                raise ValueError("Fixture tooling is development-only")
            fixtures = load(args.fixture_name, documents.document.content)
        request = InvestigationRequest(
            document_id=documents.document.content.document_id,
            mode=args.mode,
            authorize_live=args.enable_live,
            fixture_name=args.fixture_name,
            max_requests=args.max_requests,
            resume_id=args.resume,
        )
        result = InvestigationService(
            documents, store, GeminiService(settings, store, fixtures=fixtures)
        ).run(request)
        atomic_json(args.output, result.model_dump_json(indent=2))
        print(
            json.dumps(
                {
                    "investigation_id": result.investigation_id,
                    "status": result.status,
                    "provenance": result.execution_provenance,
                    "live_attempts": result.usage.live_attempts,
                }
            )
        )
        return 0 if result.status == "completed" else 1
    except (DocumentError, InferenceError) as exc:
        print(
            json.dumps(
                {
                    "code": getattr(exc, "code", getattr(exc, "category", "invalid_input")),
                    "message": str(exc),
                }
            )
        )
        return 1
    except (ValueError, OSError):
        print(
            json.dumps(
                {"code": "invalid_input", "message": "Invalid input or local configuration."}
            )
        )
        return 1
