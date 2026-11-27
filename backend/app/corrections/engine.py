"""Bounded LangGraph SpecFlow; human actions are explicit inputs, never model decisions."""

import uuid
from time import perf_counter
from typing import TypedDict

from app.corrections.revisions import construct, validate_patches
from app.document_processing.common import DocumentError, stable_id
from app.document_processing.evidence import validate_reference
from app.knowledge_graph.engine import GraphEngine
from app.schemas.corrections import (
    ApprovalRecord,
    BusinessDecision,
    ClarificationQuestion,
    CorrectionAuditEvent,
    CorrectionEligibility,
    CorrectionImpact,
    CorrectionProposal,
    CorrectionProvenance,
    CorrectionStatus,
    CorrectionWorkspace,
    RevalidationPlan,
    RevisionPatch,
)
from app.schemas.graphs import GraphQuery
from app.storage.corrections import CorrectionStore
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.intelligence import canonical_hash
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context


def event(w, kind, details, actor=None, provenance="deterministic"):
    w.audit.append(
        CorrectionAuditEvent(
            sequence=len(w.audit) + 1,
            event_id="correction_event_" + uuid.uuid4().hex,
            kind=kind,
            actor=actor,
            provenance=provenance,
            details=details,
        )
    )


def eligibility(passport):
    status, category = passport.decision.status, passport.finding.category
    if status in {
        "rejected_unsupported_claim",
        "contradicted_by_available_evidence",
        "not_applicable",
    }:
        kind = "rejected_finding"
    elif status == "duplicate_finding":
        kind = "duplicate_finding"
    elif status == "supported_finding":
        kind = "supported_defect"
    elif status == "partially_supported_finding":
        kind = "partially_supported_defect"
    elif passport.decision.dimensions.get("formalization_quality") == "unsupported":
        kind = "unsupported_formalization"
    elif category == "missing_information":
        kind = "missing_business_information"
    elif category in {"ambiguity", "terminology"}:
        kind = "ambiguous_requirement"
    elif status.startswith("formally_") or status.startswith("behaviorally_"):
        kind = "potential_defect"
    else:
        kind = "unresolved_semantics"
    return CorrectionEligibility(
        kind=kind,
        draft_allowed=kind not in {"rejected_finding", "duplicate_finding"},
        original_passport_status=status,
        reasons=list(passport.decision.reasons),
    )


class FlowState(TypedDict):
    workspace: CorrectionWorkspace


def flow(workspace, nodes, *, blocked=False):
    """Each invocation is bounded. Durable resumption uses stored optimistic workspace state."""
    graph = StateGraph(FlowState)
    names = list(nodes)
    for name, operation in nodes.items():

        def execute(state, operation=operation):
            operation(state["workspace"])
            return state

        graph.add_node(name, execute)
    graph.add_edge(START, names[0])
    for a, b in zip(names, names[1:]):
        if a == "eligibility":
            graph.add_conditional_edges(
                a,
                lambda s: "blocked" if not s["workspace"].eligibility.draft_allowed else "continue",
                {"blocked": names[-1], "continue": b},
            )
        else:
            graph.add_edge(a, b)
    graph.add_edge(names[-1], END)
    with tracing_context(enabled=False):
        graph.compile().invoke({"workspace": workspace}, {"recursion_limit": 32})
    return workspace


