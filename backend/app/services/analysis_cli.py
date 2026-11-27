import argparse
import json
import re
import sys
from pathlib import Path

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.documents import ParsedDocument
from app.schemas.intelligence import AnalysisRequest
from app.services.fixtures import load_fixtures
from app.services.gemini import GeminiService, InferenceError
from app.services.intelligence import IntelligenceService
from app.storage.intelligence import IntelligenceStore


class ParsedArtifactRepository:
    def __init__(self, path):
        path = Path(path)
        if path.stat().st_size > 50_000_000:
            raise ValueError("Artifact is too large")
        self.document = ParsedDocument.model_validate_json(path.read_bytes())

    def get(self, document_id):
        if document_id != self.document.content.document_id:
            raise DocumentError("document_not_found", "Document not found.", 404)
        return self.document


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "correct":
        from app.services.correction_cli import main as correct

        return correct(arguments[1:])
    if arguments and arguments[0] == "consistency":
        from app.services.consistency_cli import main as consistency

        return consistency(arguments[1:])
    if arguments and arguments[0] == "evidence":
        from app.services.evidence_cli import main as evidence

        return evidence(arguments[1:])
    if arguments and arguments[0] == "simulate":
        from app.services.simulation_cli import main as simulation

        return simulation(arguments[1:])
    if arguments and arguments[0] == "verify":
        from app.services.verification_cli import main as verification

        return verification(arguments[1:])
    if arguments and arguments[0] == "graph":
        from app.services.graph_cli import main as graph

        return graph(arguments[1:])
    if arguments and arguments[0] == "investigate":
        from app.services.investigation_cli import main as investigate

        return investigate(arguments[1:])
    parser = argparse.ArgumentParser(
        description="Explicit live, cache-only or labeled fixture analysis."
    )
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser(
        "investigate",
        help="LangGraph investigations: run, fixture, status, agents, events, coverage, usage",
    )
    analyze = subs.add_parser("analyze")
    analyze.add_argument("parsed_document", type=Path)
    analyze.add_argument("--mode", choices=["cache_only", "live", "fixture"], default="cache_only")
    analyze.add_argument("--enable-live", action="store_true")
    analyze.add_argument("--language", choices=["ru", "en"], default="ru")
    analyze.add_argument("--max-requests", type=int, default=3)
    analyze.add_argument("--bypass-cache", action="store_true")
    analyze.add_argument("--combine-reviews", action="store_true")
    analyze.add_argument("--fixture-name")
    analyze.add_argument("--resume")
    analyze.add_argument("--profile", choices=["legacy", "compact"], default="legacy")
    analyze.add_argument("--output", type=Path, required=True)
    subs.add_parser("usage")
    pre = subs.add_parser("preflight", help="Offline compact planning; zero provider requests")
    pre.add_argument("parsed_document", type=Path)
    pre.add_argument("--output", type=Path, required=True)
    pre.add_argument("--analysis-id", help="Use a persisted compact extraction inventory")
    cache = subs.add_parser("cache")
    cache.add_argument("action", choices=["inspect", "invalidate"])
    cache.add_argument("--key")
    args = parser.parse_args(argv)
    try:
        settings = Settings()
        if args.command == "preflight":
            from app.services.preflight import preflight

            document = ParsedArtifactRepository(args.parsed_document).document.content
            inventory = None
            attempts = 0
            if args.analysis_id:
                from app.services.compact_context import CompactContext
                from app.services.compact_intelligence import CompactIntelligenceService

                stored = IntelligenceStore(
                    settings.intelligence_storage_root, settings.intelligence_limits
                ).get(args.analysis_id)
                if (
                    stored.document_fingerprint != document.fingerprint
                    or stored.request.document_id != document.document_id
                    or stored.request.transport_profile != "compact"
                    or "extraction" not in stored.completed_steps
                ):
                    raise ValueError("Analysis inventory does not match the document/profile")
                adapter = CompactIntelligenceService(None, None, GeminiService(settings, None))
                adapter.context = CompactContext(document)
                inventory = adapter._inventory(stored)
                usage_store = IntelligenceStore(
                    settings.intelligence_storage_root, settings.intelligence_limits
                )
                with usage_store.connection() as db:
                    attempts = db.execute(
                        "SELECT count(*) FROM usage WHERE analysis_id=? AND provenance='live'",
                        (stored.analysis_id,),
                    ).fetchone()[0]
            report = preflight(document, settings, requirements=inventory, prior_attempts=attempts)
            atomic_json(args.output, json.dumps(report, ensure_ascii=False, indent=2))
            print(
                json.dumps(
                    {
                        "live_requests": 0,
                        "estimated_request_count": report["estimated_request_count"],
                        "blockers": report["blockers"],
                    }
                )
            )
            return 0
        store = IntelligenceStore(settings.intelligence_storage_root, settings.intelligence_limits)
        if args.command == "usage":
            print(json.dumps(store.usage(), ensure_ascii=True, indent=2))
            return 0
        if args.command == "cache":
            if args.action == "inspect":
                print(json.dumps(store.inspect_cache(), indent=2))
            else:
                if not args.key or not re.fullmatch(r"[a-f0-9]{64}", args.key):
                    raise ValueError("Invalid cache key")
                with store.connection() as db:
                    db.execute("DELETE FROM cache WHERE key=?", (args.key,))
                print(json.dumps({"invalidated_key": args.key}))
            return 0
        documents = ParsedArtifactRepository(args.parsed_document)
        request = AnalysisRequest(
            transport_profile=args.profile,
            document_id=documents.document.content.document_id,
            mode=args.mode,
            authorize_live=args.enable_live,
            output_language=args.language,
            max_requests=args.max_requests,
            bypass_cache=args.bypass_cache,
            combine_reviews=args.combine_reviews,
            fixture_name=args.fixture_name,
            resume_id=args.resume,
        )
        if args.mode == "live" and not args.enable_live:
            raise InferenceError(
                "live_not_authorized", "--enable-live is required for live requests."
            )
        fixtures = (
            load_fixtures(
                settings.intelligence_fixture_root,
                args.fixture_name,
                documents.document.content.fingerprint,
            )
            if args.mode == "fixture"
            else None
        )
        result = IntelligenceService(
            documents, store, GeminiService(settings, store, fixtures=fixtures)
        ).run(request)
        atomic_json(args.output, result.model_dump_json(indent=2))
        print(
            json.dumps(
                {
                    "analysis_id": result.analysis_id,
                    "status": result.status,
                    "provenance": result.execution_provenance,
                    "requirements": len(result.requirements),
                    "findings": len(result.findings),
                    "metrics": result.metrics.model_dump(mode="json"),
                    "partial_reasons": result.coverage.partial_reasons,
                },
                ensure_ascii=True,
                indent=2,
            )
        )
        return 0 if result.status == "completed" else 1
    except (DocumentError, InferenceError) as exc:
        print(
            json.dumps(
                {
                    "code": getattr(exc, "code", getattr(exc, "category", "invalid_input")),
                    "message": str(exc),
                },
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError):
        print(
            json.dumps(
                {"code": "invalid_input", "message": "Invalid local input or configuration."}
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
