"""Sequential reusable intelligence service, not multi-agent orchestration."""

import json
import uuid
from datetime import UTC, datetime

from app.document_processing.common import DocumentError, normalize, stable_id
from app.document_processing.evidence import (
    all_references,
    block_reference,
    lookup_source,
    validate_reference,
)
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisResult,
    AnalysisStatus,
    CombinedResponse,
    DefectFinding,
    EvidenceReference,
    ExtractionResponse,
    GlobalResponse,
    IndividualResponse,
    RejectedItem,
    SemanticRequirement,
    VerificationStatus,
)
from app.services.gemini import InferenceError
from app.services.prompts import prompt_metadata


def ground(document, citations, allowed_sources=None):
    references = {ref.source_id: ref for ref in all_references(document)}
    blocks = {block.block_id: block for block in document.blocks}
    grounded = []
    for citation in citations:
        ref = references.get(citation.source_id)
        if ref is None or (
            allowed_sources is not None and citation.source_id not in allowed_sources
        ):
            raise ValueError("Unknown or unsupplied evidence source")
        validate_reference(document, ref)
        if not citation.quote.strip():
            raise ValueError("Empty evidence quotation")
        normalizations = None
        if citation.match == "exact":
            offset = ref.quote.find(citation.quote)
            if offset < 0:
                raise ValueError("Quotation does not match original source")
            # Derive excerpt offsets from original text; never invent geometry.
            exact = block_reference(
                blocks[ref.block_id], ref.start + offset, ref.start + offset + len(citation.quote)
            )
        else:
            from app.services.reference_evidence import quotation_equal

            checked = quotation_equal(ref.quote, citation.quote, citation.match)
            if not checked["valid"]:
                raise ValueError("Normalized quotation must match the supplied source range")
            exact = ref
            normalizations = checked["operations"]
        validate_reference(document, exact)
        grounded.append(
            EvidenceReference(
                cited_source_id=citation.source_id,
                reference=exact,
                cited_quote=citation.quote,
                match=citation.match,
                normalization_operations=normalizations,
            )
        )
    return grounded


def deduplicate(findings):
    unique = {}
    for finding in findings:
        identity = (
            finding.category,
            finding.criterion,
            tuple(sorted(finding.requirement_ids)),
            tuple(
                sorted(
                    (e.reference.block_id, e.reference.start, e.reference.end)
                    for e in finding.evidence
                )
            ),
            normalize(finding.related_behavior),
            normalize(finding.explanation),
            finding.severity,
            normalize(finding.impact),
            finding.recommendation.kind,
            normalize(finding.recommendation.text),
        )
        if identity in unique:
            previous = unique[identity]
            previous.provenance = sorted(set(previous.provenance + finding.provenance))
        else:
            unique[identity] = finding
    return list(unique.values())


