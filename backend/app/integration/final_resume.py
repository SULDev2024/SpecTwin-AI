"""Bounded Stage 13B.2T continuation through the centralized single-attempt provider."""

import argparse
import json
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace

from app.document_processing.cli import atomic_json
from app.integration.quotation_recovery import assessment_records
from app.integration.reference_resume import findings
from app.schemas.intelligence import (
    AnalysisRequest,
    AnalysisResult,
    AnalysisStatus,
    RejectedItem,
    RequirementQualityAssessment,
)
from app.schemas.references import ReferenceMap
from app.services.compact_context import CompactContext
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.final_reference import (
    VERSION,
    TAssessment,
    TFinding,
    TGlobal,
    TIndividual,
    convert_finding,
    metadata,
)
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.intelligence import deduplicate
from app.services.investigation_challenger import validate_requirement
from app.services.reference_validation import Resolver, capture_map
from app.storage.intelligence import IntelligenceStore, canonical_hash
from app.storage.provider_diagnostics import SENSITIVE, ProviderDiagnostics


def disclosure(analysis):
    complete = {a.requirement_id for a in analysis.assessments}
    return {
        "complete_count": len(complete),
        "total": len(analysis.requirements),
        "incomplete_requirement_ids": [
            "R" + str(i + 1)
            for i, r in enumerate(analysis.requirements)
            if r.requirement_id not in complete
        ],
        "individual_phase_complete": "individual" in analysis.completed_steps,
        "global_depends_on_individual_verdicts": False,
    }


def request_plan(document, analysis, stage, settings, provider, targets):
    context = CompactContext(document)
    adapter = CompactIntelligenceService.__new__(CompactIntelligenceService)
    adapter.context = context
    inventory = adapter._inventory(analysis)
    individual = stage.endswith("individual")
    inventory = [r for r in inventory if not individual or adapter.req_ids[r["id"]] in targets]
    payload = context.payload(requirements=inventory)
    # Deterministic geometry for every Markdown table, without selecting expected defects.
    # Models can cite two actual rows of one block without guessing Unicode offsets.
    for source in payload["sources"]:
        source["character_count"] = len(source["t"])
        if source["t"].lstrip().startswith("|"):
            cursor, spans = 0, []
            for number, line in enumerate(source["t"].splitlines(keepends=True), 1):
                spans.append({"line": number, "start": cursor, "end": cursor + len(line)})
                cursor += len(line)
            source["available_line_spans"] = spans
    payload["criteria"] = [c.value for c in settings.intelligence_limits.quality_criteria]
    if not individual:
        payload["individual_assessment_status"] = disclosure(analysis)
    schema = TIndividual if individual else TGlobal
    system, content, generation, estimate = provider.prepare(stage, payload, schema, "ru")
    # The old density estimate understated narrative. New allowance deliberately includes
    # many distinct claims; it is NOT a maximum finding count or a provider usage prediction.
    expected = 6000 if individual else 12000
    room = generation["max_output_tokens"] - generation["thinking_config"]["thinking_budget"]
    if estimate > settings.compact_limits.max_input_tokens or expected + 2500 > room:
        raise ValueError("Prepared concise review does not fit input/output envelope")
    key = cache_identity(
        document,
        stage,
        payload,
        "ru",
        schema,
        settings.gemini_model,
        {"api_version": "v1beta", "parameters": generation},
    )
    mapping = capture_map(document, context, payload, adapter.req_ids, stage, key, metadata(stage))
    assert json.loads(content[content.index("\n") + 1 :]) == payload
    return {
        "stage": stage,
        "requirement_ids": [adapter.req_ids[r["id"]] for r in inventory],
        "requirement_aliases": [r["id"] for r in inventory],
        "payload": payload,
        "mapping": mapping.model_dump(mode="json"),
        "cache_key": key,
        "approximate_input_tokens": estimate,
        "expected_output_tokens": expected,
        "maximum_output_tokens": generation["max_output_tokens"],
        "thinking_budget": generation["thinking_config"]["thinking_budget"],
        "headroom": room - expected,
        "estimated_total_tokens": estimate
        + expected
        + generation["thinking_config"]["thinking_budget"],
        "reserved_total_tokens": estimate + generation["max_output_tokens"],
        "timeout_seconds": 240,
        "serialized_contents_hash": canonical_hash(content),
        "schema_hash": canonical_hash(schema.model_json_schema()),
        "prompt_metadata": metadata(stage),
    }


