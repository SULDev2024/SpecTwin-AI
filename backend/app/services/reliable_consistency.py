"""Offline failed-phase-only resume and independently validated consistency records."""

import json
import uuid

from app.document_processing.common import DocumentError, stable_id
from app.schemas.compact import CompactExtraction, CompactIndividual
from app.schemas.intelligence import (
    AnalysisMetrics,
    AnalysisStatus,
    ClarificationQuestion,
    RejectedItem,
)
from app.schemas.references import bound_envelope
from app.services.compact_prompts import metadata
from app.services.gemini import cache_identity
from app.services.pilot_intelligence import PilotContext, PilotIntelligenceService, phase_valid
from app.services.preflight import measure
from app.services.reference_validation import capture_map, validate_envelope
from app.storage.consistency import ConsistencyStore
from app.storage.intelligence import canonical_hash


def reference_contract(mapping):
    return dict(
        version="3d.1",
        source_id=[s.alias for s in mapping.sources],
        requirement_ids=[r.alias for r in mapping.requirements],
        reviewed_section_ids=[s.alias for s in mapping.sections],
        rule="Source S, requirement R, heading H namespaces are not interchangeable.",
        source_format=(
            "Only supplied S aliases in evidence.source_id; no invented R-to-S conversion."
        ),
    )


