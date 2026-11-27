"""Compact transport adapter using existing grounding, persistence and admission controls."""

import json

from app.document_processing.common import stable_id
from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.schemas.intelligence import (
    CriterionAssessment,
    EvidenceCitation,
    EvidenceReference,
    RequirementQualityAssessment,
    SemanticRequirement,
)
from app.services.compact_context import CompactContext, batches
from app.services.compact_prompts import metadata
from app.services.gemini import InferenceError, cache_identity
from app.services.intelligence import IntelligenceService
from app.storage.intelligence import canonical_hash


class CompactIntelligenceService(IntelligenceService):
    def _extraction_batches(self, context):
        return batches(context, "extraction", context.sources, self.gemini.settings.compact_limits)

    def _extraction_payload(self, context, batch):
        return context.payload(batch)

    def _context(self, document):
        return CompactContext(document)

    def _call(self, document, result, stage, payload, schema, validate):
        stage = "compact_" + stage
        result.prompt_metadata[stage] = metadata(stage)
        _, _, generation, _ = self.gemini.prepare(
            stage, payload, schema, result.request.output_language
        )
        key = cache_identity(
            document,
            stage,
            payload,
            result.request.output_language,
            schema,
            self.gemini.settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        checkpoint = result.batch_checkpoints.get(key)
        if hasattr(self, "context"):
            from app.services.reference_validation import capture_map

            reference_map = capture_map(
                document,
                self.context,
                payload,
                getattr(self, "req_ids", {}),
                stage,
                key,
                metadata(stage),
            )
            maps = result.context_manifest.setdefault("reference_request_maps", {})
            prior = maps.get(key)
            if prior is not None:
                from app.schemas.references import ReferenceMap

                if ReferenceMap.model_validate(prior).mapping_id != reference_map.mapping_id:
                    raise InferenceError(
                        "stale_reference_map", "Stored request source mapping differs."
                    )
                reference_map.tracking = prior.get("tracking", [])
            elif checkpoint:
                reference_map.provenance = "reconstructed_compatible_checkpoint_mapping"
            maps[key] = reference_map.model_dump(mode="json")
            self.active_reference_map = reference_map
            from app.storage.reference_maps import ReferenceMapStore

            ReferenceMapStore(self.store).save(reference_map)
            self.store.save(result)  # Persist exact request map before provider invocation.
        # Checkpoints are scoped to this run, versioned by the entire request identity,
        # and revalidated. They never populate the provider-response cache.
        if checkpoint and not result.request.bypass_cache:
            try:
                if checkpoint.get("checksum") != canonical_hash(checkpoint["response"]):
                    raise ValueError("Checkpoint checksum mismatch")
                parsed = schema.model_validate_json(json.dumps(checkpoint["response"]), strict=True)
                if validate(parsed):
                    self.last_call_valid = True
                    if "checkpoint_reuse" not in result.execution_provenance:
                        result.execution_provenance.append("checkpoint_reuse")
                    return parsed
            except (ValueError, KeyError):
                pass
            result.batch_checkpoints.pop(key, None)
        good = False

        def checked(parsed):
            nonlocal good
            good = validate(parsed)
            return good

        try:
            response, metric = self.gemini.request(
                document, stage, payload, schema, result.request, result.analysis_id, checked
            )
        except InferenceError as exc:
            if hasattr(exc, "metric"):
                self._metric(result, exc.metric)
                if hasattr(self, "active_reference_map"):
                    from app.storage.reference_maps import ReferenceMapStore

                    ReferenceMapStore(self.store).track(self.active_reference_map, exc.metric)
            result.context_manifest.setdefault("unfinished_batches", []).append(key)
            self.store.save(result)
            raise
        self._metric(result, metric)
        if hasattr(self, "active_reference_map"):
            from app.storage.reference_maps import ReferenceMapStore

            ReferenceMapStore(self.store).track(self.active_reference_map, metric)
            self.active_reference_map.tracking.append(
                dict(
                    request_id=metric.request_id, provenance=metric.provenance, status=metric.status
                )
            )
            result.context_manifest["reference_request_maps"][key] = (
                self.active_reference_map.model_dump(mode="json")
            )
        if good:
            result.batch_checkpoints[key] = {
                "stage": stage,
                "provenance": metric.provenance,
                "response": response.model_dump(mode="json"),
                "checksum": canonical_hash(response.model_dump(mode="json")),
            }
        self.last_call_valid = good
        return response

    def _extract(self, document, result):
        context = self.context = self._context(document)
        result.context_manifest = {**result.context_manifest, **context.manifest}
        result.context_manifest["unfinished_batches"] = []
        result.context_manifest["unfinished_stages"] = ["extraction", "individual", "global"]
        result.context_manifest["manifest_scope"] = "prepared_context_not_confirmed_model_review"
        planned = self._extraction_batches(context)
        result.context_manifest["planned_extraction_batches"] = [
            [s["id"] for s in b] for b in planned
        ]
        result.context_manifest["completed_extraction_batches"] = []
        result.limitations.append(
            "Compact extraction resolves full cited source spans locally; actors, separate "
            "constraints and relationships are not independently extracted. "
            "Semantic support remains unverified."
        )
        for batch in planned:
            allowed = {s["id"] for s in batch}
            accepted = []

            def validate(response):
                accepted.clear()
                before = len(result.rejected)
                if not set(response.descriptive_source_ids) <= allowed:
                    raise InferenceError(
                        "invalid_identifiers", "Unknown descriptive source identifier."
                    )
                for item in response.requirements:
                    try:
                        if len(item.source_ids) != len(set(item.source_ids)):
                            raise ValueError("Duplicate source identifier")
                        refs = [context.resolve(s, allowed) for s in item.source_ids]
                        original = "\n".join(ref.quote for ref in refs)
                        if item.original_id and item.original_id not in original:
                            raise ValueError("Original identifier is not supported by evidence")
                        evidence = [
                            EvidenceReference(
                                citation_method="local_source_resolution",
                                cited_source_id=ref.source_id,
                                reference=ref,
                                cited_quote=ref.quote,
                                match="exact",
                            )
                            for ref in refs
                        ]
                        accepted.append(
                            SemanticRequirement(
                                requirement_id=stable_id(
                                    "semantic",
                                    document.document_id,
                                    item.statement,
                                    [(e.reference.source_id, e.reference.quote) for e in evidence],
                                ),
                                original_identifier=item.original_id,
                                original_source_text=original,
                                statement=item.statement,
                                category=item.category,
                                interpretation=item.origin,
                                actor=None,
                                preconditions=[],
                                expected_behavior=None,
                                constraints=[],
                                related_requirement_ids=[],
                                uncertainty=item.uncertainty,
                                evidence=evidence,
                                extraction_method="fixture_replay"
                                if result.request.mode == "fixture"
                                else "gemini",
                            )
                        )
                    except ValueError as exc:
                        self._reject(result, "extraction", "requirement", str(exc), item)
                return before == len(result.rejected)

            response = self._call(
                document,
                result,
                "extraction",
                self._extraction_payload(context, batch),
                CompactExtraction,
                validate,
            )
            result.requirements.extend(accepted)
            if self.last_call_valid and len(accepted) == len(response.requirements):
                result.context_manifest["completed_extraction_batches"].append(
                    [s["id"] for s in batch]
                )
            result.limitations.extend(response.limitations)
            result.coverage.descriptive_source_ids.extend(
                context.references[s].source_id for s in response.descriptive_source_ids
            )
            result.coverage.extraction_source_ids.extend(
                context.references[s].source_id for s in allowed
            )
            result.coverage.extraction_source_block_ids.extend(
                context.references[s].block_id for s in allowed
            )
            self.store.save(result)
        result.requirements = list({r.requirement_id: r for r in result.requirements}.values())
        if not result.requirements:
            result.coverage.partial_reasons.append("No semantic requirements accepted.")
        # Legacy completed_steps records function return; phase acceptance is a separate gate.
        result.completed_steps.append("extraction")
        if "extraction" in result.context_manifest.get("unfinished_stages", []):
            result.context_manifest["unfinished_stages"].remove("extraction")
        self.store.save(result)

    def _inventory(self, result):
        self.req_ids = {
            "R" + str(i + 1): r.requirement_id for i, r in enumerate(result.requirements)
        }
        source_ids = {ref.source_id: alias for alias, ref in self.context.references.items()}
        return [
            {
                "id": alias,
                "original_id": r.original_identifier,
                "t": r.statement,
                "c": r.category.value,
                "origin": r.interpretation,
                "s": [source_ids[e.cited_source_id] for e in r.evidence],
            }
            for alias, r in zip(self.req_ids, result.requirements)
        ]

    def _findings_compact(self, document, result, findings, stage, allowed):
        converted = []
        for finding in findings:
            try:
                data = finding.model_dump()
                data["requirement_ids"] = [self.req_ids[r] for r in finding.requirement_ids]
                data["evidence"] = [
                    EvidenceCitation(
                        source_id=self.context.resolve(e.source_id, allowed).source_id,
                        quote=e.quote,
                        match=e.match,
                    )
                    for e in finding.evidence
                ]
                converted.append(type(finding).model_validate(data))
            except (KeyError, ValueError):
                self._reject(
                    result,
                    stage,
                    "finding",
                    "Unknown or unsupplied evidence source/requirement",
                    finding,
                )
        return self._findings(
            document,
            result,
            converted,
            stage,
            {self.context.references[s].source_id for s in allowed},
        )

    def _individual(self, document, result):
        inventory = self._inventory(result)
        if getattr(self, "reuse_accepted_assessments", False):
            assessed = {a.requirement_id for a in result.assessments}
            inventory = [r for r in inventory if self.req_ids[r["id"]] not in assessed]
        criteria = self.limits.quality_criteria
        for batch in batches(
            self.context, "individual", inventory, self.gemini.settings.compact_limits
        ):
            selected = {r["id"] for r in batch}
            allowed = {s for r in batch for s in r["s"]}
            sources = [s for s in self.context.sources if s["id"] in allowed]
            payload = self.context.payload(sources, batch)
            payload["criteria"] = [c.value for c in criteria]
            accepted, assessments = [], []

            def validate(response):
                accepted.clear()
                assessments.clear()
                before = len(result.rejected)
                seen = set()
                for a in response.assessments:
                    if (
                        a.requirement_id not in selected
                        or a.requirement_id in seen
                        or len(a.outcomes) != len(criteria)
                        or set(a.issue_reasons)
                        != {c.value for c, o in zip(criteria, a.outcomes) if o == "potential_issue"}
                        or any(not reason.strip() for reason in a.issue_reasons.values())
                    ):
                        self._reject(
                            result,
                            "individual",
                            "assessment",
                            "Invalid assessment identifiers/criteria/reasons",
                            a,
                        )
                        continue
                    seen.add(a.requirement_id)
                    assessments.append(
                        RequirementQualityAssessment(
                            requirement_id=self.req_ids[a.requirement_id],
                            criteria=[
                                CriterionAssessment(
                                    criterion=c, outcome=o, reason=a.issue_reasons.get(c.value, "")
                                )
                                for c, o in zip(criteria, a.outcomes)
                            ],
                        )
                    )
                accepted.extend(
                    self._findings_compact(
                        document, result, response.findings, "individual", allowed
                    )
                )
                if seen != selected:
                    result.coverage.partial_reasons.append(
                        "Individual assessment inventory is incomplete."
                    )
                return before == len(result.rejected) and seen == selected

            response = self._call(
                document, result, "individual", payload, CompactIndividual, validate
            )
            result.assessments.extend(assessments)
            result.findings.extend(accepted)
            result.limitations.extend(response.limitations)
            result.coverage.individually_assessed_requirement_ids.extend(
                a.requirement_id for a in assessments
            )
            self.store.save(result)
        result.completed_steps.append("individual")
        if "individual" in result.context_manifest.get("unfinished_stages", []):
            result.context_manifest["unfinished_stages"].remove("individual")
        self.store.save(result)

    def _global(self, document, result):
        inventory = self._inventory(result)
        payload = self.context.payload(requirements=inventory)
        allowed = set(self.context.references)
        sections = set(self.context.sections.values())
        accepted, questions = [], []

        def validate(response):
            accepted.clear()
            questions.clear()
            before = len(result.rejected)
            if not set(response.reviewed_section_ids) <= sections:
                raise InferenceError("invalid_identifiers", "Unknown reviewed heading identifier.")
            for q in response.clarification_questions:
                if not set(q.requirement_ids) <= set(self.req_ids):
                    raise InferenceError(
                        "invalid_identifiers", "Unknown clarification requirement identifier."
                    )
                questions.append(
                    q.model_copy(
                        update={"requirement_ids": [self.req_ids[r] for r in q.requirement_ids]}
                    )
                )
            accepted.extend(
                self._findings_compact(document, result, response.findings, "global", allowed)
            )
            return before == len(result.rejected)

        if result.request.combine_reviews:
            result.limitations.append(
                "Compact profile uses separate individual and global calls; "
                "combine_reviews ignored."
            )
        response = self._call(document, result, "global", payload, CompactGlobal, validate)
        result.findings.extend(accepted)
        result.clarification_questions.extend(questions)
        result.limitations.extend(response.limitations)
        result.coverage.global_strategy = "compact_full_original_sources_and_inventory"
        result.coverage.global_source_ids = [r.source_id for r in self.context.references.values()]
        result.coverage.global_section_ids = [
            s
            for s, alias in self.context.sections.items()
            if alias in response.reviewed_section_ids
        ]
        if set(response.reviewed_section_ids) != sections:
            result.coverage.partial_reasons.append(
                "Global response did not report reviewing every section."
            )
        result.completed_steps.append("global")
        if "global" in result.context_manifest.get("unfinished_stages", []):
            result.context_manifest["unfinished_stages"].remove("global")
        self.store.save(result)

    def _combined(self, document, result):
        self._individual(document, result)
        self._global(document, result)
