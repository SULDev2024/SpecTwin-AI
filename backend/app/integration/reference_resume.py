"""Target-only reference review preparation and explicitly bounded future execution.

Stage 13B.2R uses --plan-only exclusively. The live path is tested with mocks only.
"""

import argparse
import json
import math
import shutil
import uuid
from pathlib import Path

from app.core.config import Settings
from app.document_processing.cli import atomic_json
from app.integration.quotation_recovery import assessment_records
from app.schemas.intelligence import AnalysisRequest, AnalysisResult, AnalysisStatus, FindingDraft
from app.services.compact_context import CompactContext
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.intelligence import IntelligenceService, deduplicate
from app.services.reference_evidence import (
    VERSION,
    ReferenceGlobal,
    ReferenceIndividual,
    local_evidence,
    metadata,
)
from app.services.reference_validation import Resolver, capture_map
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore, canonical_hash
from app.storage.provider_diagnostics import SENSITIVE, ProviderDiagnostics


def prepare(document, recovery, settings, provider):
    analysis = AnalysisResult.model_validate(recovery["analysis"])
    context = CompactContext(document)
    adapter = CompactIntelligenceService.__new__(CompactIntelligenceService)
    adapter.context = context
    inventory = adapter._inventory(analysis)
    targets = set(recovery["target_requirement_ids"])
    if targets != {r.requirement_id for r in analysis.requirements} - {
        a.requirement_id for a in analysis.assessments
    }:
        raise ValueError("Recovery target inventory is inconsistent")
    criteria = [c.value for c in settings.intelligence_limits.quality_criteria]
    requests = []
    for stage, schema in (
        ("reference_individual", ReferenceIndividual),
        ("reference_global", ReferenceGlobal),
    ):
        selected = [
            r for r in inventory if stage.endswith("global") or adapter.req_ids[r["id"]] in targets
        ]
        if stage.endswith("individual") and not selected:
            continue
        if stage.endswith("global") and "global" in analysis.completed_steps:
            continue
        payload = context.payload(requirements=selected)
        payload["criteria"] = criteria
        _, _, generation, estimate = provider.prepare(stage, payload, schema, "ru")
        # Historical observed rate is a planning estimate, not an output guarantee.
        output = math.ceil(6003 / 33 * len(selected)) if stage.endswith("individual") else 6000
        room = generation["max_output_tokens"] - generation["thinking_config"]["thinking_budget"]
        if output + 1500 > room or estimate > settings.compact_limits.max_input_tokens:
            raise ValueError(
                "Request does not fit conservative input/output envelope; split target scope"
            )
        key = cache_identity(
            document,
            stage,
            payload,
            "ru",
            schema,
            settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        mapping = capture_map(
            document, context, payload, adapter.req_ids, stage, key, metadata(stage)
        )
        requests.append(
            {
                "number": len(requests) + 1,
                "stage": stage,
                "requirement_ids": [adapter.req_ids[r["id"]] for r in selected],
                "requirement_aliases": [r["id"] for r in selected],
                "requirement_count": len(selected),
                "source_block_count": len(context.sources),
                "approximate_input_tokens": estimate,
                "maximum_output_tokens": generation["max_output_tokens"],
                "thinking_budget": generation["thinking_config"]["thinking_budget"],
                "expected_output_tokens": output,
                "estimated_total_tokens": estimate
                + output
                + generation["thinking_config"]["thinking_budget"],
                "reserved_total_tokens": estimate + generation["max_output_tokens"],
                "depends_on": []
                if stage.endswith("individual")
                else ["all merged inventory assessments complete", *([1] if requests else [])],
                "cache_key": key,
                "payload": payload,
                "mapping": mapping.model_dump(mode="json"),
            }
        )
    return {
        "version": VERSION,
        "recovery_hash": canonical_hash(recovery),
        "model": "gemini-2.5-flash",
        "requests": requests,
        "maximum_live_requests": len(requests),
        "estimated_total_tokens": sum(r["estimated_total_tokens"] for r in requests),
        "reserved_total_tokens": sum(r["reserved_total_tokens"] for r in requests),
        "actual_live_requests": 0,
        "cache_reuse": (
            "Extracted requirements and complete assessments reused locally; new review keys"
        ),
    }


def findings(document, analysis, mapping, candidates, stage):
    """Keep model claims/relevance separate from locally selected original evidence."""
    resolver = Resolver(document, mapping)
    validator = IntelligenceService.__new__(IntelligenceService)
    accepted, rejected, provenance = [], [], []
    for candidate in candidates:
        try:
            if not candidate.explanation.strip():
                raise ValueError("Finding explanation is required")
            operations = []
            req_ids = [
                resolver.resolve(r, "requirement", "requirement_ids", operations)
                for r in candidate.requirement_ids
            ]
            evidence = [local_evidence(document, mapping, e) for e in candidate.evidence]
            data = candidate.model_dump(mode="json")
            data["requirement_ids"] = req_ids
            data["evidence"] = [
                dict(source_id=e["cited_source_id"], quote=e["reference"]["quote"], match="exact")
                for e in evidence
            ]
            draft = FindingDraft.model_validate(data)
            scratch = analysis.model_copy(deep=True)
            scratch.rejected = []
            built = validator._findings(
                document, scratch, [draft], stage, set(resolver.sources.values())
            )
            if not built:
                raise ValueError(scratch.rejected[-1].reason)
            for f in built:
                for e, resolved in zip(f.evidence, evidence):
                    e.citation_method = "local_source_resolution"
                    e.evidence_scope = resolved["granularity"]
                    e.relevance_explanation = resolved["model_relevance"]
                provenance.append({"finding_id": f.finding_id, "evidence": evidence})
            accepted.extend(built)
        except ValueError as exc:
            rejected.append(
                {"original_record": candidate.model_dump(mode="json"), "reason": str(exc)}
            )
    return accepted, rejected, provenance


def execute(
    document,
    recovery,
    plan,
    output,
    store_root,
    settings,
    *,
    live,
    authorize,
    budget,
    client_factory=None,
    source_root=None,
):
    """One-shot two-phase invocation. Failed attempts consume admission; no retries."""
    if not live or not authorize or not 1 <= budget <= 2 or budget != len(plan["requests"]):
        raise ValueError("Explicit live authorization and exact prepared request cap required")
    if plan != prepare(document, recovery, settings, GeminiService(settings, None)):
        raise ValueError("Prepared request plan is incompatible")
    # Both are new namespaces. Refuse overwrite/re-entry after success, failure or crash.
    from app.integration.live_execution import namespaces

    namespaces(output.absolute(), store_root.absolute())
    if output.exists() or store_root.exists():
        raise ValueError("Use a fresh versioned live namespace; prior attempts remain immutable")
    output.mkdir(parents=True)
    store_root.mkdir(parents=True)
    (store_root / "invocation.claim").write_text(
        "bounded reference continuation; no retries", encoding="utf8"
    )
    if source_root is not None:
        import hashlib

        source = source_root / document.document_id
        original = source / ("original." + document.file_format)
        if hashlib.sha256(original.read_bytes()).hexdigest() != document.fingerprint:
            raise ValueError("Original source fingerprint differs")
        shutil.copytree(source, output / "source-artifacts" / document.document_id)
    settings = settings.model_copy(deep=True)
    settings.compact_limits.live_enabled = True
    store = IntelligenceStore(store_root, settings.intelligence_limits)
    analysis = AnalysisResult.model_validate(recovery["analysis"])
    analysis.analysis_id = "analysis_" + uuid.uuid4().hex
    analysis.status = AnalysisStatus.partial
    analysis.request = AnalysisRequest(
        document_id=document.document_id,
        mode="live",
        transport_profile="compact",
        authorize_live=True,
        max_requests=budget,
    )
    initial_metrics = len(analysis.metrics.requests)
    # Register immutable source under the new namespace without touching its parent.
    state = {"version": VERSION, "status": "partial", "plan": plan, "analysis": {}, "phases": {}}
    diagnostics = ProviderDiagnostics(
        store_root / "restricted-responses",
        secrets=(settings.gemini_api_key.get_secret_value(),),
        allowed_stages={"reference_individual", "reference_global"},
    )
    diagnostics.preflight()
    provider = GeminiService(settings, store, client_factory=client_factory)

    def check_response(stage, raw, metric):
        secret = settings.gemini_api_key.get_secret_value()
        if (secret and secret in raw) or SENSITIVE.search(raw):
            raise InferenceError("sensitive_response", "Sensitive candidate content rejected")

    provider.response_sink = check_response

    def save():
        state["actual_live_requests"] = sum(
            m.provenance == "live" for m in analysis.metrics.requests[initial_metrics:]
        )
        state["analysis"] = analysis.model_dump(mode="json")
        store.save(analysis)
        atomic_json(
            output / "reference-execution.json", json.dumps(state, ensure_ascii=False, indent=2)
        )

    save()
    for request in plan["requests"]:
        stage = request["stage"]
        from app.schemas.references import ReferenceMap

        mapping = ReferenceMap.model_validate(request["mapping"])
        schema = ReferenceIndividual if stage.endswith("individual") else ReferenceGlobal
        provider.candidate_sink = lambda s, response, metric: diagnostics.capture(
            s, response, metric, mapping
        )

        def validate(response):
            accepted, quarantined, provenance = findings(
                document, analysis, mapping, response.findings, stage
            )
            analysis.findings = deduplicate(analysis.findings + accepted)
            analysis.context_manifest.setdefault("reference_evidence", []).extend(provenance)
            state["phases"][stage] = {"quarantine": quarantined}
            if stage.endswith("individual"):
                complete, partial, invalid = assessment_records(
                    [a.model_dump(mode="json") for a in response.assessments],
                    mapping,
                    request["payload"]["criteria"],
                    accepted,
                    [r["original_record"] for r in quarantined],
                )
                from app.schemas.intelligence import RequirementQualityAssessment

                by_id = {a.requirement_id: a for a in analysis.assessments}
                by_id.update(
                    {
                        a["requirement_id"]: RequirementQualityAssessment.model_validate(
                            a["assessment"]
                        )
                        for a in complete
                    }
                )
                analysis.assessments = list(by_id.values())
                state["phases"][stage].update(partial=partial, invalid=invalid)
                analysis.coverage.individually_assessed_requirement_ids = list(by_id)
                return (
                    not quarantined
                    and not partial
                    and not invalid
                    and len(by_id) == len(analysis.requirements)
                )
            resolver = Resolver(document, mapping)
            sections = [
                resolver.resolve(h, "section", "reviewed_section_ids", [])
                for h in response.reviewed_section_ids
            ]
            analysis.coverage.global_section_ids = sections
            analysis.coverage.global_source_ids = list(resolver.sources.values())
            analysis.coverage.global_strategy = (
                "reference_full_original_sources_and_merged_inventory"
            )
            for question in response.clarification_questions:
                analysis.clarification_questions.append(
                    question.model_copy(
                        update={
                            "requirement_ids": [
                                resolver.resolve(r, "requirement", "question", [])
                                for r in question.requirement_ids
                            ]
                        }
                    )
                )
            return not quarantined and set(sections) == set(resolver.sections.values())

        try:
            _, metric = provider.request(
                document,
                stage,
                request["payload"],
                schema,
                analysis.request,
                analysis.analysis_id,
                validate,
            )
            analysis.metrics.requests.append(metric)
            state["phases"][stage]["status"] = metric.status
            if metric.status != "success":
                save()
                return state
            analysis.completed_steps.append(stage.removeprefix("reference_"))
        except (InferenceError, ValueError) as exc:
            if isinstance(exc, InferenceError):
                analysis.metrics.requests.append(exc.metric)
            state["phases"].setdefault(stage, {})["error"] = (
                exc.category if isinstance(exc, InferenceError) else "local_validation_failed"
            )
            save()
            return state
        save()
    state["status"] = "semantic_phases_completed"
    analysis.status = AnalysisStatus.completed
    analysis.coverage.accepted_findings = len(analysis.findings)
    analysis.coverage.partial_reasons = [
        reason
        for reason in analysis.coverage.partial_reasons
        if reason != "Offline recovery: partial assessments require evidence review"
    ]
    if "assessment_recovery" in analysis.context_manifest:
        analysis.context_manifest["assessment_recovery"]["resolved_requirement_ids"] = [
            a.requirement_id for a in analysis.assessments
        ]
    save()
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovery", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--authorize-live", action="store_true")
    parser.add_argument("--max-live-requests", type=int, default=0)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--store", type=Path)
    args = parser.parse_args()
    if args.plan_only and (args.live or args.authorize_live or args.max_live_requests):
        parser.error("Planning forbids all live flags")
    if not args.plan_only and (
        not args.live
        or not args.authorize_live
        or not 1 <= args.max_live_requests <= 2
        or args.output_dir is None
        or args.store is None
    ):
        parser.error(
            "Execution requires explicit live flags, prepared cap and isolated output/store"
        )
    settings = Settings(_env_file=None) if args.plan_only else Settings()
    recovery = json.loads(args.recovery.read_text(encoding="utf8"))
    if "phases" in recovery and recovery.get("version") == VERSION:
        previous = recovery
        analysis = AnalysisResult.model_validate(previous["analysis"])
        complete = {a.requirement_id for a in analysis.assessments}
        recovery = {
            "analysis": previous["analysis"],
            "target_requirement_ids": [
                r.requirement_id for r in analysis.requirements if r.requirement_id not in complete
            ],
            "prior_execution_hash": canonical_hash(previous),
        }
    document = (
        DocumentRepository(args.source_root)
        .get(recovery["analysis"]["request"]["document_id"])
        .content
    )
    prepared = prepare(document, recovery, settings, GeminiService(settings, None))
    if args.plan_only:
        if args.plan.exists():
            raise ValueError("Plan already exists; use a new version")
        atomic_json(args.plan, json.dumps(prepared, ensure_ascii=False, indent=2))
        print(
            json.dumps(
                {
                    "status": "planned",
                    "actual_live_requests": 0,
                    "request_count": len(prepared["requests"]),
                }
            )
        )
    else:
        plan = json.loads(args.plan.read_text(encoding="utf8"))
        state = execute(
            document,
            recovery,
            plan,
            args.output_dir,
            args.store,
            settings,
            live=args.live,
            authorize=args.authorize_live,
            budget=args.max_live_requests,
            source_root=args.source_root,
        )
        print(json.dumps({"status": state["status"]}))
        return 0 if state["status"] == "semantic_phases_completed" else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
