"""Unified offline execution. Live preparation is distinct from a prohibited Stage 10 live run."""

import argparse
import hashlib
import json
import uuid
from pathlib import Path

from app.core.config import Settings
from app.corrections.engine import CorrectionService
from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.knowledge_graph.construction import build_graph
from app.reporting.fixtures import seed_pilot, seed_synthetic
from app.reporting.service import ReportService
from app.schemas.corrections import CorrectionRequest
from app.schemas.evidence import EvidenceVerificationRequest
from app.schemas.formal import VerificationRequest
from app.schemas.intelligence import AnalysisRequest
from app.schemas.reports import ReportConfiguration, ReportRequest
from app.schemas.simulations import SimulationScenario
from app.services.analysis_cli import ParsedArtifactRepository
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.gemini import GeminiService
from app.services.preflight import preflight
from app.storage.documents import DocumentRepository
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.intelligence import IntelligenceStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore


def forbidden(**kwargs):
    raise AssertionError("Stage 10 cannot initialize a provider client")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    analyze = sub.add_parser("analyze")
    analyze.add_argument("input", type=Path, nargs="?")
    group = analyze.add_mutually_exclusive_group()
    for flag in ("document-only", "cache-only", "existing", "synthetic", "prepare-live", "live"):
        group.add_argument("--" + flag, action="store_true")
    analyze.add_argument("--integrated", action="store_true")
    analyze.add_argument("--integration-plan", action="store_true")
    analyze.add_argument(
        "--phase", choices=["extraction", "individual", "global", "downstream", "report"]
    )
    analyze.add_argument("--inspect-checkpoint", action="store_true")
    analyze.add_argument("--next-plan", action="store_true")
    analyze.add_argument("--formalize-cache", action="store_true")
    analyze.add_argument("--semantic-review-cache", action="store_true")
    analyze.add_argument("--existing-pilot", action="store_true")
    analyze.add_argument("--synthetic-demo", action="store_true")
    analyze.add_argument("--output-dir", type=Path, required=True)
    analyze.add_argument("--store", type=Path)
    analyze.add_argument("--parsed", type=Path)
    analyze.add_argument(
        "--request", type=Path, help="Typed report request with existing artifact identifiers"
    )
    analyze.add_argument("--analysis-id")
    analyze.add_argument("--resume")
    analyze.add_argument("--verification-request", type=Path)
    analyze.add_argument("--scenario", type=Path)
    analyze.add_argument("--formats", default="pdf,json,html,docx,md")
    analyze.add_argument("--language", choices=["ru"], default="ru")
    analyze.add_argument("--max-live-requests", type=int, default=0)
    analyze.add_argument("--authorize-live", action="store_true")
    args = parser.parse_args(argv)
    if args.integrated and args.phase:
        from app.integration.live_cli import run_guarded

        return run_guarded(args)
    if args.live:
        print(
            json.dumps(
                dict(status="blocked", code="stage10_live_forbidden", actual_provider_attempts=0)
            )
        )
        return 3
    try:
        if args.integrated or args.integration_plan:
            from app.integration.cli import run

            return run(args)
        output = args.output_dir.absolute()
        if output.name.startswith(".env") or any(
            p.is_symlink() or p.is_junction() for p in (output, *output.parents)
        ):
            raise ValueError("Unsafe output directory")
        output.mkdir(parents=True, exist_ok=True)
        root = args.store or output / "working-artifacts"
        if any(
            part.lower()
            in {
                "stage03-validation",
                "stage03b-validation",
                "stage03c-validation",
                "stage03d-validation",
                "stage03e-validation",
                "stage09-validation",
            }
            for part in root.resolve().parts
        ):
            raise ValueError("Historical ledger namespaces are immutable")
        settings = Settings()
        store = IntelligenceStore(root, settings.intelligence_limits)
        execution = dict(mode="document-only", completed=[], partial=[], failed=[], skipped={})
        configuration = ReportConfiguration(
            formats=args.formats.split(","),
            language=args.language,
            synthetic_demo=args.synthetic or args.synthetic_demo,
        )
        if args.existing_pilot:
            documents, request = seed_pilot(store)
            execution["mode"] = "existing"
        elif args.synthetic:
            documents, request = seed_synthetic(store)
            execution["mode"] = "synthetic"
        else:
            if (
                not args.input
                or args.input.stat().st_size > settings.document_limits.max_file_bytes
            ):
                raise ValueError("Bounded input document required")
            if args.parsed:
                documents = ParsedArtifactRepository(args.parsed)
                if (
                    hashlib.sha256(args.input.read_bytes()).hexdigest()
                    != documents.document.content.fingerprint
                ):
                    raise DocumentError(
                        "source_bytes_mismatch", "Input bytes differ from parsed snapshot.", 409
                    )
                parsed = documents.document
                execution["completed"].append("compatible_parsed_snapshot_reused")
            else:
                documents = DocumentRepository(
                    output / "source-artifacts", settings.document_limits
                )
                parsed = documents.ingest(args.input.read_bytes(), args.input.name).document
                execution["completed"].append("document_parse_and_persist")
            request = (
                ReportRequest.model_validate_json(args.request.read_bytes())
                if args.request
                else ReportRequest(
                    document_id=parsed.content.document_id,
                    document_fingerprint=parsed.content.fingerprint,
                    analysis_id=args.analysis_id,
                )
            )
            if request.document_id != parsed.content.document_id:
                raise DocumentError(
                    "report_document_mismatch", "Request source differs from input.", 409
                )
            if args.cache_only or args.resume:
                execution["mode"] = "cache-only"
                analysis = CompactIntelligenceService(
                    documents, store, GeminiService(settings, store, client_factory=forbidden)
                ).run(
                    AnalysisRequest(
                        document_id=request.document_id,
                        transport_profile="compact",
                        mode="cache_only",
                        authorize_live=False,
                        max_requests=0,
                        resume_id=args.resume,
                    )
                )
                request.analysis_id = analysis.analysis_id
                execution["completed"].append("cache_only_attempt_no_provider")
                if analysis.status != "completed":
                    execution["partial"].append("semantic_analysis_cache_miss_or_partial")
            elif args.existing or args.analysis_id or args.request:
                execution["mode"] = "existing"
        document = documents.get(request.document_id).content
        if args.input and (args.existing_pilot or args.synthetic):
            if hashlib.sha256(args.input.read_bytes()).hexdigest() != document.fingerprint:
                raise DocumentError(
                    "source_bytes_mismatch", "Selected profile differs from input.", 409
                )
        analysis = store.get(request.analysis_id) if request.analysis_id else None
        if analysis:
            execution["completed"].append("persisted_analysis_retrieved")
        if not request.investigation_id:
            execution["skipped"]["investigation"] = (
                "Совместимое сохраненное расследование не передано; новые роли не вызывали модель."
            )
        if not request.graph_id:
            mode = (
                "synthetic"
                if analysis and analysis.request.mode == "fixture"
                else "validated_analysis"
                if analysis and analysis.requirements
                else "document_only"
            )
            graph = GraphStore(store, documents).save(
                build_graph(
                    document, mode=mode, analysis=analysis if mode != "document_only" else None
                )
            )
            request.graph_id = graph.graph_id
            execution["completed"].append("graph_built_offline")
        if args.verification_request:
            supplied = VerificationRequest.model_validate_json(
                args.verification_request.read_bytes()
            )
            if (
                supplied.document_id != document.document_id
                or supplied.document_fingerprint != document.fingerprint
            ):
                raise DocumentError(
                    "verification_source_mismatch", "Verification source differs.", 409
                )
            result = VerificationStore(store, documents).run(supplied)
            request.verification_ids.append(result.verification_id)
            execution["completed"].append("explicit_formal_request_executed")
        if args.scenario:
            scenario = SimulationScenario.model_validate_json(args.scenario.read_bytes())
            if (
                scenario.rule_request.document_id != document.document_id
                or scenario.rule_request.document_fingerprint != document.fingerprint
            ):
                raise DocumentError("simulation_source_mismatch", "Scenario source differs.", 409)
            result = SimulationStore(store, documents).run(scenario)
            request.simulation_ids.append(result.simulation_id)
            execution["completed"].append("explicit_scenario_executed")
        if analysis and analysis.findings and not request.evidence_run_ids:
            result = EvidenceStore(store, documents).run(
                EvidenceVerificationRequest(
                    document_id=document.document_id,
                    document_fingerprint=document.fingerprint,
                    analysis_id=analysis.analysis_id,
                    graph_id=request.graph_id,
                    verification_ids=request.verification_ids,
                    simulation_ids=request.simulation_ids,
                    mode="fixture" if analysis.request.mode == "fixture" else "offline",
                )
            )
            request.evidence_run_ids = [result.run_id]
            execution["completed"].append("evidence_passports_executed_offline")
        if (
            analysis
            and analysis.findings
            and request.evidence_run_ids
            and not request.correction_ids
        ):
            correction_service = CorrectionService(documents, store)
            for run_id in request.evidence_run_ids:
                for passport in EvidenceStore(store, documents).get(run_id).passports:
                    w = correction_service.create(
                        CorrectionRequest(
                            document_id=document.document_id,
                            document_fingerprint=document.fingerprint,
                            finding_id=passport.finding_id,
                            passport_id=passport.passport_id,
                            analysis_id=analysis.analysis_id,
                            graph_id=request.graph_id,
                            provenance="synthetic_fixture"
                            if passport.provenance.mode == "fixture"
                            else "existing_analysis",
                        )
                    )
                    request.correction_ids.append(w.correction_id)
            execution["completed"].append("draft_corrections_prepared_no_approval")
        if args.prepare_live:
            if not args.authorize_live or not 1 <= args.max_live_requests <= 3:
                raise DocumentError(
                    "future_plan_consent_required",
                    "Future planning requires explicit consent and budget 1..3.",
                    403,
                )
            plan = preflight(document, settings, max_requests=args.max_live_requests)
            plan.update(
                actual_provider_attempts=0,
                effective_live_authorization=False,
                status="prepared_only_stage10_live_forbidden",
            )
            atomic_json(
                output / ("future-live-plan-" + uuid.uuid4().hex + ".json"),
                json.dumps(plan, ensure_ascii=False, indent=2),
            )
            execution["mode"] = "prepare-live"
            execution["completed"].append("future_live_plan_prepared_no_request")
        request.configuration = configuration
        result = ReportService(
            documents, store, output, secrets=(settings.gemini_api_key.get_secret_value(),)
        ).generate(request, execution=execution)
        print(
            json.dumps(
                dict(
                    status=result.manifest.status,
                    report_id=result.report.metadata.report_id,
                    generation_id=result.manifest.generation_id,
                    actual_provider_attempts=0,
                    outputs=[a.filename for a in result.manifest.output_files],
                )
            )
        )
        return (
            1
            if result.manifest.report_status == "failed"
            else 2
            if result.manifest.status == "partial"
            else 0
        )
    except (ValueError, OSError, DocumentError) as exc:
        code = exc.code if isinstance(exc, DocumentError) else "invalid_execution_input"
        print(json.dumps(dict(status="failed", code=code, actual_provider_attempts=0)))
        if (
            args.output_dir.exists()
            and args.output_dir.is_dir()
            and not args.output_dir.is_symlink()
            and not any(
                p.is_symlink() or p.is_junction()
                for p in (args.output_dir.absolute(), *args.output_dir.absolute().parents)
            )
        ):
            atomic_json(
                args.output_dir / ("execution-error-" + uuid.uuid4().hex + ".json"),
                json.dumps(
                    dict(
                        status="failed",
                        code=code,
                        actual_provider_attempts=0,
                        report_generated=False,
                    )
                ),
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
