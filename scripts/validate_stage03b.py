"""Controlled Stage 3B validation. Default is offline; --live has a persistent three-call cap."""

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.config import Settings  # noqa: E402
from app.document_processing.evidence import validate_reference  # noqa: E402
from app.schemas.intelligence import AnalysisRequest  # noqa: E402
from app.services.analysis_cli import ParsedArtifactRepository  # noqa: E402
from app.services.compact_context import CompactContext  # noqa: E402
from app.services.compact_intelligence import CompactIntelligenceService  # noqa: E402
from app.services.gemini import GeminiService  # noqa: E402
from app.services.intelligence import IntelligenceService  # noqa: E402
from app.services.preflight import preflight  # noqa: E402
from app.storage.intelligence import IntelligenceStore  # noqa: E402
from google import genai  # noqa: E402

EXPECTED_SHA = "8c2b35d617f1629bef0871ec058658b51b2dc093b75eadb3cb59487f4e7da6b5"
OUT = ROOT / "docs" / "artifacts" / "stage-03b"
LEDGER = ROOT / "data" / "intelligence" / "stage03b-validation"


def save(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def live_metrics(store):
    with store.connection() as db:
        rows = db.execute(
            "SELECT metrics FROM usage WHERE provenance='live' ORDER BY at"
        ).fetchall()
    return [json.loads(row[0]) if row[0] else {"status": "running_or_abandoned"} for row in rows]


def usage_snapshot(store):
    metrics = live_metrics(store)
    reported = {}
    for field in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens"):
        known = [m[field] for m in metrics if m.get(field) is not None]
        reported[field] = sum(known) if known else None
    return {
        "api_version": "v1beta",
        "actual_live_attempts": len(metrics),
        "requests": metrics,
        "reported_token_subtotals": reported,
        "token_usage_complete": all(m.get("total_tokens") is not None for m in metrics),
        "ledger_usage": store.usage(),
        "ledger_counter_note": (
            "Ledger reported_tokens sums known values only. Zero with "
            "unknown-usage attempts does not mean zero consumption; "
            "use nullable reported_token_subtotals."
        ),
    }


def stage_valid(result, stage):
    if stage not in result.completed_steps or result.rejected:
        return False
    if not result.requirements:
        return False
    if stage in {"individual", "global"}:
        if {a.requirement_id for a in result.assessments} != {
            r.requirement_id for r in result.requirements
        }:
            return False
    if stage == "global" and result.status != "completed":
        return False
    return True


def evidence_check(document, result):
    rows = []
    for kind, items in (("requirement", result.requirements), ("finding", result.findings)):
        for item in items:
            identity = item.requirement_id if kind == "requirement" else item.finding_id
            for evidence in item.evidence:
                validate_reference(document, evidence.reference)
                assert evidence.reference.document_id == document.document_id
                rows.append(
                    {
                        "kind": kind,
                        "id": identity,
                        "source_id": evidence.reference.source_id,
                        "citation_method": evidence.citation_method,
                        "valid": True,
                        "semantic_correctness": "not_independently_verified",
                    }
                )
    return {
        "checked_references": len(rows),
        "invalid_accepted_references": 0,
        "checks": rows,
        "semantic_verification": "not_performed",
    }


def execute(settings, documents, store):
    document = documents.document.content
    attempts = 0

    @contextmanager
    def guarded_client(**kwargs):
        assert kwargs["http_options"].retry_options.attempts == 1
        assert kwargs["http_options"].api_version == "v1beta"
        with genai.Client(**kwargs) as client:

            def generate(**args):
                nonlocal attempts
                if attempts >= 3:
                    raise RuntimeError("Stage 3B hard attempt cap reached")
                assert args["model"] == "gemini-2.5-flash"
                attempts += 1
                return client.models.generate_content(**args)

            yield SimpleNamespace(models=SimpleNamespace(generate_content=generate))

    provider = GeminiService(settings, store, client_factory=guarded_client)
    service = IntelligenceService(documents, store, provider)
    request = AnalysisRequest(
        document_id=document.document_id,
        transport_profile="compact",
        mode="live",
        authorize_live=True,
        max_requests=1,
    )
    result = None
    for cap, stage in enumerate(("extraction", "individual", "global"), 1):
        if result is not None:
            adapter = CompactIntelligenceService(documents, store, provider)
            adapter.context = CompactContext(document)
            inventory = adapter._inventory(result)
            plan = preflight(
                document,
                settings,
                requirements=inventory,
                prior_attempts=len(live_metrics(store)),
                completed_stages=result.completed_steps,
            )
            save("actual-inventory-preflight.json", plan)
            if plan["blockers"]:
                save(
                    "stop.json",
                    {
                        "stage": stage,
                        "reason": "Actual inventory preflight blocked",
                        "blockers": plan["blockers"],
                    },
                )
                break
            request = request.model_copy(
                update={"resume_id": result.analysis_id, "max_requests": cap}
            )
        print(json.dumps({"starting_stage": stage, "cumulative_cap": cap}), flush=True)
        result = service.run(request)
        save("attempt-" + str(cap) + "-result.json", result.model_dump(mode="json"))
        save("analysis-result.json", result.model_dump(mode="json"))
        save("usage-metrics.json", usage_snapshot(store))
        if not stage_valid(result, stage):
            save(
                "stop.json",
                {
                    "stage": stage,
                    "reason": "Stage did not produce fully valid usable results",
                    "status": result.status,
                    "partial_reasons": result.coverage.partial_reasons,
                    "rejected_items": len(result.rejected),
                },
            )
            break
        save("evidence-validation.json", evidence_check(document, result))
        if stage == "extraction":
            save(
                "semantic-requirements.json",
                {
                    "status": "validated",
                    "requirements": [r.model_dump(mode="json") for r in result.requirements],
                    "categories": dict(Counter(r.category for r in result.requirements)),
                },
            )
        elif stage == "individual":
            save(
                "individual-assessments.json",
                {
                    "status": "validated",
                    "assessments": [a.model_dump(mode="json") for a in result.assessments],
                    "findings": [f.model_dump(mode="json") for f in result.findings],
                },
            )
        else:
            save(
                "global-findings.json",
                {
                    "status": "validated",
                    "findings": [
                        f.model_dump(mode="json")
                        for f in result.findings
                        if "global" in f.provenance
                    ],
                },
            )
        print(
            json.dumps(
                {
                    "finished_stage": stage,
                    "requirements": len(result.requirements),
                    "assessments": len(result.assessments),
                    "findings": len(result.findings),
                }
            ),
            flush=True,
        )
    if result is None:
        return
    save(
        "coverage.json",
        {
            "coverage": result.coverage.model_dump(mode="json"),
            "context_manifest": result.context_manifest,
        },
    )
    before = len(live_metrics(store))
    replay_provider = GeminiService(
        settings,
        store,
        client_factory=lambda **_: (_ for _ in ()).throw(
            AssertionError("Cache-only must not initialize the SDK")
        ),
    )
    replay = IntelligenceService(documents, store, replay_provider).run(
        request.model_copy(
            update={
                "mode": "cache_only",
                "authorize_live": False,
                "resume_id": None,
                "max_requests": 3,
            }
        )
    )
    save("cache-only-result.json", replay.model_dump(mode="json"))
    fields = ("requirements", "assessments", "findings")
    save(
        "cache-replay-validation.json",
        {
            "status": "complete"
            if result.status == replay.status == "completed"
            else "incomplete_live_validation",
            "cache_hits": replay.metrics.cache_hits,
            "replay_status": replay.status,
            "additional_live_attempts": len(live_metrics(store)) - before,
            "sdk_initializations": 0,
            "live_requests": replay.metrics.live_attempts,
            "substantive_equality": {f: getattr(result, f) == getattr(replay, f) for f in fields},
            "complete_cache_reuse_verified": result.status == replay.status == "completed"
            and replay.metrics.cache_hits == 3,
            "note": "Equality of empty failed results does not establish cache reuse.",
        },
    )
    save("usage-metrics.json", usage_snapshot(store))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    documents = ParsedArtifactRepository(
        ROOT / "docs" / "artifacts" / "official-sample.parsed.json"
    )
    document = documents.document.content
    assert (
        hashlib.sha256((ROOT / "data" / "samples" / "requirements.md").read_bytes()).hexdigest()
        == EXPECTED_SHA
    )
    assert document.fingerprint == EXPECTED_SHA
    context = CompactContext(document)
    assert len(context.sources) == 82
    assert len(context.manifest["excluded"]) == 42
    settings = Settings()
    settings = settings.model_copy(
        update={
            "intelligence_storage_root": LEDGER,
            "compact_limits": settings.compact_limits.model_copy(
                update={"live_enabled": args.live}
            ),
        }
    )
    assert settings.gemini_model == "gemini-2.5-flash"
    report = preflight(document, settings)
    report["sample_sha256_verified"] = True
    report["sdk_retries"] = 0
    report["expected_batch_counts"] = dict(Counter(r["stage"] for r in report["requests"]))
    save("preflight.json", report)
    if report["blockers"] or report["estimated_request_count"] != 3:
        print("Preflight blocked; zero live requests.")
        return 1
    if not args.live:
        print("Offline preflight passed; no provider requests.")
        return 0
    checks = json.loads((OUT / "offline-checks.json").read_text(encoding="utf-8"))
    assert checks["tests_passed"] and checks["ruff_passed"] and checks["dependencies_passed"]
    store = IntelligenceStore(LEDGER, settings.intelligence_limits)
    if live_metrics(store):
        print("Persistent Stage 3B attempt history exists; refusing another live invocation.")
        return 1
    descriptor = os.open(LEDGER / "live-invocation.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(descriptor)
    execute(settings, documents, store)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
