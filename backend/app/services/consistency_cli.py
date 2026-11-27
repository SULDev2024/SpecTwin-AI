"""Offline preparation of failed-consistency resume; no live command or implicit SDK call."""

import argparse
import json
from pathlib import Path

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.schemas.intelligence import AnalysisResult
from app.services.analysis_cli import ParsedArtifactRepository
from app.services.gemini import GeminiService
from app.services.reliable_consistency import ReliablePilotConsistency, resume_preflight
from app.storage.intelligence import IntelligenceStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare-resume", "cache-only-resume"])
    parser.add_argument("parsed", type=Path)
    parser.add_argument("--analysis", type=Path, required=True)
    parser.add_argument(
        "--store", type=Path, required=True, help="Explicit isolated new working namespace"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.analysis.stat().st_size > 20_000_000:
            raise ValueError("Prior artifact exists or input is oversized")
        # Refuse to alter old ledgers even accidentally via cache-only accounting.
        if any(
            part.lower() in {"stage03-validation", "stage03b-validation", "stage03c-validation"}
            for part in args.store.resolve().parts
        ):
            raise ValueError("Historical ledger namespace is immutable")
        documents = ParsedArtifactRepository(args.parsed)
        source = AnalysisResult.model_validate_json(args.analysis.read_bytes())
        config = Settings()
        store = IntelligenceStore(args.store, config.intelligence_limits)

        def forbidden(**kwargs):
            raise AssertionError("Stage 3D cannot initialize a provider")

        service = ReliablePilotConsistency(
            documents, store, GeminiService(config, store, client_factory=forbidden)
        )
        value = (
            resume_preflight(service, source)
            if args.command == "prepare-resume"
            else service.resume_failed_phase(source).model_dump(mode="json")
        )
        atomic_json(args.output, json.dumps(value, ensure_ascii=False, indent=2))
        print(json.dumps(dict(status="ok", live_requests=0)))
        return 0
    except (ValueError, OSError, DocumentError):
        print(
            json.dumps(
                dict(status="failed", message="Invalid, incompatible or unsafe consistency input.")
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
