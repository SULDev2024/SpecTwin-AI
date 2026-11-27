"""Offline extension of the existing unified CLI; no live executor is introduced."""

import hashlib
import json
import uuid
from pathlib import Path
from time import perf_counter

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.integration.coverage import full_document_plan
from app.integration.execution import ExecutionService
from app.integration.synthetic import run_synthetic
from app.reporting.fixtures import seed_pilot
from app.schemas.integration import IntegrationRequest
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore

ROOT = Path(__file__).resolve().parents[3]


def safe_directory(path):
    path = path.absolute()
    if path.name.startswith(".env") or any(
        p.is_symlink() or p.is_junction() for p in (path, *path.parents)
    ):
        raise DocumentError("unsafe_output", "Unsafe output directory.", 422)
    for parent, allowed in [
        (ROOT / "data/intelligence", "stage13a-workspace"),
        (ROOT / "docs/artifacts", "stage-13a"),
    ]:
        if path.resolve().is_relative_to(parent.resolve()) and (
            not path.resolve().relative_to(parent.resolve()).parts
            or path.resolve().relative_to(parent.resolve()).parts[0] != allowed
        ):
            raise DocumentError("historical_namespace", "Historical namespaces are immutable.", 409)
    return path


def run(args):
    if (args.authorize_live or args.max_live_requests) and not args.integration_plan:
        raise DocumentError("stage13a_live_disabled", "Live execution is not authorized.", 403)
    output = safe_directory(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    settings = Settings(_env_file=None)
    intelligence = IntelligenceStore(
        safe_directory(args.store or output / "working-artifacts"), settings.intelligence_limits
    )
    documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
    request = None
    parsed_now = False
    parse_seconds = 0
    if args.synthetic:
        if args.integration_plan:
            raise DocumentError(
                "invalid_plan_profile", "Use real document source for full-document planning.", 422
            )
        result = run_synthetic(documents, intelligence, settings, formats=args.formats.split(","))
    else:
        if args.existing_pilot:
            documents, report = seed_pilot(intelligence)
            parsed = documents.get(report.document_id)
            request = IntegrationRequest(
                document_id=report.document_id,
                mode="existing",
                analysis_id=report.analysis_id,
                graph_id=report.graph_id,
                evidence_run_ids=report.evidence_run_ids,
                correction_ids=report.correction_ids,
            )
        else:
            if (
                not args.input
                or args.input.stat().st_size > settings.document_limits.max_file_bytes
            ):
                raise DocumentError("input_required", "Bounded source file required.", 422)
            started = perf_counter()
            parsed = documents.ingest(args.input.read_bytes(), args.input.name).document
            parse_seconds = perf_counter() - started
            parsed_now = True
            request = IntegrationRequest(
                document_id=parsed.content.document_id,
                mode="cache_only"
                if args.cache_only
                else "existing"
                if args.existing or args.analysis_id
                else "document_only",
                analysis_id=args.analysis_id,
            )
        if (
            args.input
            and hashlib.sha256(args.input.read_bytes()).hexdigest() != parsed.content.fingerprint
        ):
            raise DocumentError(
                "source_bytes_mismatch", "Input source differs from selected profile.", 409
            )
        if args.integration_plan:
            analysis = intelligence.get(request.analysis_id) if request.analysis_id else None
            plan = full_document_plan(parsed.content, settings, analysis)
            target = output / ("full-document-plan-" + uuid.uuid4().hex + ".json")
            atomic_json(target, json.dumps(plan, ensure_ascii=False, indent=2))
            print(
                json.dumps(
                    {
                        "status": plan["status"],
                        "plan": str(target),
                        "concrete_extraction_requests": plan["concrete_extraction_requests"],
                        "provisional_total": plan["provisional_source_candidate_scenario"][
                            "estimated_total_requests"
                        ],
                        "actual_provider_attempts": 0,
                    }
                )
            )
            return 2
        request.formalization = "cache_only" if args.formalize_cache else "skip"
        request.semantic_review = "cache_only" if args.semantic_review_cache else "skip"
        request.formats = args.formats.split(",")
        request.resume_id = args.resume
        if args.verification_request:
            from app.schemas.formal import VerificationRequest

            request.verification = VerificationRequest.model_validate_json(
                args.verification_request.read_bytes()
            )
        if args.scenario:
            from app.schemas.simulations import SimulationScenario

            request.scenario = SimulationScenario.model_validate_json(args.scenario.read_bytes())
        result = ExecutionService(documents, intelligence, settings).execute(
            request, parsed_now=parsed_now, parse_seconds=parse_seconds
        )
    target = output / (result.execution_id + ".json")
    atomic_json(target, result.model_dump_json(indent=2))
    print(
        json.dumps(
            {
                "status": result.status,
                "execution_id": result.execution_id,
                "manifest": str(target),
                "artifacts": result.artifacts,
                "actual_provider_attempts": 0,
            }
        )
    )
    return 1 if result.status == "failed" else 2 if result.status == "partial" else 0
