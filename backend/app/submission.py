"""Bounded coordinator of existing phase, downstream and report services.

Offline latest replay never constructs a provider. Fresh live execution is an explicit
opt-in and stops at the first incomplete phase; recovery remains a separate reviewed task.
"""

import argparse
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.integration.execution import ExecutionService
from app.integration.live_execution import LiveExecutionService
from app.integration.synthetic import run_synthetic
from app.reporting.service import ReportService
from app.schemas.integration import IntegrationRequest
from app.schemas.reports import ReportRequest
from app.storage.demo import latest_database
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from app.storage.reports import ReportStore

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "docs/artifacts/stage-13b/full-v2t"


def execute(
    args,
    *,
    settings=None,
    client_factory=None,
    progress=None,
    cancelled=None,
    consolidate_analysis=False,
    recovery_execution_id=None,
):
    live = args.mode == "live"
    if live != bool(args.authorize_live) or (live and not 1 <= args.max_live_requests <= 30):
        raise DocumentError(
            "authorization_required", "Explicit live authorization and cap required.", 403
        )
    if not live and args.max_live_requests:
        raise DocumentError("offline_budget", "Offline modes require zero live budget.", 403)
    output = args.output_dir.absolute()
    if any(p.is_symlink() or p.is_junction() for p in (output, *output.parents)):
        raise DocumentError("unsafe_output", "Output links are forbidden.", 422)
    if output.exists() and any(output.iterdir()) and not recovery_execution_id:
        raise DocumentError("output_not_empty", "Use a new empty output directory.", 409)
    settings = settings or (Settings() if live else Settings(_env_file=None))
    if (
        not args.input.is_file()
        or args.input.stat().st_size > settings.document_limits.max_file_bytes
    ):
        raise DocumentError("input_required", "Bounded input file required.", 422)
    # Never overwrite a historical namespace, even if an empty directory exists there.
    for historical in (ROOT / "data", ROOT / "docs/artifacts"):
        if output.is_relative_to(historical) and not output.is_relative_to(
            ROOT / "docs/artifacts/stage-13b"
        ):
            raise DocumentError(
                "historical_namespace", "Use a new submission output directory.", 409
            )
    output.mkdir(parents=True, exist_ok=True)
    if live:
        if not output.is_relative_to(ROOT / "docs/artifacts/stage-13b"):
            raise DocumentError(
                "live_namespace", "Live output must be a new Stage 13B namespace.", 422
            )
        suffix = output.relative_to(ROOT / "docs/artifacts/stage-13b")
        storage = ROOT / "data/intelligence/stage13b-workspace" / suffix
        if storage.exists() and not recovery_execution_id:
            raise DocumentError("store_exists", "Fresh live storage required.", 409)
    else:
        storage = output / "working-artifacts"
    documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
    parsed = documents.ingest(args.input.read_bytes(), args.input.name).document
    intelligence = IntelligenceStore(storage, settings.intelligence_limits)
    if args.mode == "synthetic":
        from app.verification.fixtures import build

        expected, _ = build("boolean_conflict")
        if parsed.content.fingerprint != expected.content.fingerprint:
            raise DocumentError(
                "synthetic_source_mismatch",
                "Use the independently authored synthetic demo source.",
                409,
            )
        result = run_synthetic(documents, intelligence, settings)
        receipt = result.model_dump(mode="json")
        receipt["actual_provider_attempts"] = 0
        receipt["demonstration"] = "synthetic_mocked_semantics_real_local_engines"
        result = ReportStore(intelligence.root / "reports").get(receipt["artifacts"]["report"][0])
    elif args.mode == "latest":
        summary = json.loads(
            (ROOT / "docs/artifacts/stage-13b2t/downstream-summary.json").read_bytes()
        )
        source_report = json.loads(
            (ARCHIVE / "submission-report-final-v2/report.json").read_bytes()
        )
        if parsed.content.fingerprint != source_report["metadata"]["document_fingerprint"]:
            raise DocumentError("source_bytes_mismatch", "Input differs from genuine archive.", 409)
        storage.mkdir(parents=True, exist_ok=True)
        original = latest_database(ROOT)
        with sqlite3.connect(original.as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(storage / "intelligence.sqlite3") as target:
                source.backup(target)
        # Document identity includes filename; use the original parsed identity with its bytes.
        for item in (ARCHIVE / "source-artifacts").iterdir():
            shutil.copytree(item, documents.root / item.name, dirs_exist_ok=True)
        meta = source_report["metadata"]
        request = ReportRequest(
            document_id=meta["document_id"],
            document_fingerprint=meta["document_fingerprint"],
            analysis_id=meta["analysis_id"],
            investigation_id=meta["investigation_id"],
            graph_id=meta["graph_id"],
            correction_ids=meta["correction_ids"],
            evidence_run_ids=summary["artifacts"]["evidence"],
        )
        result = ReportService(documents, intelligence).generate(request)
        receipt = {
            "mode": "latest",
            "actual_provider_attempts": 0,
            "source_fingerprint": parsed.content.fingerprint,
            "report_manifest": result.manifest.model_dump(mode="json"),
        }
    else:
        state = None
        if live:
            service = LiveExecutionService(
                documents, intelligence, settings, output, client_factory=client_factory
            )
            historical_attempts = 0
            if recovery_execution_id:
                state = service.checkpoints.load(recovery_execution_id)
                if (
                    not state.recovery
                    or state.analysis.request.document_id != parsed.content.document_id
                ):
                    raise DocumentError(
                        "recovery_checkpoint_required", "Prepared recovery required.", 409
                    )
                historical_attempts = sum(
                    m.provenance == "live" for m in state.analysis.metrics.requests
                )
                # A failed attempt is consumed; another continuation requires another reviewed fork.
                with (output / "resume-invocation.claim").open("xb") as claim:
                    claim.write(b"explicit website resume invocation; no automatic retry")
            remaining = args.max_live_requests
            for phase in ("extraction", "individual", "global"):
                if state and state.phase_status.get(phase) == "completed":
                    continue
                if remaining <= 0 or (cancelled and cancelled()):
                    break
                if progress:
                    progress(phase, state)
                state = service.execute(
                    parsed.content.document_id,
                    phase,
                    live=True,
                    authorize=True,
                    budget=1 if phase == "extraction" else remaining,
                    resume=state.execution_id if state else None,
                )
                actual = sum(m.provenance == "live" for m in state.analysis.metrics.requests)
                remaining = args.max_live_requests - (actual - historical_attempts)
                if progress:
                    progress(phase, state)
                if state.phase_status.get(phase) != "completed":
                    break
        if progress:
            progress("downstream", state)
        investigation = None
        if consolidate_analysis and state and not state.remaining_phases:
            from app.services.gemini import GeminiService
            from app.services.investigations import InvestigationService

            def no_provider(**kwargs):
                raise RuntimeError("Deterministic consolidation cannot construct a provider")

            investigation = InvestigationService(
                documents,
                intelligence,
                GeminiService(settings, intelligence, client_factory=no_provider),
            ).from_completed_analysis(state.analysis)
        request = IntegrationRequest(
            document_id=parsed.content.document_id,
            mode="existing" if state else "document_only",
            analysis_id=investigation.analysis.analysis_id
            if investigation
            else state.analysis.analysis_id
            if state
            else None,
            investigation_id=investigation.investigation_id if investigation else None,
        )
        result = ExecutionService(documents, intelligence, settings).execute(request)
        receipt = result.model_dump(mode="json")
        receipt["actual_provider_attempts"] = (
            sum(m.provenance == "live" for m in state.analysis.metrics.requests) if state else 0
        )
        receipt["authorized_live_cap"] = args.max_live_requests
        if recovery_execution_id:
            receipt["historical_provider_attempts"] = historical_attempts
            receipt["new_provider_attempts"] = (
                receipt["actual_provider_attempts"] - historical_attempts
            )
        result = ReportStore(intelligence.root / "reports").get(receipt["artifacts"]["report"][0])
    manifest = result.manifest
    report_store = ReportStore(intelligence.root / "reports")
    receipt["report_files"] = []
    for artifact in manifest.output_files:
        source = report_store.download(manifest.report_id, artifact.format)
        destination = output / artifact.filename
        shutil.copyfile(source, destination)
        receipt["report_files"].append(destination.name)
    (output / "report-manifest.json").write_text(
        manifest.model_dump_json(indent=2), encoding="utf-8"
    )
    receipt["input_sha256"] = hashlib.sha256(args.input.read_bytes()).hexdigest()
    (output / "submission-manifest.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8"
    )
    if progress:
        progress("finished", state if args.mode != "latest" else None)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--mode", choices=["synthetic", "latest", "document-only", "live"], default="document-only"
    )
    parser.add_argument("--authorize-live", action="store_true")
    parser.add_argument("--max-live-requests", type=int, default=0)
    args = parser.parse_args()
    try:
        result = execute(args)
        status = result.get("report_manifest", result).get("status")
        print(
            json.dumps(
                {
                    "status": status,
                    "manifest": str(args.output_dir / "submission-manifest.json"),
                    "actual_provider_attempts": result["actual_provider_attempts"],
                }
            )
        )
        return 0 if status == "completed" else 2 if status == "partial" else 1
    except (DocumentError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {"status": "blocked", "code": getattr(exc, "code", "input_or_storage_error")}
            )
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