def prepare(document, recovery, settings, provider):
    analysis = AnalysisResult.model_validate(recovery["analysis"]).model_copy(deep=True)
    complete = {a.requirement_id for a in analysis.assessments}
    targets = set(recovery["target_requirement_ids"])
    if targets != {r.requirement_id for r in analysis.requirements} - complete:
        raise ValueError("Target scope differs from incomplete assessment inventory")
    for requirement in analysis.requirements:
        validate_requirement(document, requirement)
    requests = [
        request_plan(document, analysis, stage, settings, provider, targets)
        for stage in ("reference_t_individual", "reference_t_global")
    ]
    return {
        "version": VERSION,
        "recovery_hash": canonical_hash(recovery),
        "requests": requests,
        "maximum_authorized_attempts": 2,
        "actual_provider_attempts": 0,
        "estimated_total_tokens": sum(r["estimated_total_tokens"] for r in requests),
        "reserved_total_tokens": sum(r["reserved_total_tokens"] for r in requests),
        "global_dependency": (
            "valid complete extraction and original evidence; independent of individual verdicts"
        ),
    }


def global_gate(document, analysis, original_targets, provider_error=None):
    if provider_error not in {None, "truncated_response", "invalid_structured_response"}:
        return {"safe": False, "reason": "Provider/admission failure; no dependent request"}
    try:
        for requirement in analysis.requirements:
            validate_requirement(document, requirement)
        remaining = {r.requirement_id for r in analysis.requirements} - {
            a.requirement_id for a in analysis.assessments
        }
        if not remaining <= set(original_targets):
            raise ValueError("Previously complete assessment inventory changed")
        CompactContext(document)
        return {
            "safe": True,
            "reason": "Global contract uses complete extraction and original evidence only",
            "individual_assessment_status": disclosure(analysis),
        }
    except ValueError:
        return {"safe": False, "reason": "Essential extraction/source inputs invalid"}


