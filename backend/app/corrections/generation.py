"""Cache/isolated-fixture Gemini proposals through the central quota/cache service."""

from app.corrections.engine import event
from app.document_processing.common import DocumentError, stable_id
from app.schemas.corrections import (
    ClarificationQuestion,
    CorrectionAlternative,
    CorrectionProvenance,
)
from app.schemas.intelligence import AnalysisRequest
from app.services.correction_prompts import CorrectionBatchResponse
from app.services.intelligence import ground


def generate(
    service,
    identities,
    gemini,
    *,
    mode="cache_only",
    language="ru",
    live_enabled=False,
    authorize_live=False,
    max_requests=0,
):
    if mode not in {"cache_only", "fixture", "live"} or (
        mode == "live" and (not live_enabled or not authorize_live or not 1 <= max_requests <= 3)
    ):
        raise DocumentError(
            "correction_live_forbidden", "Stage 9 authorizes zero live inference.", 403
        )
    if not 1 <= len(identities) <= 20 or len(set(identities)) != len(identities):
        raise DocumentError(
            "correction_batch_limit", "Batch requires 1..20 unique workspaces.", 422
        )
    workspaces = [service.store.get(i) for i in identities]
    first = workspaces[0]
    document = service._document(first)
    for w in workspaces:
        if (
            w.request.document_id != first.request.document_id
            or w.base_version != first.base_version
            or not w.eligibility.draft_allowed
            or w.status
            not in {
                "draft",
                "awaiting_clarification",
                "clarification_received",
                "alternatives_available",
            }
        ):
            raise DocumentError(
                "incompatible_batch", "Batch version/eligibility/state differs.", 409
            )
        if (w.request.provenance == "synthetic_fixture") != (mode == "fixture"):
            raise DocumentError(
                "provenance_mismatch", "Synthetic generation requires fixture mode.", 409
            )
    by_proposal = {w.proposal.proposal_id: w for w in workspaces}
    if len(by_proposal) != len(workspaces):
        raise DocumentError(
            "duplicate_proposal_batch", "Batch proposal identifiers must be unique.", 409
        )
    payload = dict(
        proposals=[
            dict(
                id=w.proposal.proposal_id,
                finding=w.finding.explanation,
                requirements=w.proposal.original_text,
                missing=w.proposal.required_decisions,
            )
            for w in workspaces
        ],
        sources=list(
            {
                s.source_id: dict(id=s.source_id, text=s.quote)
                for w in workspaces
                for s in w.proposal.sources
            }.values()
        ),
    )
    accepted, rejected, questions = [], [], []

    def validate(response):
        accepted.clear()
        rejected.clear()
        questions.clear()
        seen = set()
        for item in response.items:
            if item.proposal_id not in by_proposal or item.proposal_id in seen:
                rejected.append("Unknown/duplicate proposal identifier")
                continue
            seen.add(item.proposal_id)
            w = by_proposal[item.proposal_id]
            for text in item.questions:
                if not text.strip() or len(text) > 4000:
                    rejected.append("Invalid clarification length")
                else:
                    questions.append((w.correction_id, text))
            for alternative in item.alternatives:
                try:
                    if not set(alternative.wording) <= set(w.proposal.requirement_ids):
                        raise ValueError("Unrelated requirement")
                    allowed = {s.source_id for s in w.proposal.sources}
                    if any(e.source_id not in allowed for e in alternative.evidence):
                        raise ValueError("Evidence outside allowed request sources")
                    evidence = ground(document, alternative.evidence)
                    accepted.append(
                        (
                            w.correction_id,
                            CorrectionAlternative(
                                wording=alternative.wording,
                                intended_behavior=alternative.intended_behavior,
                                assumptions=alternative.assumptions,
                                advantages=alternative.advantages,
                                disadvantages=alternative.disadvantages,
                                required_clarification=alternative.required_clarification,
                                sources=[e.reference for e in evidence],
                                provenance=CorrectionProvenance(
                                    method="synthetic_fixture" if mode == "fixture" else "cache"
                                ),
                            ),
                        )
                    )
                except ValueError as exc:
                    rejected.append(str(exc))
        if seen != set(by_proposal):
            rejected.append("Missing proposal response")
        return not rejected

    response, metric = gemini.request(
        document,
        "correction_generation",
        payload,
        CorrectionBatchResponse,
        AnalysisRequest(
            document_id=document.document_id,
            mode=mode,
            authorize_live=mode == "live" and authorize_live,
            max_requests=max_requests if mode == "live" else 0,
            output_language=language,
        ),
        first.correction_id,
        validate,
    )
    # Only actual cache or explicitly labeled fixture provenance can be installed.
    for identity, alternative in accepted:
        w = next(w for w in workspaces if w.correction_id == identity)
        if mode != "fixture":
            alternative.provenance.method = "live" if metric.provenance == "live" else "cache"
        alternative.provenance.inference_ids = [metric.cache_key]
        service._install_alternative(w, alternative)
    for w in workspaces:
        for identity, text in questions:
            if identity == w.correction_id and not any(q.text == text for q in w.questions):
                w.questions.append(
                    ClarificationQuestion(
                        question_id=stable_id("clarification", w.proposal.proposal_id, text),
                        finding_id=w.finding.finding_id,
                        sources=w.proposal.sources,
                        text=text,
                        why=w.finding.explanation,
                        consequences=w.finding.impact,
                        required_decision="Supply business interpretation or leave unresolved.",
                    )
                )
        event(
            w,
            "generation_result",
            f"{metric.provenance}; rejected diagnostics: {rejected}",
            provenance=metric.provenance,
        )
        service._commit(w, w.sequence)
    return dict(
        workspaces=[service.store.get(i) for i in identities],
        response=response,
        metrics=metric,
        rejected=rejected,
    )