class IntelligenceService:
    def __init__(self, documents, store, gemini):
        self.documents, self.gemini, self.store = documents, gemini, store
        self.limits = gemini.limits

    def run(self, request):
        if request.transport_profile == "compact" and type(self) is IntelligenceService:
            from app.services.compact_intelligence import CompactIntelligenceService

            return CompactIntelligenceService(self.documents, self.store, self.gemini).run(request)
        document = self.documents.get(request.document_id).content
        now = datetime.now(UTC)
        previous = None
        if request.resume_id:
            result = self.store.get(request.resume_id)
            previous = result.model_copy(deep=True)
            original = result.request
            if (
                result.document_fingerprint != document.fingerprint
                or original.document_id != request.document_id
                or original.output_language != request.output_language
                or original.transport_profile != request.transport_profile
                or (original.mode == "fixture") != (request.mode == "fixture")
            ):
                raise DocumentError(
                    "resume_mismatch", "Resume inputs or execution mode differ.", 409
                )
            result.request = request
            # Revalidate cached steps; persisted live attempts still consume the same budget.
            result.requirements, result.assessments, result.findings = [], [], []
            result.rejected, result.completed_steps, result.clarification_questions = [], [], []
            result.coverage = AnalysisCoverage(total_source_blocks=len(document.blocks))
            result.metrics = type(result.metrics)()
            result.prompt_metadata = {}
        else:
            result = AnalysisResult(
                analysis_id="analysis_" + uuid.uuid4().hex,
                request=request,
                status=AnalysisStatus.pending,
                document_fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                created_at=now,
                updated_at=now,
                coverage=AnalysisCoverage(total_source_blocks=len(document.blocks)),
            )
        result.status = AnalysisStatus.running
        result.execution_provenance = []
        result.limitations = []
        result.coverage.skipped_or_unsupported = [
            w.code for w in document.warnings if w.affects_completeness
        ]
        self.store.save(result)
        if document.status != "complete":
            result.coverage.partial_reasons.append("Document extraction is " + document.status)
        if document.status == "failed":
            result.status = AnalysisStatus.failed
            return self._finish(result)
        try:
            self._extract(document, result)
            if request.combine_reviews:
                self._combined(document, result)
            else:
                self._individual(document, result)
                self._global(document, result)
            incomplete = bool(result.coverage.partial_reasons or result.rejected)
            result.status = AnalysisStatus.partial if incomplete else AnalysisStatus.completed
        except InferenceError as exc:
            result.coverage.partial_reasons.append(exc.category + ": " + exc.message)
            if exc.category in {
                "rate_limit",
                "quota_exhaustion",
                "daily_quota_exhaustion",
                "provider_cooldown",
                "local_daily_limit",
                "local_minute_limit",
                "local_estimated_token_limit",
                "local_concurrency_limit",
            }:
                result.status = AnalysisStatus.quota_blocked
            else:
                result.status = (
                    AnalysisStatus.partial
                    if (
                        result.completed_steps
                        or result.requirements
                        or result.coverage.extraction_source_ids
                    )
                    else AnalysisStatus.failed
                )
        if previous and previous.requirements and not result.requirements:
            # A failed revalidation must not erase the last useful checkpoint.
            result.requirements = previous.requirements
            result.assessments = previous.assessments
            result.findings = previous.findings
            result.rejected = previous.rejected + result.rejected
            result.execution_provenance.append("checkpoint_reuse")
            result.completed_steps = previous.completed_steps
            result.coverage.extraction_source_ids = previous.coverage.extraction_source_ids
            result.coverage.extraction_source_block_ids = (
                previous.coverage.extraction_source_block_ids
            )
            result.coverage.individually_assessed_requirement_ids = (
                previous.coverage.individually_assessed_requirement_ids
            )
            result.coverage.partial_reasons.append(
                "Prior validated checkpoint retained after failed resume."
            )
            if result.status == AnalysisStatus.failed:
                result.status = AnalysisStatus.partial
        return self._finish(result)

    def _finish(self, result):
        result.findings = deduplicate(result.findings)
        result.coverage.extracted_requirements = len(result.requirements)
        result.coverage.accepted_findings = len(result.findings)
        result.coverage.rejected_findings = sum(item.kind == "finding" for item in result.rejected)
        result.updated_at = datetime.now(UTC)
        self.store.save(result)
        return result

    def _reject(self, result, stage, kind, reason, item):
        result.rejected.append(
            RejectedItem(
                stage=stage, kind=kind, reason=reason, payload=item.model_dump(mode="json")
            )
        )
        if (
            "source" in reason.lower()
            or "evidence" in reason.lower()
            or "quotation" in reason.lower()
        ):
            result.coverage.invalid_evidence_references += 1

    def _call(self, document, result, stage, payload, schema, validate):
        result.prompt_metadata[stage] = prompt_metadata(stage)
        try:
            response, metric = self.gemini.request(
                document, stage, payload, schema, result.request, result.analysis_id, validate
            )
        except InferenceError as exc:
            if hasattr(exc, "metric"):
                self._metric(result, exc.metric)
            self.store.save(result)
            raise
        self._metric(result, metric)
        return response

    def _metric(self, result, metric):
        m = result.metrics
        m.requests.append(metric)
        m.live_attempts += metric.provenance == "live"
        m.cache_hits += metric.provenance == "cache"
        m.cache_misses += metric.cache_status == "miss"
        m.fixture_replays += metric.provenance == "fixture_replay"
        m.blocked_requests += metric.provenance == "blocked"
        if metric.provenance == "live":
            m.reported_total_tokens += metric.total_tokens or 0
            m.token_usage_complete &= metric.total_tokens is not None
        if metric.provenance not in result.execution_provenance:
            result.execution_provenance.append(metric.provenance)

    def _sources(self, document):
        records = []
        for block in document.blocks:
            references = [block.source]
            if len(block.original_text) + 1000 > self.limits.max_input_characters - 10000:
                fragments = [
                    ref
                    for chunk in document.chunks
                    for ref in chunk.sources
                    if ref.block_id == block.block_id
                ]
                references = (
                    sorted(
                        {ref.source_id: ref for ref in fragments}.values(),
                        key=lambda ref: (ref.start, ref.end),
                    )
                    or references
                )
            for ref in references:
                records.append(
                    {
                        "source_id": ref.source_id,
                        "block_id": block.block_id,
                        "kind": block.kind,
                        "section_id": ref.location.section_id,
                        "heading_path": ref.location.heading_path,
                        "text": ref.quote,
                    }
                )
        return records

    def _batches(self, items, overhead=10000):
        budget = self.limits.max_input_characters - overhead
        batch, size = [], 0
        for item in items:
            length = len(json.dumps(item, ensure_ascii=False))
            if batch and size + length > budget:
                yield batch
                batch, size = [], 0
            if length > budget:
                raise InferenceError(
                    "oversized_source",
                    "Source block exceeds the input budget; reparse or increase the limit.",
                )
            batch.append(item)
            size += length
        if batch:
            yield batch

    @staticmethod
    def _context_sources(sources, stage):
        fields = {"source_id", "kind", "text"}
        fields.add("heading_path" if stage == "extraction" else "section_id")
        return [
            {key: value for key, value in source.items() if key in fields} for source in sources
        ]

    def _extract(self, document, result):
        for batch in self._batches(self._sources(document)):
            allowed = {item["source_id"] for item in batch}
            accepted = []

            def validate(response):
                accepted.clear()
                before = len(result.rejected)
                keys = [item.key for item in response.requirements]
                if (
                    len(keys) != len(set(keys))
                    or not set(response.descriptive_source_ids) <= allowed
                ):
                    raise InferenceError(
                        "invalid_identifiers", "Extraction keys/source inventory are invalid."
                    )
                keyed = {}
                for item in response.requirements:
                    try:
                        if not set(item.related_keys) <= set(keys):
                            raise ValueError("Unknown related requirement key")
                        evidence = ground(document, item.evidence, allowed)
                        original = "\n".join(e.reference.quote for e in evidence)
                        supporting_sources = "\n".join(
                            lookup_source(document, e.cited_source_id).quote for e in evidence
                        )
                        if (
                            item.original_identifier
                            and item.original_identifier not in supporting_sources
                        ):
                            raise ValueError("Original identifier is not supported by evidence")
                        identity = stable_id(
                            "semantic",
                            document.document_id,
                            item.statement,
                            [(e.reference.source_id, e.reference.quote) for e in evidence],
                        )
                        keyed[item.key] = identity
                        accepted.append(
                            SemanticRequirement(
                                requirement_id=identity,
                                original_identifier=item.original_identifier,
                                original_source_text=original,
                                statement=item.statement,
                                category=item.category,
                                interpretation=item.interpretation,
                                actor=item.actor,
                                preconditions=item.preconditions,
                                expected_behavior=item.expected_behavior,
                                constraints=item.constraints,
                                related_requirement_ids=[],
                                uncertainty=item.uncertainty,
                                evidence=evidence,
                                extraction_method="fixture_replay"
                                if result.request.mode == "fixture"
                                else "gemini",
                            )
                        )
                    except (ValueError, DocumentError) as exc:
                        self._reject(result, "extraction", "requirement", str(exc), item)
                for item, requirement in zip(
                    [item for item in response.requirements if item.key in keyed], accepted
                ):
                    requirement.related_requirement_ids = [
                        keyed[key] for key in item.related_keys if key in keyed
                    ]
                    if any(key not in keyed for key in item.related_keys):
                        requirement.uncertainty.append(
                            "Related requirement was rejected during evidence validation."
                        )
                return len(result.rejected) == before

            response = self._call(
                document,
                result,
                "extraction",
                {"sources": self._context_sources(batch, "extraction")},
                ExtractionResponse,
                validate,
            )
            result.requirements.extend(accepted)
            result.coverage.descriptive_source_ids.extend(response.descriptive_source_ids)
            result.limitations.extend(response.limitations)
            result.coverage.extraction_source_ids.extend(item["source_id"] for item in batch)
            result.coverage.extraction_source_block_ids.extend(item["block_id"] for item in batch)
            self.store.save(result)
        # Deduplicate identical evidence, retaining distinct original-ID occurrences.
        result.requirements = list(
            {item.requirement_id: item for item in result.requirements}.values()
        )
        original_ids = [r.original_identifier for r in result.requirements if r.original_identifier]
        if len(original_ids) != len(set(original_ids)):
            result.limitations.append(
                "Duplicate original requirement identifiers retained separately."
            )
        result.coverage.extraction_source_block_ids = list(
            dict.fromkeys(result.coverage.extraction_source_block_ids)
        )
        result.coverage.extraction_source_ids = list(
            dict.fromkeys(result.coverage.extraction_source_ids)
        )
        result.completed_steps.append("extraction")
        self.store.save(result)

    def _inventory(self, result):
        return [
            {
                "requirement_id": r.requirement_id,
                "original_identifier": r.original_identifier,
                "statement": r.statement,
                "category": r.category,
                "interpretation": r.interpretation,
                "actor": r.actor,
                "constraints": r.constraints,
                "evidence": [
                    {"source_id": e.cited_source_id, "quote": e.reference.quote} for e in r.evidence
                ],
            }
            for r in result.requirements
        ]

    def _findings(self, document, result, findings, stage, allowed_sources):
        accepted = []
        ids = {r.requirement_id for r in result.requirements}
        for item in findings:
            try:
                if not set(item.requirement_ids) <= ids:
                    raise ValueError("Unknown affected requirement identifier")
                evidence = ground(document, item.evidence, allowed_sources)
                if item.category in {"contradiction", "acceptance_mismatch", "api_inconsistency"}:
                    sides = {
                        (e.reference.block_id, e.reference.start, e.reference.end) for e in evidence
                    }
                    if len(sides) < 2:
                        raise ValueError(
                            "Conflicting-behavior finding requires two distinct evidence spans"
                        )
                identity = stable_id(
                    "finding",
                    item.category,
                    item.criterion,
                    item.severity,
                    sorted(item.requirement_ids),
                    [(e.reference.block_id, e.reference.start, e.reference.end) for e in evidence],
                    normalize(item.explanation),
                    normalize(item.related_behavior),
                    normalize(item.impact),
                    item.recommendation.model_dump(),
                )
                accepted.append(
                    DefectFinding(
                        finding_id=identity,
                        category=item.category,
                        criterion=item.criterion,
                        requirement_ids=item.requirement_ids,
                        severity=item.severity,
                        explanation=item.explanation,
                        impact=item.impact,
                        related_behavior=item.related_behavior,
                        evidence=evidence,
                        recommendation=item.recommendation,
                        verification_status=VerificationStatus.source_validated_semantics_unverified,
                        provenance=[stage],
                    )
                )
            except (ValueError, DocumentError) as exc:
                self._reject(result, stage, "finding", str(exc), item)
        return accepted

    def _individual(self, document, result):
        for batch in self._batches(self._inventory(result)):
            selected = {item["requirement_id"] for item in batch}
            # Use canonical block IDs so citations are stable across extraction subranges.
            needed = {
                e.cited_source_id
                for r in result.requirements
                if r.requirement_id in selected
                for e in r.evidence
            }
            evidence = [item for item in self._sources(document) if item["source_id"] in needed]
            accepted, assessments = [], []

            def validate(response):
                accepted.clear()
                assessments.clear()
                before = len(result.rejected)
                seen = set()
                for assessment in response.assessments:
                    criteria = [item.criterion for item in assessment.criteria]
                    if (
                        assessment.requirement_id not in selected
                        or assessment.requirement_id in seen
                        or set(criteria) != set(self.limits.quality_criteria)
                        or len(criteria) != len(set(criteria))
                    ):
                        self._reject(
                            result,
                            "individual",
                            "assessment",
                            "Invalid assessment identifiers/criteria",
                            assessment,
                        )
                    else:
                        seen.add(assessment.requirement_id)
                        assessments.append(assessment)
                if seen != selected:
                    result.coverage.partial_reasons.append(
                        "Individual assessment inventory is incomplete."
                    )
                accepted.extend(
                    self._findings(
                        document,
                        result,
                        response.findings,
                        "individual",
                        {item["source_id"] for item in evidence},
                    )
                )
                return len(result.rejected) == before and seen == selected

            payload = {
                "requirements": batch,
                "sources": self._context_sources(evidence, "individual"),
                "criteria": [criterion.value for criterion in self.limits.quality_criteria],
                "external_knowledge_criteria": ["feasibility", "necessity"],
                "external_knowledge_rule": "Use not_assessable without sufficient source facts.",
            }
            response = self._call(
                document, result, "individual", payload, IndividualResponse, validate
            )
            result.assessments.extend(assessments)
            result.findings.extend(accepted)
            result.limitations.extend(response.limitations)
            result.coverage.individually_assessed_requirement_ids.extend(
                a.requirement_id for a in assessments
            )
            self.store.save(result)
        result.completed_steps.append("individual")
        self.store.save(result)

    def _global(self, document, result):
        sources = self._sources(document)
        inventory = self._inventory(result)
        sections = [
            section.model_dump(include={"section_id", "title", "level", "parent_id"})
            for section in document.sections
        ]
        payload = {
            "requirements": inventory,
            "section_manifest": sections,
            "sources": self._context_sources(sources, "global"),
        }
        if len(json.dumps(payload, ensure_ascii=False)) + 8000 > self.limits.max_input_characters:
            # Retrieve original sources across chunk and section boundaries.
            selected_ids = {e.cited_source_id for r in result.requirements for e in r.evidence}
            selected = [source for source in sources if source["source_id"] in selected_ids]
            payload["sources"] = self._context_sources(selected, "global")
            result.coverage.global_strategy = "inventory_manifest_and_targeted_original_sources"
            result.coverage.partial_reasons.append(
                "Targeted global context; omitted sources and relationships are not fully covered."
            )
        else:
            result.coverage.global_strategy = "whole_document_sources_and_cross_section_inventory"
        allowed = {item["source_id"] for item in payload["sources"]}
        accepted = []

        def validate(response):
            accepted.clear()
            before = len(result.rejected)
            if not set(response.reviewed_section_ids) <= {s.section_id for s in document.sections}:
                raise InferenceError(
                    "invalid_identifiers", "Global response invents section identifiers."
                )
            ids = {r.requirement_id for r in result.requirements}
            if any(not set(q.requirement_ids) <= ids for q in response.clarification_questions):
                raise InferenceError(
                    "invalid_identifiers", "Clarification question invents requirement identifiers."
                )
            accepted.extend(self._findings(document, result, response.findings, "global", allowed))
            return len(result.rejected) == before

        response = self._call(document, result, "global", payload, GlobalResponse, validate)
        result.findings.extend(accepted)
        result.clarification_questions.extend(response.clarification_questions)
        result.coverage.global_section_ids = list(dict.fromkeys(response.reviewed_section_ids))
        result.coverage.global_source_ids = list(allowed)
        if set(response.reviewed_section_ids) != {s.section_id for s in document.sections}:
            result.coverage.partial_reasons.append(
                "Global response did not report reviewing every section."
            )
        result.limitations.extend(response.limitations)
        result.completed_steps.append("global")
        self.store.save(result)

    def _combined(self, document, result):
        """Explicit small-document optimization, retaining distinct individual/global contracts."""
        sources = self._context_sources(self._sources(document), "global")
        selected = {r.requirement_id for r in result.requirements}
        allowed = {source["source_id"] for source in sources}
        sections = {s.section_id for s in document.sections}
        assessments, individual, global_findings = [], [], []

        def validate(response):
            assessments.clear()
            individual.clear()
            global_findings.clear()
            before = len(result.rejected)
            seen = set()
            for assessment in response.individual.assessments:
                criteria = [c.criterion for c in assessment.criteria]
                if (
                    assessment.requirement_id not in selected
                    or assessment.requirement_id in seen
                    or set(criteria) != set(self.limits.quality_criteria)
                    or len(criteria) != len(set(criteria))
                ):
                    self._reject(
                        result,
                        "individual",
                        "assessment",
                        "Invalid assessment identifiers/criteria",
                        assessment,
                    )
                else:
                    seen.add(assessment.requirement_id)
                    assessments.append(assessment)
            if seen != selected:
                result.coverage.partial_reasons.append(
                    "Combined individual inventory is incomplete."
                )
            review = response.global_review
            if not set(review.reviewed_section_ids) <= sections:
                raise InferenceError(
                    "invalid_identifiers", "Global response invents section identifiers."
                )
            if any(not set(q.requirement_ids) <= selected for q in review.clarification_questions):
                raise InferenceError(
                    "invalid_identifiers", "Clarification question invents requirement identifiers."
                )
            individual.extend(
                self._findings(
                    document, result, response.individual.findings, "individual", allowed
                )
            )
            global_findings.extend(
                self._findings(document, result, review.findings, "global", allowed)
            )
            return len(result.rejected) == before and seen == selected

        payload = {
            "requirements": self._inventory(result),
            "sources": sources,
            "section_manifest": [
                s.model_dump(include={"section_id", "title", "level", "parent_id"})
                for s in document.sections
            ],
            "criteria": [c.value for c in self.limits.quality_criteria],
            "external_knowledge_criteria": ["feasibility", "necessity"],
        }
        response = self._call(document, result, "combined", payload, CombinedResponse, validate)
        result.assessments.extend(assessments)
        result.findings.extend(individual + global_findings)
        result.clarification_questions.extend(response.global_review.clarification_questions)
        result.limitations.extend(
            response.individual.limitations + response.global_review.limitations
        )
        result.coverage.individually_assessed_requirement_ids.extend(
            a.requirement_id for a in assessments
        )
        result.coverage.global_source_ids = list(allowed)
        result.coverage.global_section_ids = list(
            dict.fromkeys(response.global_review.reviewed_section_ids)
        )
        result.coverage.global_strategy = (
            "whole_document_combined_individual_and_cross_section_review"
        )
        if set(response.global_review.reviewed_section_ids) != sections:
            result.coverage.partial_reasons.append(
                "Global response did not report reviewing every section."
            )
        result.completed_steps.extend(["individual", "global"])
        self.store.save(result)
