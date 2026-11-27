"""Batched bounded reviews through the centralized quota/cache/provider service."""

import json
from time import perf_counter

from app.document_processing.common import normalize
from app.document_processing.evidence import all_references
from app.schemas.evidence import SemanticReviewResponse
from app.schemas.intelligence import AnalysisRequest
from app.services.evidence_prompts import VERSION
from app.services.gemini import InferenceError
from app.services.intelligence import ground


def validate_review(document, response, claims, allowed_sources):
    expected = {c.claim_id for c in claims}
    if (
        len(response.assessments) != len(expected)
        or {a.claim_id for a in response.assessments} != expected
    ):
        return False
    for assessment in response.assessments:
        if assessment.status in {"supported", "partially_supported", "contradicted"} and not (
            assessment.citations
        ):
            return False
        try:
            ground(document, assessment.citations, allowed_sources)
        except ValueError:
            return False
    return True


def review_payload(document, claims, source_ids, max_characters):
    refs = {r.source_id: r for r in all_references(document)}
    selected = {identity: refs[identity] for identity in source_ids if identity in refs}
    block_ids = {r.block_id for r in selected.values()}
    # Neighbors are original adjacent blocks, not invented semantic requirements/definitions.
    indices = {i for i, b in enumerate(document.blocks) if b.block_id in block_ids}
    neighbors = {j for i in indices for j in (i - 1, i + 1) if 0 <= j < len(document.blocks)}
    for index in sorted(neighbors):
        ref = document.blocks[index].source
        selected.setdefault(ref.source_id, ref)
    # Literal original sections labelled definitions/exceptions are included as context;
    # their labels are not interpreted as a declaration of precedence.
    for block in document.blocks:
        if any(
            term in normalize(" ".join(block.source.location.heading_path)).lower()
            for term in ("definition", "exception", "precedence", "scope", "определен", "исключен")
        ):
            selected.setdefault(block.source.source_id, block.source)
    payload = dict(
        prompt_version=VERSION,
        claims=[c.model_dump(mode="json") for c in claims],
        sources=[
            dict(source_id=r.source_id, quote=r.quote, location=r.location.model_dump(mode="json"))
            for r in selected.values()
        ],
        context_qualification=(
            "Original neighboring/labelled blocks; scope/exception facts may be missing"
        ),
    )
    if len(json.dumps(payload, ensure_ascii=False)) > max_characters:
        raise ValueError("Evidence context exceeds budget; no silent truncation")
    return payload, set(selected)


def review_batches(
    document, candidates, request, gemini, run_id, *, live_enabled=False, deadline=None
):
    assessments, methods, metrics, issues = {}, {}, [], []
    pending = []
    for candidate in sorted(
        candidates,
        key=lambda c: (
            {"critical": 0, "high": 1, "medium": 2, "low": 3}[c.finding.severity],
            c.finding.finding_id,
        ),
    ):
        supplied = {a.claim_id: a for a in candidate.semantic_assessments}
        claims = {c.claim_id: c for c in candidate.claims}
        allowed = {e.cited_source_id for e in candidate.finding.evidence}
        allowed.update(e.reference.source_id for e in candidate.finding.evidence)
        if supplied:
            subset = [claims[k] for k in supplied if k in claims]
            response = SemanticReviewResponse(assessments=list(supplied.values()))
            if not validate_review(document, response, subset, allowed):
                issues.append("invalid_supplied_semantic_review:" + candidate.finding.finding_id)
            else:
                assessments.update(supplied)
                methods.update({k: candidate.assessment_provenance for k in supplied})
        for claim in candidate.claims:
            if claim.claim_id not in assessments:
                pending.append((claim, allowed))
    if request.mode in {"offline", "fixture"}:
        return assessments, methods, metrics, issues
    if request.mode == "live" and not (live_enabled and request.authorize_live):
        issues.append("live_semantic_review_disabled_or_not_authorized")
        return assessments, methods, metrics, issues
    if gemini is None:
        return assessments, methods, metrics, issues + ["semantic_service_unavailable"]
    transport = AnalysisRequest(
        document_id=document.document_id,
        mode=request.mode,
        authorize_live=request.authorize_live,
        max_requests=request.max_requests,
        output_language=request.output_language,
    )
    for offset in range(0, len(pending), request.batch_size):
        if deadline is not None and perf_counter() >= deadline:
            issues.append("semantic_wall_budget_reached")
            break
        if len(metrics) >= request.max_requests:
            issues.append("semantic_request_budget_exhausted")
            break
        batch = pending[offset : offset + request.batch_size]
        claims = [c for c, _ in batch]
        try:
            payload, allowed = review_payload(
                document,
                claims,
                set().union(*(s for _, s in batch)),
                request.max_context_characters,
            )
            response, metric = gemini.request(
                document,
                "evidence_semantic_review",
                payload,
                SemanticReviewResponse,
                transport,
                run_id,
                lambda r: validate_review(document, r, claims, allowed),
            )
            metrics.append(metric.model_dump(mode="json"))
            if metric.status != "success":
                issues.append("semantic_response_grounding_failed")
                break
            assessments.update({a.claim_id: a for a in response.assessments})
            methods.update({a.claim_id: metric.provenance for a in response.assessments})
        except InferenceError as exc:
            if hasattr(exc, "metric"):
                metrics.append(exc.metric.model_dump(mode="json"))
            issues.append("semantic_review_" + exc.category)
            break  # No retry, probe or unbounded challenger loop.
        except ValueError:
            issues.append("semantic_context_or_response_invalid")
            break
    return assessments, methods, metrics, issues
