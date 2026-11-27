"""Lossless source inventory and concrete no-provider request construction."""

import math

from app.document_processing.common import stable_id
from app.evidence_verification.semantic import review_payload
from app.integration.formalization import eligibility, payload_for
from app.integration.semantic import review_candidates
from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.schemas.evidence import SemanticReviewResponse
from app.schemas.integration import FormalizationResponse
from app.services.compact_context import CompactContext, batches, expected_output
from app.services.compact_prompts import metadata
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.preflight import measure
from app.services.reference_validation import capture_map
from app.storage.intelligence import canonical_hash


def coverage_inventory(document, analysis=None):
    all_ids = [b.block_id for b in document.blocks]
    nonblank = [b.block_id for b in document.blocks if b.original_text.strip()]
    source_to_block = {b.source.source_id: b.block_id for b in document.blocks}
    extraction = set(analysis.coverage.extraction_source_block_ids) if analysis else set()
    assessed = {a.requirement_id for a in analysis.assessments} if analysis else set()
    individual = (
        {
            e.reference.block_id
            for r in analysis.requirements
            if r.requirement_id in assessed
            for e in r.evidence
        }
        if analysis
        else set()
    )
    contextual = (
        {
            row.get("block_id")
            for row in analysis.context_manifest.get("included", [])
            if isinstance(row, dict)
        }
        if analysis
        else set()
    )
    global_sources = set(analysis.coverage.global_source_ids) if analysis else set()
    return {
        "document_id": document.document_id,
        "fingerprint": document.fingerprint,
        "parser_version": document.parser_version,
        "total_source_blocks": len(all_ids),
        "nonblank_source_blocks": len(nonblank),
        "sections": len(document.sections),
        "tables": len(document.tables),
        "source_blocks": all_ids,
        "nonblank_block_ids": nonblank,
        "block_inventory": [
            {
                "block_id": b.block_id,
                "source_id": b.source.source_id,
                "blank": not bool(b.original_text.strip()),
                "location": b.source.location.model_dump(mode="json"),
                "start": b.source.start,
                "end": b.source.end,
                "previous_extraction": b.block_id in extraction,
                "previous_individual_assessment": b.block_id in individual,
                "previous_context_only": b.block_id in contextual and b.block_id not in individual,
            }
            for b in document.blocks
        ],
        "previous_extraction_block_ids": sorted(extraction & set(all_ids)),
        "previous_individually_assessed_block_ids": sorted(individual & set(all_ids)),
        "previous_contextual_block_ids": sorted(contextual & set(all_ids)),
        "unassessed_nonblank_block_ids": [b for b in nonblank if b not in individual],
        "semantic_requirement_ids": [r.requirement_id for r in analysis.requirements]
        if analysis
        else [],
        "individual_assessment_ids": sorted(assessed),
        "consistency_source_ids": sorted(global_sources),
        "consistency_block_ids": sorted(
            {source_to_block[s] for s in global_sources if s in source_to_block}
        ),
        "consistency_completed": bool(
            analysis and "global" in analysis.completed_steps and analysis.status == "completed"
        ),
        "context_inclusion_is_completed_assessment": False,
        "block_coverage_is_semantic_completeness": False,
    }


def coherent_source_batches(context, limits):
    groups = []
    for row in context.sources:
        ref = context.references[row["id"]]
        key = (
            ("table", ref.location.table)
            if ref.location.table is not None
            else ("section", ref.location.section_id)
        )
        if groups and groups[-1][0] == key:
            groups[-1][1].append(row)
        else:
            groups.append((key, [row]))
    result = []
    current = []
    for _, group in groups:
        # Existing compact budget logic, but whole sections/tables remain atomic here.
        if len(batches(context, "extraction", group, limits)) != 1:
            raise InferenceError(
                "coherent_group_budget",
                "A complete section/table needs explicit replanning; no splitting or omission.",
            )
        if current and len(batches(context, "extraction", current + group, limits)) > 1:
            result.append(current)
            current = []
        current += group
    if current:
        result.append(current)
    return result


def merge_requirements(document, requirements):
    from app.services.investigation_challenger import validate_requirement

    by_id = {}
    by_content = {}
    for requirement in requirements:
        validate_requirement(document, requirement)
        identity = canonical_hash(
            {
                "text": requirement.statement,
                "original": requirement.original_identifier,
                "sources": sorted(
                    (e.reference.source_id, e.reference.start, e.reference.end)
                    for e in requirement.evidence
                ),
            }
        )
        if requirement.requirement_id in by_id and by_id[requirement.requirement_id] != requirement:
            raise ValueError("Conflicting semantic requirement identity")
        if identity not in by_content:
            by_content[identity] = requirement
            by_id[requirement.requirement_id] = requirement
    return list(by_content.values())