class ReliablePilotConsistency(PilotIntelligenceService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.validation_report = None
        self.last_capture = None
        self.audit = ConsistencyStore(
            self.store, (self.gemini.settings.gemini_api_key.get_secret_value(),)
        )

    def run(self, request):
        if request.mode == "live":
            raise DocumentError(
                "stage03d_live_forbidden", "Stage 3D has no live execution authorization.", 403
            )
        return super().run(request)

    def prepare_consistency(self, document, result):
        if (
            result.document_fingerprint != document.fingerprint
            or result.parser_version != document.parser_version
        ):
            raise DocumentError("stale_pilot", "Pilot document fingerprint/parser differs.", 409)
        from app.services.investigation_challenger import validate_requirement

        for requirement in result.requirements:
            validate_requirement(document, requirement)
        self.context = PilotContext(document)
        try:
            inventory = self._inventory(result)
        except KeyError:
            raise DocumentError(
                "incompatible_pilot_context", "Requirement evidence is outside the pilot.", 409
            ) from None
        payload = self.context.payload(requirements=inventory)
        provisional = capture_map(
            document,
            self.context,
            payload,
            self.req_ids,
            "compact_global",
            "0" * 64,
            metadata("compact_global"),
        )
        payload["reference_contract"] = reference_contract(provisional)
        schema, policy = bound_envelope(provisional)
        system, content, generation, _ = self.gemini.prepare(
            "compact_global", payload, schema, result.request.output_language
        )
        key = cache_identity(
            document,
            "compact_global",
            payload,
            result.request.output_language,
            schema,
            self.gemini.settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        mapping = capture_map(
            document,
            self.context,
            payload,
            self.req_ids,
            "compact_global",
            key,
            metadata("compact_global"),
        )
        return dict(
            payload=payload,
            schema=schema,
            mapping=mapping,
            policy=policy,
            system=system,
            content=content,
            generation=generation,
        )

    def validate_upstream(self, source):
        """Validate checkpoints/identity without invoking either successful phase."""
        document = self.documents.get(source.request.document_id).content
        self.prepare_consistency(document, source)
        if not phase_valid(source, "extraction") or not phase_valid(source, "individual"):
            raise DocumentError(
                "upstream_not_validated", "Validated upstream phases are required.", 409
            )
        inventory = self._inventory(source)
        aliases = {a for r in inventory for a in r["s"]}
        individual_payload = self.context.payload(
            [s for s in self.context.sources if s["id"] in aliases], inventory
        )
        individual_payload["criteria"] = [c.value for c in self.limits.quality_criteria]
        compatible = {}
        for stage, payload, schema in (
            ("extraction", self.context.payload(), CompactExtraction),
            ("individual", individual_payload, CompactIndividual),
        ):
            system, content, generation, _ = self.gemini.prepare(
                "compact_" + stage, payload, schema, source.request.output_language
            )
            key = cache_identity(
                document,
                "compact_" + stage,
                payload,
                source.request.output_language,
                schema,
                self.gemini.settings.gemini_model,
                {"api_version": "v1beta", "parameters": generation},
            )
            checkpoint = source.batch_checkpoints.get(key)
            if (
                not checkpoint
                or checkpoint["checksum"] != canonical_hash(checkpoint["response"])
                or checkpoint["provenance"] not in {"live", "cache"}
                or source.prompt_metadata.get("compact_" + stage) != metadata("compact_" + stage)
            ):
                raise DocumentError(
                    "incompatible_upstream_checkpoint",
                    "Upstream context/prompt/schema/checksum differs.",
                    409,
                )
            response = schema.model_validate_json(json.dumps(checkpoint["response"]), strict=True)
            if stage == "extraction":
                expected = {}
                for item in response.requirements:
                    refs = [
                        self.context.resolve(a, set(self.context.references))
                        for a in item.source_ids
                    ]
                    identity = stable_id(
                        "semantic",
                        document.document_id,
                        item.statement,
                        [(r.source_id, r.quote) for r in refs],
                    )
                    expected[identity] = item
                if set(expected) != {r.requirement_id for r in source.requirements} or any(
                    r.extraction_method != "gemini"
                    or r.statement != expected[r.requirement_id].statement
                    or r.category != expected[r.requirement_id].category
                    or r.original_identifier != expected[r.requirement_id].original_id
                    or r.uncertainty != expected[r.requirement_id].uncertainty
                    for r in source.requirements
                ):
                    raise DocumentError(
                        "incompatible_upstream_checkpoint",
                        "Retained requirements differ from checkpoint.",
                        409,
                    )
            else:
                expected = {
                    self.req_ids[a.requirement_id]: [
                        dict(criterion=c.value, outcome=o, reason=a.issue_reasons.get(c.value, ""))
                        for c, o in zip(self.limits.quality_criteria, a.outcomes)
                    ]
                    for a in response.assessments
                }
                actual = {
                    a.requirement_id: [c.model_dump(mode="json") for c in a.criteria]
                    for a in source.assessments
                }
                if expected != actual:
                    raise DocumentError(
                        "incompatible_upstream_checkpoint",
                        "Retained assessments differ from checkpoint.",
                        409,
                    )
            compatible[stage] = dict(
                cache_key=key,
                prompt=metadata("compact_" + stage),
                checksum_verified=True,
                repeated_inference=False,
            )
        return compatible

    def _builder(self, document, result, stage, mapping):
        allowed = {s.reference.source_id for s in mapping.sources}

        def build(draft):
            before = len(result.rejected)
            accepted = self._findings(document, result, [draft], stage, allowed)
            reason = (
                result.rejected[-1].reason
                if len(result.rejected) > before
                else "Finding validation failed"
            )
            # Move any rejection into its independent report; persist its original once.
            del result.rejected[before:]
            return accepted, reason

        return build

    def _global(self, document, result):
        self._authorize_consistency(result)
        self._validate_consistency(document, result)

    def _authorize_consistency(self, result):
        if result.request.mode == "live":
            raise DocumentError(
                "stage03d_live_forbidden", "Stage 3D cannot execute live consistency requests.", 403
            )

    def _validate_consistency(self, document, result):
        self.validation_report, self.last_capture = None, None
        prepared = self.prepare_consistency(document, result)
        mapping = prepared["mapping"]

        def validate(response):
            report = validate_envelope(
                document, mapping, response, self._builder(document, result, "global", mapping)
            )
            self.validation_report = report
            # Essential invalid evidence rejects its whole finding; original record is retained.
            for record in report.records:
                if record.status == "rejected":
                    raw = record.original_record
                    result.rejected.append(
                        RejectedItem(
                            stage="global",
                            kind="finding",
                            reason=record.code + ": " + record.reason,
                            payload=raw if isinstance(raw, dict) else {"unparsed_record": raw},
                        )
                    )
            result.context_manifest.setdefault("consistency_validation", {})[
                mapping.request_key
            ] = report.model_dump(mode="json")
            return report.status == "complete"

        def capture(stage, raw, metric):
            self.last_capture = self.audit.capture(stage, raw, metric, mapping)

        previous_sink = self.gemini.response_sink
        self.gemini.response_sink = capture
        try:
            self._call(
                document, result, "global", prepared["payload"], prepared["schema"], validate
            )
        finally:
            self.gemini.response_sink = previous_sink
            if self.last_capture and self.validation_report:
                self.audit.save_validation(
                    self.last_capture,
                    self.validation_report,
                    "validated_complete_json_after_capture",
                )
        report = self.validation_report
        result.findings.extend(report.findings)
        result.clarification_questions.extend(
            ClarificationQuestion.model_validate(q) for q in report.valid_questions
        )
        result.limitations.extend(report.limitations)
        result.coverage.global_source_ids = [s.reference.source_id for s in mapping.sources]
        result.coverage.global_section_ids = list(report.valid_section_ids)
        result.coverage.global_strategy = "request_bound_pilot_consistency_3d"
        unfinished = result.context_manifest.setdefault("unfinished_stages", ["global"])
        if report.status == "complete":
            result.completed_steps.append("global")
            if "global" in unfinished:
                unfinished.remove("global")
        else:
            result.completed_steps = [s for s in result.completed_steps if s != "global"]
            if "global" not in unfinished:
                unfinished.append("global")
            result.coverage.partial_reasons.append(
                "Valid consistency records retained with rejections; phase remains partial."
            )
        self.store.save(result)

    def resume_failed_phase(self, source):
        self.validate_upstream(source)
        if not phase_valid(source, "extraction") or not phase_valid(source, "individual"):
            raise DocumentError(
                "upstream_not_validated",
                "Compatible extraction and assessment checkpoints are required.",
                409,
            )
        result = source.model_copy(deep=True)
        result.analysis_id = "analysis_" + uuid.uuid4().hex
        result.request = self._resume_request(result.request)
        result.status = AnalysisStatus.partial
        result.metrics = AnalysisMetrics()
        result.completed_steps = ["extraction", "individual"]
        result.context_manifest["prior_consistency_rejections"] = [
            r.model_dump(mode="json") for r in result.rejected if r.stage == "global"
        ]
        result.rejected = [r for r in result.rejected if r.stage != "global"]
        result.context_manifest["unfinished_stages"] = ["global"]
        result.context_manifest["resume_origin"] = dict(
            analysis_id=source.analysis_id,
            provenance="retained_historical_live_artifacts",
            repeated_upstream_phases=False,
        )
        result.execution_provenance = ["persisted_validated_upstream_reuse"]
        document = self.documents.get(result.request.document_id).content
        try:
            self._global(document, result)  # Deliberately no _extract/_individual invocation.
        except Exception as exc:
            from app.services.gemini import InferenceError

            if not isinstance(exc, InferenceError):
                raise
            result.coverage.partial_reasons.append(exc.category + ": " + exc.message)
        return self._finish(result)

    def _resume_request(self, request):
        return request.model_copy(
            update=dict(
                mode="cache_only",
                authorize_live=False,
                max_requests=0,
                resume_id=None,
                bypass_cache=False,
            )
        )

    def reprocess_capture(self, identity, source):
        from app.schemas.references import ConsistencyEnvelope, ReferenceMap

        capture = self.audit.get_capture(identity)
        document = self.documents.get(source.request.document_id).content
        mapping = ReferenceMap.model_validate(capture["mapping"])
        response = ConsistencyEnvelope.model_validate_json(capture["raw_text"], strict=True)
        result = source.model_copy(deep=True)
        report = validate_envelope(
            document, mapping, response, self._builder(document, result, "global", mapping)
        )
        self.audit.save_validation(
            identity, report, "reprocessed_stored_response_" + capture["provenance"]
        )
        return report


def resume_preflight(service, source):
    upstream = service.validate_upstream(source)
    document = service.documents.get(source.request.document_id).content
    prepared = service.prepare_consistency(document, source)
    measurements = measure(prepared["system"], prepared["content"], prepared["generation"])
    if not phase_valid(source, "extraction") or not phase_valid(source, "individual"):
        raise ValueError("Upstream checkpoints do not validate")
    return dict(
        version="3d.1",
        upstream_checkpoint_compatibility=upstream,
        status="prepared_not_authorized_not_executed",
        scope="partial_document",
        authorization_granted=False,
        proposed_stage="3E",
        maximum_proposed_provider_attempts=1,
        executed_provider_attempts=0,
        repeat_extraction=False,
        repeat_individual_assessment=False,
        prior_analysis_id=source.analysis_id,
        restore_requirements=len(source.requirements),
        restore_assessments=len(source.assessments),
        coverage_manifest=service.context.manifest,
        reference_mapping=prepared["mapping"].model_dump(mode="json"),
        payload=prepared["payload"],
        system_instruction=prepared["system"],
        content=prepared["content"],
        generation=prepared["generation"],
        schema_policy=prepared["policy"],
        measurements=measurements,
        corrected_consistency_cache_key=prepared["mapping"].request_key,
        timeout_seconds=service.gemini.settings.intelligence_limits.timeout_seconds,
        sdk_attempts=1,
        automatic_retries=0,
        independent_semantic_review="not_run",
        limitations=[
            "Offline schema guidance is unvalidated live; deterministic checks remain mandatory.",
            "The Stage 3C lifetime allowance is exhausted; do not reuse/reset its ledger or lock.",
        ],
    )