class CorrectionService:
    def __init__(self, documents, intelligence):
        self.documents, self.intelligence = documents, intelligence
        self.store = CorrectionStore(intelligence)

    def _document(self, w):
        doc = self.documents.get(w.request.document_id).content
        if doc.fingerprint != w.request.document_fingerprint:
            raise DocumentError("stale_document", "Document fingerprint differs.", 409)
        return doc

    def _load(self, identity, sequence):
        w = self.store.get(identity)
        if w.sequence != sequence:
            raise DocumentError("stale_correction", "Workspace sequence differs.", 409)
        self._document(w)
        return w

    def _commit(self, w, expected, *, apply=False):
        w.sequence = expected + 1
        started = perf_counter()
        result = self.store.save(w, expected, apply=apply)
        result.metrics.persistence_seconds = perf_counter() - started
        return result

    def create(self, request):
        started = perf_counter()
        doc = self.documents.get(request.document_id).content
        if request.document_fingerprint != doc.fingerprint:
            raise DocumentError("stale_document", "Fingerprint differs.", 409)
        passport = EvidenceStore(self.intelligence, self.documents).passport(request.passport_id)
        if (
            passport.document_id != doc.document_id
            or passport.document_fingerprint != doc.fingerprint
            or passport.finding_id != request.finding_id
            or passport.analysis_id != request.analysis_id
        ):
            raise DocumentError(
                "incompatible_passport", "Passport finding/document/analysis differs.", 409
            )
        synthetic = passport.provenance.mode == "fixture"
        if synthetic != (request.provenance == "synthetic_fixture"):
            raise DocumentError(
                "provenance_mismatch", "Synthetic and genuine inputs cannot be mixed.", 409
            )
        analysis = self.intelligence.get(request.analysis_id) if request.analysis_id else None
        if analysis:
            if (
                analysis.document_fingerprint != doc.fingerprint
                or analysis.request.document_id != doc.document_id
                or not any(f == passport.finding for f in analysis.findings)
            ):
                raise DocumentError(
                    "incompatible_analysis", "Finding differs from retained analysis.", 409
                )
            texts = {r.requirement_id: r.statement for r in analysis.requirements}
            sources = {
                r.requirement_id: [e.reference for e in r.evidence] for r in analysis.requirements
            }
        else:
            texts = {r.candidate_id: r.original_text for r in doc.requirements}
            sources = {r.candidate_id: r.sources for r in doc.requirements}
        finding = passport.finding.model_copy(deep=True)
        if any(r not in texts for r in finding.requirement_ids):
            raise DocumentError(
                "missing_requirement", "Finding requirement inventory unavailable.", 409
            )
        eligible = eligibility(passport)
        if eligible.draft_allowed:
            for citation in finding.evidence:
                validate_reference(doc, citation.reference)
        base_version, state = self.store.head(doc.document_id, doc.fingerprint, texts)
        provenance = CorrectionProvenance(
            method="synthetic_fixture" if synthetic else "existing_recommendation",
            author=request.author,
            inference_ids=analysis.finding_inference_ids.get(finding.finding_id, [])
            if analysis
            else [],
        )
        proposal = CorrectionProposal(
            proposal_id=stable_id("proposal", doc.fingerprint, finding.finding_id, base_version),
            finding_id=finding.finding_id,
            requirement_ids=finding.requirement_ids,
            original_document_fingerprint=doc.fingerprint,
            original_text={r: state.get(r, texts[r]) for r in finding.requirement_ids},
            sources=[e.reference for e in finding.evidence],
            rationale=finding.recommendation.text,
            verification_status=passport.decision.status,
            provenance=provenance,
        )
        w = CorrectionWorkspace(
            correction_id="correction_" + uuid.uuid4().hex,
            request=request,
            status=CorrectionStatus.draft,
            finding=finding,
            passport=passport,
            eligibility=eligible,
            base_version=base_version,
            base_requirements=state,
            requirement_sources=sources,
            proposal=proposal,
        )
        event(w, "workspace_created", "Intake preserves original finding and Evidence Passport.")

        def gate(w):
            event(w, "eligibility_assessed", w.eligibility.kind)
            if not w.eligibility.draft_allowed:
                w.status = CorrectionStatus.rejected

        def questions(w):
            targets = passport.human_review
            for review in targets:
                w.questions.append(
                    ClarificationQuestion(
                        question_id=stable_id(
                            "clarification", w.proposal.proposal_id, review.unresolved_question
                        ),
                        finding_id=finding.finding_id,
                        sources=w.proposal.sources,
                        text=(
                            f"{', '.join(finding.requirement_ids)}: "
                            f"{finding.recommendation.text or review.unresolved_question}"
                        ),
                        why=finding.explanation,
                        supported_interpretations=review.alternatives,
                        consequences=review.potential_consequences,
                        required_decision=review.required_decision,
                    )
                )
            if not w.questions:
                w.questions.append(
                    ClarificationQuestion(
                        question_id=stable_id("clarification", w.proposal.proposal_id),
                        finding_id=finding.finding_id,
                        sources=w.proposal.sources,
                        text=f"{finding.requirement_ids}: {finding.recommendation.text}",
                        why=finding.explanation,
                        consequences=finding.impact,
                        required_decision=(
                            "Confirm intended behavior, supply custom wording or leave unresolved."
                        ),
                    )
                )
            w.proposal.required_decisions = [q.required_decision for q in w.questions]
            event(
                w,
                "clarification_requested",
                "Source-specific unresolved questions retained; custom/unresolved answers allowed.",
            )

        def drafts(w):
            # A recommendation remains rationale, never invented replacement requirement text.
            w.status = CorrectionStatus.awaiting_clarification
            event(
                w,
                "draft_prepared",
                "No unsupported business policy or replacement wording generated.",
            )

        flow(
            w,
            {
                "eligibility": gate,
                "clarifications": questions,
                "draft": drafts,
                "impact": self._impact,
                "audit": lambda w: event(w, "awaiting_input", w.status),
            },
        )
        if any(state.get(r) != texts[r] for r in finding.requirement_ids):
            w.status = CorrectionStatus.stale
            event(w, "stale_finding", "Affected wording changed since original passport.")
        w.metrics.workflow_seconds = perf_counter() - started
        return self.store.save(w)

    def _impact(self, w):
        started = perf_counter()
        affected = set(w.proposal.requirement_ids)
        roots = set(affected)
        results = []
        if w.request.graph_id:
            graph = GraphStore(self.intelligence, self.documents).get(w.request.graph_id)
            if (
                graph.metadata.document_id != w.request.document_id
                or graph.metadata.document_fingerprint != w.request.document_fingerprint
                or graph.metadata.analysis_id != w.request.analysis_id
            ):
                raise DocumentError("incompatible_graph", "Impact graph context differs.", 409)
            engine = GraphEngine(graph, self._document(w))
            for node in graph.nodes:
                if (
                    node.payload.get("requirement_id") in roots
                    or node.payload.get("candidate_id") in roots
                ):
                    result = engine.query(
                        GraphQuery(node_id=node.node_id, depth=10, limit=500), impact=True
                    )
                    results.append(result)
                    for identity in result.node_ids:
                        record = engine.node(identity)
                        linked = record.payload.get("requirement_id") or record.payload.get(
                            "candidate_id"
                        )
                        if linked:
                            affected.add(linked)
        w.impact = CorrectionImpact(
            queries=results,
            affected_requirement_ids=sorted(affected),
            stale_artifacts=[w.passport.passport_id]
            + ([w.request.analysis_id] if w.request.analysis_id else [])
            + ([w.request.graph_id] if w.request.graph_id else []),
            limitations=[
                "Graph paths mean potential review impact, not required edits.",
                "Changed document identity invalidates old evidence for revised-source use.",
                "Unlinked formal/scenario artifacts are unavailable, not assumed unaffected.",
            ],
        )
        w.metrics.impact_seconds += perf_counter() - started
        event(w, "impact_analyzed", "Direction-aware existing Stage 5 impact paths retrieved.")

    def add_alternative(self, identity, request):
        w = self._load(identity, request.expected_sequence)
        if not w.eligibility.draft_allowed or w.status in {
            "approved",
            "rejected",
            "withdrawn",
            "revision_created",
            "stale",
        }:
            raise DocumentError(
                "invalid_transition", "Alternative cannot be added in this state.", 409
            )
        alternative = request.alternative.model_copy(deep=True)
        if alternative.provenance.method not in {"human_authored", "synthetic_fixture"}:
            raise DocumentError(
                "untrusted_provenance", "Use the validated cache adapter for AI alternatives.", 409
            )
        if not alternative.provenance.author:
            raise DocumentError("missing_author", "Supplied alternative requires attribution.", 422)
        if (alternative.provenance.method == "synthetic_fixture") != (
            w.request.provenance == "synthetic_fixture"
        ):
            raise DocumentError(
                "provenance_mismatch", "Synthetic alternative isolation required.", 409
            )
        self._install_alternative(w, alternative)
        return self._commit(w, request.expected_sequence)

    def _install_alternative(self, w, alternative):
        if not set(alternative.wording) <= set(w.proposal.requirement_ids):
            raise DocumentError(
                "unrelated_alternative", "Alternative targets unrelated requirements.", 409
            )
        for source in alternative.sources:
            validate_reference(self._document(w), source)
        alternative.alternative_id = stable_id(
            "alternative",
            w.proposal.proposal_id,
            alternative.model_dump(mode="json", exclude={"alternative_id"}),
        )
        if any(a.alternative_id == alternative.alternative_id for a in w.proposal.alternatives):
            raise DocumentError("duplicate_alternative", "Alternative already exists.", 409)
        if len(w.proposal.alternatives) >= 10:
            raise DocumentError("alternative_limit", "Alternative limit reached.", 413)
        w.proposal.alternatives.append(alternative)
        w.status = CorrectionStatus.alternatives_available
        event(
            w,
            "alternative_proposed",
            alternative.alternative_id,
            alternative.provenance.author,
            alternative.provenance.method,
        )

    def editorial(self, identity, sequence):
        from app.schemas.corrections import CorrectionAlternative

        w = self._load(identity, sequence)
        if not w.eligibility.draft_allowed or w.status not in {
            "draft",
            "awaiting_clarification",
            "clarification_received",
            "alternatives_available",
        }:
            raise DocumentError("invalid_transition", "Editorial preparation unavailable.", 409)
        wording = {
            r: text.strip()
            for r, text in w.proposal.original_text.items()
            if text != text.strip() and text.strip()
        }
        if wording:
            self._install_alternative(
                w,
                CorrectionAlternative(
                    wording=wording,
                    intended_behavior="Trim outer whitespace; preserve all substantive characters.",
                    sources=w.proposal.sources,
                    provenance=CorrectionProvenance(method="deterministic"),
                ),
            )
        else:
            event(w, "editorial_unavailable", "No safe outer-whitespace-only change exists.")
        return self._commit(w, sequence)

    def answer(self, identity, answer):
        w = self._load(identity, answer.expected_sequence)
        if w.status not in {
            "awaiting_clarification",
            "clarification_received",
            "alternatives_available",
            "deferred",
            "under_review",
        }:
            raise DocumentError("invalid_transition", "Clarification is not open.", 409)
        if not any(q.question_id == answer.question_id for q in w.questions):
            raise DocumentError("unknown_question", "Question is not part of this workspace.", 422)
        if (answer.provenance == "synthetic_fixture") != (
            w.request.provenance == "synthetic_fixture"
        ):
            raise DocumentError("provenance_mismatch", "Clarification provenance differs.", 409)
        if answer.disposition == "custom" and not answer.text.strip():
            raise DocumentError("missing_answer", "Custom answer cannot be empty.", 422)
        if answer.disposition == "alternative" and not any(
            a.alternative_id == answer.alternative_id for a in w.proposal.alternatives
        ):
            raise DocumentError("unknown_alternative", "Alternative unavailable.", 422)
        w.answers.append(answer)
        w.status = (
            CorrectionStatus.awaiting_clarification
            if answer.disposition == "unresolved"
            else CorrectionStatus.deferred
            if answer.disposition == "defer"
            else CorrectionStatus.clarification_received
        )
        flow(
            w,
            {
                "answer": lambda w: event(
                    w,
                    "clarification_answered",
                    answer.disposition,
                    answer.reviewer,
                    answer.provenance,
                ),
                "audit": lambda w: event(w, "awaiting_input", w.status),
            },
        )
        return self._commit(w, answer.expected_sequence)

    def review(self, identity, review):
        w = self._load(identity, review.expected_sequence)
        allowed = {
            "draft",
            "awaiting_clarification",
            "clarification_received",
            "alternatives_available",
            "under_review",
            "deferred",
        }
        if w.status not in allowed or not w.eligibility.draft_allowed:
            raise DocumentError("invalid_transition", "Workspace is not reviewable.", 409)
        if (review.provenance == "synthetic_fixture") != (
            w.request.provenance == "synthetic_fixture"
        ):
            raise DocumentError("provenance_mismatch", "Review provenance differs.", 409)
        decision = BusinessDecision(decision_id="decision_" + uuid.uuid4().hex, review=review)

        def decide(w):
            w.decisions.append(decision)
            event(w, "proposal_reviewed", review.action, review.reviewer, review.provenance)
            if review.action in {"reject", "withdraw", "defer", "request_clarification"}:
                w.status = {
                    "reject": CorrectionStatus.rejected,
                    "withdraw": CorrectionStatus.withdrawn,
                    "defer": CorrectionStatus.deferred,
                    "request_clarification": CorrectionStatus.awaiting_clarification,
                }[review.action]
                return
            patches = review.patches
            if review.alternative_id:
                chosen = next(
                    (
                        a
                        for a in w.proposal.alternatives
                        if a.alternative_id == review.alternative_id
                    ),
                    None,
                )
                if not chosen:
                    raise DocumentError("unknown_alternative", "Alternative unavailable.", 422)
                patches = [
                    RevisionPatch(
                        requirement_id=r,
                        expected_text=w.base_requirements[r],
                        expected_version=w.base_version,
                        replacement=[text],
                        rationale=review.rationale,
                    )
                    for r, text in chosen.wording.items()
                ]
                if review.action == "approve" and chosen.required_clarification:
                    raise DocumentError(
                        "clarification_required",
                        "Alternative still needs clarification; supply reviewed custom patches.",
                        409,
                    )
            if patches:
                started = perf_counter()
                w.diffs = validate_patches(w, patches)
                w.metrics.diff_seconds += perf_counter() - started
                w.patches = patches
                w.proposal.proposed_text = {
                    p.requirement_id: "\n".join(p.replacement) for p in patches
                }
            w.status = CorrectionStatus.under_review
            if review.action == "approve":
                validate_patches(w, w.patches)
                head, _ = self.store.head(
                    w.request.document_id, w.request.document_fingerprint, w.base_requirements
                )
                if head != w.base_version:
                    raise DocumentError("stale_patch", "Document head changed since proposal.", 409)
                if (
                    any(d.change_kind == "substantive" for d in w.diffs)
                    and not review.approve_substantive
                ):
                    raise DocumentError(
                        "substantive_consent_required",
                        "Explicit substantive-change approval required.",
                        409,
                    )
                if any(p.operation == "remove" for p in w.patches) and not review.approve_removal:
                    raise DocumentError(
                        "removal_consent_required", "Explicit removal approval required.", 409
                    )
                w.approval = ApprovalRecord(
                    approval_id="approval_" + uuid.uuid4().hex,
                    reviewer=review.reviewer,
                    version=w.base_version,
                    patches_hash=canonical_hash([p.model_dump(mode="json") for p in w.patches]),
                    decision_id=decision.decision_id,
                    scope=review.approval_scope,
                    assumptions=review.assumptions,
                )
                w.status = CorrectionStatus.approved
                event(
                    w,
                    "proposal_approved",
                    "Locally attributed action; organizational authority unverified.",
                    review.reviewer,
                    review.provenance,
                )

        flow(w, {"review": decide, "audit": lambda w: event(w, "awaiting_input", w.status)})
        return self._commit(w, review.expected_sequence)

    def apply(self, identity, sequence):
        w = self._load(identity, sequence)
        if w.status != "approved" or not w.approval or w.revision:
            raise DocumentError("approval_required", "Unapplied exact approval required.", 409)
        if w.approval.version != w.base_version or w.approval.patches_hash != canonical_hash(
            [p.model_dump(mode="json") for p in w.patches]
        ):
            raise DocumentError("approval_mismatch", "Approved patch content changed.", 409)

        def build(w):
            w.revision, w.derived_document = construct(w)
            w.status = CorrectionStatus.revision_created
            event(
                w,
                "revision_created",
                w.revision.revision_id,
                w.approval.reviewer,
                w.decisions[-1].review.provenance,
            )

        def plan(w):
            w.plan = RevalidationPlan(
                changed_requirement_ids=[p.requirement_id for p in w.patches],
                changed_source_ids=sorted(
                    {
                        s.source_id
                        for p in w.patches
                        for s in w.requirement_sources[p.requirement_id]
                    }
                ),
                unchanged_text_requirement_ids=[
                    r
                    for r, text in w.base_requirements.items()
                    if w.revision.requirements.get(r) == text
                ],
                affected_requirement_ids=w.impact.affected_requirement_ids,
                checks=[
                    "patch_integrity",
                    "source_ownership",
                    "graph_impact",
                    "explicit_formal_mapping",
                    "compatible_scenario",
                    "semantic_review",
                    "human_review",
                ],
                stale_artifacts=w.impact.stale_artifacts,
                limitations=[
                    "Old source citations are historical, not revised-document evidence.",
                    "No artifact crossing a changed document fingerprint is silently reused.",
                ],
            )
            w.status = CorrectionStatus.revalidation_pending
            event(w, "revalidation_planned", "Semantic, model and human checks remain distinct.")

        flow(
            w,
            {
                "revision": build,
                "impact": self._impact,
                "plan": plan,
                "audit": lambda w: event(w, "audit_persisted", w.status),
            },
        )
        return self._commit(w, sequence, apply=True)

    def revalidate(self, identity, request):
        from app.corrections.revalidation import revalidate

        w = self._load(identity, request.expected_sequence)
        if (
            w.status
            not in {
                "revalidation_pending",
                "revalidation_partial",
                "revalidation_failed",
                "revalidation_passed_for_tested_checks",
            }
            or not w.revision
        ):
            raise DocumentError(
                "invalid_transition", "Applied revision required for revalidation.", 409
            )
        revalidate(w, request, self._document(w))
        return self._commit(w, request.expected_sequence)