def full_document_plan(document, settings, analysis=None):
    context = CompactContext(document)
    provider = GeminiService(settings, None)
    rows = []
    blockers = []

    def row(stage, payload, schema, targets, dependencies, *, kind="concrete", assumption=None):
        system, content, generation, _ = provider.prepare("compact_" + stage, payload, schema, "ru")
        identity = cache_identity(
            document,
            "compact_" + stage,
            payload,
            "ru",
            schema,
            settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        out = {
            "request_id": stable_id("planned", identity),
            "purpose": stage,
            "kind": kind,
            "dependency_ids": dependencies,
            "target_source_ids": targets,
            "source_ids": [
                context.references[s["id"]].source_id for s in payload.get("sources", [])
            ],
            "source_blocks": [
                context.references[s["id"]].block_id for s in payload.get("sources", [])
            ],
            **measure(system, content, generation),
            "expected_output_tokens_estimate": expected_output(
                stage,
                payload.get("sources", [])
                if stage == "extraction"
                else payload.get("requirements", []),
            ),
            "timeout_seconds": settings.intelligence_limits.timeout_seconds,
            "retry_policy": "zero automatic retries; failures consume future attempt budget",
            "cache_key": identity,
            "cache_reuse": (
                "exact complete payload/prompt/schema/source identity only; pilot "
                "scope is not full-document scope"
            ),
            "assumption": assumption,
            "payload": payload,
        }
        if stage == "extraction":
            out["reference_map"] = capture_map(
                document,
                context,
                payload,
                {},
                "compact_extraction",
                identity,
                metadata("compact_extraction"),
            ).model_dump(mode="json")
        if (
            out["approximate_input_tokens"] > settings.compact_limits.max_input_tokens
            or out["expected_output_tokens_estimate"]
            > generation["max_output_tokens"] - generation["thinking_config"]["thinking_budget"]
        ):
            blockers.append(out["request_id"] + ": budget requires replanning")
        rows.append(out)
        return out

    try:
        for group in coherent_source_batches(context, settings.compact_limits):
            indices = [context.sources.index(s) for s in group]
            neighbor_indices = {
                i
                for index in (min(indices) - 1, max(indices) + 1)
                for i in [index]
                if 0 <= i < len(context.sources)
            }
            adjacent_tables = {
                context.references[context.sources[i]["id"]].location.table
                for i in neighbor_indices
            } - {None}
            neighbor_indices.update(
                i
                for i, s in enumerate(context.sources)
                if context.references[s["id"]].location.table in adjacent_tables
            )
            neighbor_indices.update(
                i
                for i, s in enumerate(context.sources)
                if any(
                    term in " ".join(context.references[s["id"]].location.heading_path).lower()
                    for term in (
                        "definition",
                        "exception",
                        "precedence",
                        "scope",
                        "определен",
                        "исключен",
                    )
                )
            )
            selected = [
                s for i, s in enumerate(context.sources) if s in group or i in neighbor_indices
            ]
            payload = context.payload(selected)
            payload["assessment_target_source_ids"] = [s["id"] for s in group]
            payload["neighbor_context_only_ids"] = [s["id"] for s in selected if s not in group]
            row(
                "extraction",
                payload,
                CompactExtraction,
                [context.references[s["id"]].source_id for s in group],
                [],
            )
    except InferenceError as exc:
        blockers.append(exc.category)
    extraction = [r for r in rows if r["purpose"] == "extraction"]
    known = []
    if analysis:
        reverse = {r.source_id: alias for alias, r in context.references.items()}
        known = [
            {
                "id": "R" + str(i + 1),
                "original_id": r.original_identifier,
                "t": r.statement,
                "c": r.category.value,
                "origin": r.interpretation,
                "s": [reverse[e.reference.source_id] for e in r.evidence],
            }
            for i, r in enumerate(analysis.requirements)
        ]
    # Real retained requirements are preview inputs, not a fabricated full extraction result.
    preview = []
    if known:
        for group in batches(context, "individual", known, settings.compact_limits):
            aliases = {x for r in group for x in r["s"]}
            payload = context.payload([s for s in context.sources if s["id"] in aliases], group)
            payload["criteria"] = [c.value for c in settings.intelligence_limits.quality_criteria]
            preview.append(
                row(
                    "individual",
                    payload,
                    CompactIndividual,
                    [],
                    [r["request_id"] for r in extraction],
                    kind="retained_inventory_preview_requires_rebuild_after_extraction",
                )
            )
        row(
            "global",
            context.payload(requirements=known),
            CompactGlobal,
            [],
            [r["request_id"] for r in preview],
            kind="retained_inventory_preview_requires_rebuild_after_extraction",
            assumption=(
                "All full-document original evidence is included; the requirement "
                "inventory is still only the retained pilot. Not executable as a "
                "whole-document review until rebuilt."
            ),
        )
    candidate_count = len(document.requirements)
    estimated_individual = max(
        1, math.ceil(max(candidate_count, len(known)) / settings.compact_limits.max_requirements)
    )
    optional = eligibility(analysis) if analysis else []
    eligible_ids = [r["requirement_id"] for r in optional if r["eligible"]]
    formal_payload = payload_for(analysis, eligible_ids[:4]) if eligible_ids else None
    formal_estimate = None
    if formal_payload:
        sys, text, generation, _ = provider.prepare(
            "formalization_candidates", formal_payload, FormalizationResponse, "ru"
        )
        formal_estimate = {
            **measure(sys, text, generation),
            "eligible_requirement_ids": eligible_ids,
            "estimated_requests_for_retained_scope": math.ceil(len(eligible_ids) / 4),
            "live_validated": False,
            "timeout_seconds": settings.intelligence_limits.timeout_seconds,
            "retry_policy": "zero automatic retries",
            "payload": formal_payload,
        }
    semantic_estimate = None
    if analysis and analysis.findings:
        claims = [c for candidate in review_candidates(analysis) for c in candidate.claims]
        try:
            payload, allowed = review_payload(
                document, claims[:20], {s for c in claims[:20] for s in c.source_ids}, 30000
            )
            sys, text, generation, _ = provider.prepare(
                "evidence_semantic_review", payload, SemanticReviewResponse, "ru"
            )
            semantic_estimate = {
                **measure(sys, text, generation),
                "source_ids": sorted(allowed),
                "payload": payload,
                "claim_count_for_retained_scope": len(claims),
                "estimated_requests_for_retained_findings": math.ceil(len(claims) / 20),
                "timeout_seconds": settings.intelligence_limits.timeout_seconds,
                "retry_policy": "zero automatic retries",
                "requires_replan": True,
                "independence": "Separate Stage 8 inference, not a shared-response vote",
            }
        except ValueError:
            semantic_estimate = {
                "status": "context_budget_requires_replan",
                "requires_replan": True,
            }
    return {
        "version": "13a.1",
        "document_id": document.document_id,
        "document_fingerprint": document.fingerprint,
        "model": settings.gemini_model,
        "actual_provider_attempts": 0,
        "effective_live_authorization": False,
        "status": "preflight_only_stage13b_not_implemented",
        "coverage": coverage_inventory(document, analysis),
        "requests": rows,
        "concrete_extraction_requests": len(extraction),
        "minimum_viable_request_lower_bound": len(extraction) + 2 if extraction else None,
        "provisional_source_candidate_scenario": {
            "source_candidate_count": candidate_count,
            "estimated_individual_requests": estimated_individual,
            "global_requests": 1,
            "estimated_total_requests": len(extraction) + estimated_individual + 1,
            "qualification": (
                "Estimate only. Actual extracted requirement count/size is "
                "unknown; rebuild assessment/global requests and obtain bounded "
                "authorization after extraction."
            ),
        },
        "optional_formalization": formal_estimate,
        "optional_independent_semantic_review": semantic_estimate,
        "reuse": {
            "retained_requirements": len(known),
            "retained_assessments": len(analysis.assessments) if analysis else 0,
            "automatically_reusable_full_document_assessments": 0,
            "reason": (
                "Complete semantic inventory, neighboring context and request "
                "identities change; retained pilot remains historical comparison "
                "unless exact inputs match."
            ),
        },
        "stopping_conditions": [
            "HTTP 400",
            "HTTP 429",
            "HTTP 503",
            "authentication",
            "network/timeout",
            "truncated_output",
            "invalid_schema",
            "invalid_essential_sources",
            "budget_exhausted",
        ],
        "blockers": blockers
        + [
            (
                "Full-document semantic outputs are unavailable. Downstream "
                "request counts are provisional."
            ),
            (
                "No account quota is known. Stage 13B execution requires explicit "
                "new authorization and implementation review."
            ),
        ],
        "token_estimator": (
            "ceil(prompt+schema+generation characters/3), offline heuristic; "
            "not provider tokenization"
        ),
        "global_strategy": (
            "One bounded whole-document evidence + complete semantic inventory"
            " request if it fits; otherwise stop and replan explicit "
            "cross-batch pair coverage, never independent silo reviews."
        ),
        "proposed_command": (
            ".venv\\Scripts\\python -m app.cli analyze OFFICIAL_SOURCE "
            "--integrated --cache-only --output-dir OUTPUT --store "
            "ISOLATED_STORE (verified offline syntax; no Stage13B live "
            "executor is authorized or implemented)"
        ),
    }
