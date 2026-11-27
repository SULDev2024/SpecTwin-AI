"""Existing integrated CLI phase extension. All provider gates are explicit."""

import json

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.integration.execution import ExecutionService
from app.integration.live_execution import LiveExecutionService, namespaces
from app.schemas.integration import IntegrationRequest
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore


def run_guarded(args, *, settings=None, client_factory=None):
    inference = False
    try:
        if (
            args.synthetic
            or args.existing_pilot
            or args.cache_only
            or args.formalize_cache
            or args.semantic_review_cache
        ):
            raise DocumentError(
                "phase_mode_conflict",
                "Phase mode cannot mix pilot/fixture/optional inference switches.",
                422,
            )
        read_only = args.integration_plan or args.inspect_checkpoint or args.next_plan
        inference = args.phase in {"extraction", "individual", "global"} and not read_only
        if inference:
            if (
                not args.live
                or not args.authorize_live
                or not 1 <= args.max_live_requests <= 30
                or (args.phase == "extraction" and args.max_live_requests != 1)
            ):
                raise DocumentError(
                    "live_authorization_required",
                    "Live selection, authorization and budget required; extraction cap is one.",
                    403,
                )
        elif args.live or args.authorize_live or args.max_live_requests:
            raise DocumentError(
                "offline_phase_live_forbidden",
                "Planning/inspection/downstream cannot invoke a provider.",
                403,
            )
        if args.store is None:
            raise DocumentError(
                "workspace_required", "An isolated Stage 13B store is required.", 422
            )
        output = args.output_dir.absolute()
        namespaces(output, args.store.absolute())
        output.mkdir(parents=True, exist_ok=True)
        settings = settings or (Settings() if inference else Settings(_env_file=None))
        intelligence = IntelligenceStore(args.store, settings.intelligence_limits)
        documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
        service = LiveExecutionService(
            documents, intelligence, settings, output, client_factory=client_factory
        )
        state = service.checkpoints.load(args.resume) if args.resume else None
        if args.inspect_checkpoint or args.next_plan:
            if not state:
                raise DocumentError("checkpoint_required", "Explicit checkpoint ID required.", 422)
            result = service.plan_next(state) if args.next_plan else state.model_dump(mode="json")
            if args.next_plan:
                atomic_json(
                    output / (state.execution_id + "-next-plan.json"),
                    json.dumps(result, ensure_ascii=False, indent=2),
                )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if state:
            parsed = documents.get(state.analysis.request.document_id)
            if args.input:
                # Compare against immutable fingerprint without exporting source contents.
                import hashlib

                if (
                    hashlib.sha256(args.input.read_bytes()).hexdigest()
                    != parsed.content.fingerprint
                ):
                    raise DocumentError(
                        "checkpoint_incompatible", "Input differs from checkpoint.", 409
                    )
        else:
            if (
                not args.input
                or args.input.stat().st_size > settings.document_limits.max_file_bytes
            ):
                raise DocumentError("input_required", "Bounded source file required.", 422)
            parsed = documents.ingest(args.input.read_bytes(), args.input.name).document
        if args.integration_plan:
            result = service.preflight(parsed.content)
            atomic_json(
                output / "extraction-preflight.json",
                json.dumps(result, ensure_ascii=False, indent=2),
            )
            print(
                json.dumps(
                    {
                        "status": "preflight",
                        "actual_provider_attempts": 0,
                        "plan": str(output / "extraction-preflight.json"),
                    }
                )
            )
            return 0
        if args.phase in {"downstream", "report"}:
            if (
                not state
                or state.identity != service.identity(parsed.content)
                or state.phase_status.get("extraction") != "completed"
            ):
                raise DocumentError(
                    "checkpoint_required",
                    "Compatible accepted extraction checkpoint required.",
                    409,
                )
            run = ExecutionService(documents, intelligence, settings).execute(
                IntegrationRequest(
                    document_id=parsed.content.document_id,
                    mode="existing",
                    analysis_id=state.analysis.analysis_id,
                    prepare_corrections=args.phase == "downstream",
                    formats=args.formats.split(","),
                )
            )
            state.downstream_execution_id = run.execution_id
            service.checkpoints.save(state)
            print(run.model_dump_json())
            return 2 if run.status == "partial" else 1 if run.status == "failed" else 0
        state = ExecutionService(documents, intelligence, settings).execute_phase(
            parsed.content.document_id,
            args.phase,
            output=output,
            live=args.live,
            authorize=args.authorize_live,
            budget=args.max_live_requests,
            resume=args.resume,
            client_factory=client_factory,
        )
        print(
            json.dumps(
                {
                    "execution_id": state.execution_id,
                    "analysis_id": state.analysis.analysis_id,
                    "phase": args.phase,
                    "phase_status": state.phase_status,
                    "remaining_phases": state.remaining_phases,
                    "status": state.status,
                    "checkpoint": str(output / (state.execution_id + ".json")),
                }
            )
        )
        return 0 if state.phase_status.get(args.phase) == "completed" else 2
    except (DocumentError, ValueError, OSError) as exc:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "code": exc.code if isinstance(exc, DocumentError) else "phase_input_invalid",
                    "actual_provider_attempts": 0 if not inference else None,
                }
            )
        )
        return 3