def apply_records(document, analysis, request, raw, *, envelope_complete):
    stage = request["stage"]
    individual = stage.endswith("individual")
    mapping = ReferenceMap.model_validate(request["mapping"])
    accepted, quarantined, provenance, assessment_support = [], [], [], []
    for record in raw.get("findings", []):
        try:
            wire = TFinding.model_validate(record)
            converted = convert_finding(wire)
            kept, rejected, refs = findings(document, analysis, mapping, [converted], stage)
            if rejected:
                quarantined.append({"original_record": record, "reason": rejected[0]["reason"]})
            else:
                accepted.extend(kept)
                provenance.extend(refs)
                for f in kept:
                    for criterion in {wire.criterion, *wire.related_criteria}:
                        assessment_support.append(
                            SimpleNamespace(requirement_ids=f.requirement_ids, criterion=criterion)
                        )
        except ValueError as exc:
            quarantined.append({"original_record": record, "reason": str(exc)})
    analysis.findings = deduplicate(analysis.findings + accepted)
    for f in accepted:
        analysis.finding_inference_ids.setdefault(f.finding_id, []).append(request["cache_key"])
    analysis.context_manifest.setdefault("reference_evidence", []).extend(provenance)
    phase = {
        "accepted_findings": [f.finding_id for f in accepted],
        "quarantine": quarantined,
        "envelope_complete": envelope_complete,
        "coverage_complete": raw.get("coverage_complete") is True,
        "original_wire_records": raw,
    }
    for q in quarantined:
        analysis.rejected.append(
            RejectedItem(
                stage=stage, kind="finding", reason=q["reason"], payload=q["original_record"]
            )
        )
    if individual:
        records, invalid = [], []
        for record in raw.get("assessments", []):
            try:
                assessment = TAssessment.model_validate(record)
                records.append(assessment.model_dump(mode="json", exclude={"uncertainty"}))
            except ValueError as exc:
                invalid.append({"original_record": record, "reason": str(exc)})
        complete, partial, other_invalid = assessment_records(
            records,
            mapping,
            request["payload"]["criteria"],
            assessment_support,
            [
                q["original_record"]
                for q in quarantined
                if isinstance(q["original_record"], dict) and "criterion" in q["original_record"]
            ],
        )
        invalid.extend(other_invalid)
        by_id = {a.requirement_id: a for a in analysis.assessments}
        by_id.update(
            {
                a["requirement_id"]: RequirementQualityAssessment.model_validate(a["assessment"])
                for a in complete
            }
        )
        analysis.assessments = list(by_id.values())
        analysis.coverage.individually_assessed_requirement_ids = list(by_id)
        phase.update(complete=complete, partial=partial, invalid=invalid)
        valid = (
            envelope_complete
            and phase["coverage_complete"]
            and not quarantined
            and not invalid
            and not partial
            and len(by_id) == len(analysis.requirements)
        )
    else:
        resolver = Resolver(document, mapping)
        sections, questions, issues = [], [], []
        for h in raw.get("reviewed_section_ids", []):
            try:
                sections.append(resolver.resolve(h, "section", "reviewed_section_ids", []))
            except ValueError:
                issues.append("invalid_reviewed_section")
        from app.schemas.intelligence import ClarificationQuestion

        for q in raw.get("clarification_questions", []):
            try:
                q = ClarificationQuestion.model_validate(q)
                questions.append(
                    q.model_copy(
                        update={
                            "requirement_ids": [
                                resolver.resolve(r, "requirement", "question", [])
                                for r in q.requirement_ids
                            ]
                        }
                    )
                )
            except ValueError:
                issues.append("invalid_clarification_reference")
        analysis.clarification_questions.extend(questions)
        analysis.coverage.global_section_ids = sorted(set(sections))
        analysis.coverage.global_source_ids = list(resolver.sources.values())
        analysis.coverage.global_strategy = (
            "reference_t_full_inventory_original_sources_independent_of_individual_verdicts"
        )
        phase["response_issues"] = issues
        valid = (
            envelope_complete
            and phase["coverage_complete"]
            and not quarantined
            and not issues
            and set(sections) == set(resolver.sections.values())
        )
    phase["validation_complete"] = valid
    analysis.coverage.accepted_findings = len(analysis.findings)
    analysis.coverage.rejected_findings = sum(r.kind == "finding" for r in analysis.rejected)
    return phase, valid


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
    source_root=None,
    client_factory=None,
    cancelled=None,
):
    if not live or not authorize or budget != 2:
        raise ValueError("Explicit authorization and maximum two-request bound required")
    if plan != prepare(document, recovery, settings, GeminiService(settings, None)):
        raise ValueError("Prepared continuation is incompatible")
    from app.integration.live_execution import namespaces

    namespaces(output.absolute(), store_root.absolute())
    if output.exists() or store_root.exists():
        raise ValueError("Continuation requires fresh versioned namespaces")
    output.mkdir(parents=True)
    store_root.mkdir(parents=True)
    (store_root / "invocation.claim").write_text(
        "Stage13B.2T: two attempts maximum; no retry", encoding="utf8"
    )
    if source_root is not None:
        import hashlib

        original = source_root / document.document_id / ("original." + document.file_format)
        if hashlib.sha256(original.read_bytes()).hexdigest() != document.fingerprint:
            raise ValueError("Original source bytes differ from checkpoint fingerprint")
        shutil.copytree(
            source_root / document.document_id, output / "source-artifacts" / document.document_id
        )
    settings = settings.model_copy(deep=True)
    settings.compact_limits.live_enabled = True
    settings.intelligence_limits.timeout_seconds = 240
    store = IntelligenceStore(store_root, settings.intelligence_limits)
    analysis = AnalysisResult.model_validate(recovery["analysis"]).model_copy(deep=True)
    initial_metrics = len(analysis.metrics.requests)
    analysis.analysis_id = "analysis_" + uuid.uuid4().hex
    analysis.status = AnalysisStatus.partial
    analysis.request = AnalysisRequest(
        document_id=document.document_id,
        mode="live",
        transport_profile="compact",
        authorize_live=True,
        max_requests=2,
    )
    analysis.context_manifest["prior_execution_limitations"] = list(analysis.limitations)
    analysis.limitations = [
        "Source integrity does not establish semantic truth; independent semantic review not run. "
        "No exhaustive semantic extraction claim."
    ]
    analysis.coverage.partial_reasons = []
    state = {
        "version": VERSION,
        "status": "partial",
        "plan": plan,
        "analysis": {},
        "phases": {},
        "actual_requests": [],
    }
    diagnostics = ProviderDiagnostics(
        store_root / "restricted-responses",
        secrets=(settings.gemini_api_key.get_secret_value(),),
        allowed_stages={"reference_t_individual", "reference_t_global"},
    )
    diagnostics.preflight()
    provider = GeminiService(settings, store, client_factory=client_factory)

    def response_check(stage, raw, metric):
        secret = settings.gemini_api_key.get_secret_value()
        if (secret and secret in raw) or SENSITIVE.search(raw):
            raise InferenceError("sensitive_response", "Sensitive response withheld")

    provider.response_sink = response_check

    def save():
        state["actual_live_requests"] = sum(
            m.provenance == "live" for m in analysis.metrics.requests[initial_metrics:]
        )
        state["analysis"] = analysis.model_dump(mode="json")
        store.save(analysis)
        atomic_json(
            output / "final-reference-execution.json",
            json.dumps(state, ensure_ascii=False, indent=2),
        )

    save()
    last_error = None
    for planned in plan["requests"]:
        if cancelled and cancelled():
            break
        stage = planned["stage"]
        if stage.endswith("global"):
            gate = global_gate(document, analysis, recovery["target_requirement_ids"], last_error)
            state["global_dependency_decision"] = gate
            save()
            if not gate["safe"]:
                break
        request = request_plan(
            document, analysis, stage, settings, provider, set(recovery["target_requirement_ids"])
        )
        state["actual_requests"].append(request)
        analysis.context_manifest.setdefault("reference_request_maps", {})[request["cache_key"]] = (
            request["mapping"]
        )
        analysis.prompt_metadata[stage] = metadata(stage)
        atomic_json(
            output / (stage + "-outgoing.json"), json.dumps(request, ensure_ascii=False, indent=2)
        )
        save()
        mapping = ReferenceMap.model_validate(request["mapping"])
        provider.candidate_sink = lambda s, response, metric: diagnostics.capture(
            s, response, metric, mapping
        )

        def validate(response):
            phase, valid = apply_records(
                document,
                analysis,
                request,
                response.model_dump(mode="json"),
                envelope_complete=True,
            )
            state["phases"][stage] = phase
            return valid

        try:
            _, metric = provider.request(
                document,
                stage,
                request["payload"],
                TIndividual if stage.endswith("individual") else TGlobal,
                analysis.request,
                analysis.analysis_id,
                validate,
            )
            analysis.metrics.requests.append(metric)
            state["phases"][stage]["status"] = metric.status
            if metric.status == "success":
                analysis.completed_steps.append(stage.rsplit("_", 1)[-1])
            last_error = None
        except InferenceError as exc:
            analysis.metrics.requests.append(exc.metric)
            last_error = exc.category
            state["phases"][stage] = {"status": "failed", "error": exc.category}
            if (
                exc.category in {"truncated_response", "invalid_structured_response"}
                and diagnostics.last_capture
            ):
                from app.integration.final_received_prefix import complete_prefix_records

                diag = json.loads(
                    (diagnostics.root / (diagnostics.last_capture + ".json")).read_text(
                        encoding="utf8"
                    )
                )
                text = diag["candidates"][0].get("text")
                if text:
                    try:
                        raw = json.loads(text)
                    except json.JSONDecodeError:
                        try:
                            arrays, _ = complete_prefix_records(
                                text, scalar_keys={"coverage_complete"}
                            )
                            raw = {
                                k: [r["record"] for r in v["records"]]
                                if "records" in v
                                else v["value"]
                                for k, v in arrays.items()
                            }
                        except ValueError:
                            raw = {}
                    if not isinstance(raw, dict):
                        raw = {}
                    phase, _ = apply_records(
                        document, analysis, request, raw, envelope_complete=False
                    )
                    phase.update(
                        status="failed",
                        error=exc.category,
                        recovery_method="complete received records only; no JSON repair",
                    )
                    state["phases"][stage] = phase
        save()
        if stage.endswith("global"):
            break
    complete = len(analysis.assessments)
    global_complete = "global" in analysis.completed_steps
    if (
        complete == len(analysis.requirements)
        and "individual" in analysis.completed_steps
        and global_complete
    ):
        analysis.status = AnalysisStatus.completed
        state["status"] = "semantic_phases_completed"
    else:
        analysis.coverage.partial_reasons.append(
            "Individual or global phase remains incomplete; see current phase checkpoints"
        )
    analysis.limitations.append(
        f"Current execution: {complete}/{len(analysis.requirements)} complete assessments; "
        f"global completed: {global_complete}. Independent semantic verification not run."
    )
    save()
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("recovery", "source-root", "plan", "output-dir", "store"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--authorize-live", action="store_true")
    parser.add_argument("--max-live-requests", type=int, default=0)
    args = parser.parse_args()
    if not args.live or not args.authorize_live or args.max_live_requests != 2:
        parser.error("Explicit live flags and exactly two maximum attempts required")
    from app.core.config import Settings
    from app.storage.documents import DocumentRepository

    recovery = json.loads(args.recovery.read_text(encoding="utf8"))
    plan = json.loads(args.plan.read_text(encoding="utf8"))
    document = (
        DocumentRepository(args.source_root)
        .get(recovery["analysis"]["request"]["document_id"])
        .content
    )
    state = execute(
        document,
        recovery,
        plan,
        args.output_dir,
        args.store,
        Settings(),
        live=True,
        authorize=True,
        budget=2,
        source_root=args.source_root,
    )
    print(
        json.dumps(
            {"status": state["status"], "actual_live_requests": state["actual_live_requests"]}
        )
    )
    return 0 if state["status"] == "semantic_phases_completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
