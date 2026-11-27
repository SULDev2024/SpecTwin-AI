"""SpecFlow contracts: proposals, local decisions and versioned evidence remain separate."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from app.schemas.documents import ParsedDocument, SourceReference
from app.schemas.evidence import (
    EvidencePassport,
    EvidenceVerificationRequest,
    EvidenceVerificationRun,
)
from app.schemas.formal import VerificationRequest, VerificationResult
from app.schemas.graphs import ImpactAnalysisResult
from app.schemas.intelligence import DefectFinding, StrictModel
from app.schemas.simulations import ScenarioComparison, SimulationScenario
from pydantic import Field, StrictBool, model_validator

ID = r"^correction_[a-f0-9]{32}$"
FP = r"^[a-f0-9]{64}$"


def now():
    return datetime.now(UTC)


class CorrectionStatus(StrEnum):
    draft = "draft"
    awaiting_clarification = "awaiting_clarification"
    clarification_received = "clarification_received"
    alternatives_available = "alternatives_available"
    under_review = "under_review"
    approved = "approved"
    rejected = "rejected"
    deferred = "deferred"
    withdrawn = "withdrawn"
    revision_created = "revision_created"
    revalidation_pending = "revalidation_pending"
    revalidation_partial = "revalidation_partial"
    revalidation_passed_for_tested_checks = "revalidation_passed_for_tested_checks"
    revalidation_failed = "revalidation_failed"
    superseded = "superseded"
    stale = "stale"


class CorrectionProvenance(StrictModel):
    method: Literal[
        "existing_recommendation",
        "deterministic",
        "human_authored",
        "cache",
        "live",
        "synthetic_fixture",
    ]
    author: str | None = Field(default=None, max_length=100)
    inference_ids: list[str] = Field(default_factory=list, max_length=20)
    authenticated_organizational_authority: Literal[False] = False


class CorrectionEligibility(StrictModel):
    kind: Literal[
        "supported_defect",
        "potential_defect",
        "partially_supported_defect",
        "rejected_finding",
        "duplicate_finding",
        "ambiguous_requirement",
        "missing_business_information",
        "unresolved_semantics",
        "unsupported_formalization",
    ]
    draft_allowed: bool
    application_allowed_without_review: Literal[False] = False
    original_passport_status: str
    reasons: list[str]


class CorrectionRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    document_fingerprint: str = Field(pattern=FP)
    finding_id: str = Field(pattern=r"^finding_[a-f0-9]{32}$")
    passport_id: str = Field(pattern=r"^passport_[a-f0-9]{32}$")
    analysis_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    graph_id: str | None = Field(default=None, pattern=r"^graph_[a-f0-9]{32}$")
    provenance: Literal["existing_analysis", "human_authored", "synthetic_fixture"] = (
        "existing_analysis"
    )
    author: str | None = Field(default=None, max_length=100)


class ClarificationQuestion(StrictModel):
    question_id: str
    finding_id: str
    sources: list[SourceReference]
    text: str = Field(min_length=1, max_length=4000)
    why: str
    supported_interpretations: list[str] = Field(default_factory=list, max_length=10)
    consequences: str
    required_decision: str
    custom_answer_allowed: Literal[True] = True
    unresolved_allowed: Literal[True] = True


class ClarificationAnswer(StrictModel):
    expected_sequence: int = Field(ge=1)
    question_id: str
    disposition: Literal["custom", "alternative", "unresolved", "defer"]
    text: str = Field(default="", max_length=4000)
    alternative_id: str | None = None
    reviewer: str = Field(min_length=1, max_length=100)
    provenance: Literal["human_authored", "synthetic_fixture"] = "human_authored"


class CorrectionAlternative(StrictModel):
    alternative_id: str | None = Field(default=None, pattern=r"^alternative_[a-f0-9]{32}$")
    wording: dict[str, str] = Field(max_length=20)
    intended_behavior: str = Field(min_length=1, max_length=4000)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    advantages: list[str] = Field(default_factory=list, max_length=20)
    disadvantages: list[str] = Field(default_factory=list, max_length=20)
    required_clarification: list[str] = Field(default_factory=list, max_length=20)
    sources: list[SourceReference] = Field(default_factory=list, max_length=40)
    limitations: list[str] = Field(
        default_factory=lambda: ["Proposed wording is not business approval."]
    )
    provenance: CorrectionProvenance

    @model_validator(mode="after")
    def bounded_wording(self):
        if not self.wording or any(not v.strip() or len(v) > 20000 for v in self.wording.values()):
            raise ValueError("Bounded nonempty requirement wording required")
        return self


class AlternativeRequest(StrictModel):
    expected_sequence: int = Field(ge=1)
    alternative: CorrectionAlternative


class RevisionPatch(StrictModel):
    operation: Literal[
        "replace",
        "add_condition",
        "add_exception",
        "clarify_scope",
        "add_acceptance",
        "update_technical",
        "split",
        "remove",
    ] = "replace"
    requirement_id: str = Field(min_length=1, max_length=100)
    expected_text: str = Field(min_length=1, max_length=20000)
    replacement: list[str] = Field(default_factory=list, max_length=10)
    expected_version: str = Field(pattern=FP)
    rationale: str = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def operations(self):
        if any(not t.strip() or len(t) > 20000 for t in self.replacement):
            raise ValueError("Invalid revised text")
        if self.operation == "remove" and self.replacement:
            raise ValueError("Removal has no replacement")
        if self.operation == "split" and len(self.replacement) < 2:
            raise ValueError("Split requires separate requirements")
        if self.operation not in {"remove", "split"} and len(self.replacement) != 1:
            raise ValueError("Operation requires one complete revised wording")
        return self


class RevisionDiff(StrictModel):
    requirement_id: str
    before: str
    after: list[str]
    unified_diff: str
    added: list[str]
    removed: list[str]
    protected_tokens_before: list[str]
    protected_tokens_after: list[str]
    change_kind: Literal["editorial", "substantive"]
    semantic_equivalence: Literal["not_established"] = "not_established"
    changed_dimensions: list[str]


class HumanReview(StrictModel):
    expected_sequence: int = Field(ge=1)
    action: Literal[
        "accept",
        "reject",
        "request_clarification",
        "select_alternative",
        "custom",
        "defer",
        "withdraw",
        "submit",
        "approve",
    ]
    reviewer: str = Field(min_length=1, max_length=100)
    rationale: str = Field(min_length=1, max_length=4000)
    alternative_id: str | None = None
    patches: list[RevisionPatch] = Field(default_factory=list, max_length=20)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    approve_substantive: StrictBool = False
    approve_removal: StrictBool = False
    approval_scope: str = Field(default="local_supplied_review_action", max_length=1000)
    provenance: Literal["human_authored", "synthetic_fixture"] = "human_authored"


class BusinessDecision(StrictModel):
    decision_id: str
    review: HumanReview
    recorded_at: datetime = Field(default_factory=now)
    organizational_authority_verified: Literal[False] = False


class ApprovalRecord(StrictModel):
    approval_id: str
    reviewer: str
    version: str
    patches_hash: str
    decision_id: str
    scope: str
    assumptions: list[str]
    recorded_at: datetime = Field(default_factory=now)
    organizational_authority_verified: Literal[False] = False


class RequirementRevision(StrictModel):
    logical_id: str
    original_id: str
    before: str
    after: list[str]
    historical_sources: list[SourceReference]


class DocumentRevision(StrictModel):
    revision_id: str
    document_id: str
    original_fingerprint: str
    parent_version: str
    fingerprint: str
    requirements: dict[str, str]
    patches: list[RevisionPatch]
    changes: list[RequirementRevision]
    author: str
    rationale: str
    proposal_id: str
    approval_id: str
    created_at: datetime = Field(default_factory=now)
    format: Literal["structured_requirements_overlay"] = "structured_requirements_overlay"


class CorrectionImpact(StrictModel):
    queries: list[ImpactAnalysisResult] = Field(default_factory=list)
    affected_requirement_ids: list[str] = Field(default_factory=list)
    stale_artifacts: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class RevalidationPlan(StrictModel):
    changed_requirement_ids: list[str]
    changed_source_ids: list[str] = Field(default_factory=list)
    unchanged_text_requirement_ids: list[str] = Field(default_factory=list)
    affected_requirement_ids: list[str]
    checks: list[str]
    semantic_checks: Literal["future_inference_required"] = "future_inference_required"
    stale_artifacts: list[str]
    reusable_artifacts: list[str] = Field(default_factory=list)
    limitations: list[str]


class RevalidationInput(StrictModel):
    expected_sequence: int = Field(ge=1)
    original_formal: VerificationRequest | None = None
    revised_formal: VerificationRequest | None = None
    requirement_mapping: dict[str, str] = Field(default_factory=dict, max_length=1000)
    original_scenario: SimulationScenario | None = None
    revised_scenario: SimulationScenario | None = None
    revised_evidence: EvidenceVerificationRequest | None = None


class CorrectionComparison(StrictModel):
    status: str
    formal_original_id: str | None = None
    formal_revised_id: str | None = None
    formal_original_status: str = "not_run"
    formal_revised_status: str = "not_run"
    simulation_comparison_id: str | None = None
    first_divergence: int | None = None
    limitations: list[str] = Field(default_factory=list)


class RevalidationResult(StrictModel):
    revalidation_id: str
    revision_id: str
    deterministic_status: str
    formal_status: str
    behavioral_status: str
    semantic_status: Literal["not_run"] = "not_run"
    resolution: list[str]
    comparison: CorrectionComparison
    passport_ids: list[str] = Field(default_factory=list)
    original_passport_id: str
    original_verification: VerificationResult | None = None
    revised_verification: VerificationResult | None = None
    simulation: ScenarioComparison | None = None
    evidence_run: EvidenceVerificationRun | None = None
    complete_requirements_correctness: Literal[False] = False
    limitations: list[str]


class CorrectionProposal(StrictModel):
    proposal_id: str
    finding_id: str
    requirement_ids: list[str]
    original_document_fingerprint: str
    original_text: dict[str, str]
    proposed_text: dict[str, str] = Field(default_factory=dict)
    sources: list[SourceReference]
    rationale: str
    alternatives: list[CorrectionAlternative] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    required_decisions: list[str] = Field(default_factory=list)
    verification_status: str
    provenance: CorrectionProvenance


class CorrectionAuditEvent(StrictModel):
    sequence: int
    event_id: str
    kind: str
    actor: str | None
    provenance: str
    details: str
    at: datetime = Field(default_factory=now)


class CorrectionMetrics(StrictModel):
    workflow_seconds: float = 0
    impact_seconds: float = 0
    diff_seconds: float = 0
    persistence_seconds: float = 0
    revalidation_seconds: float = 0
    mathematical_seconds: float = 0
    simulation_seconds: float = 0
    live_gemini_requests: Literal[0] = 0


class CorrectionCoverage(StrictModel):
    source_scope: str = "partial_or_supplied_inputs_only"
    semantic_revalidation: Literal["not_run"] = "not_run"
    exhaustive: Literal[False] = False


class CorrectionWorkspace(StrictModel):
    correction_id: str = Field(pattern=ID)
    request: CorrectionRequest
    sequence: int = Field(default=1, ge=1)
    status: CorrectionStatus
    finding: DefectFinding
    passport: EvidencePassport
    eligibility: CorrectionEligibility
    base_version: str
    base_requirements: dict[str, str]
    requirement_sources: dict[str, list[SourceReference]]
    proposal: CorrectionProposal
    questions: list[ClarificationQuestion] = Field(default_factory=list)
    answers: list[ClarificationAnswer] = Field(default_factory=list)
    decisions: list[BusinessDecision] = Field(default_factory=list)
    approval: ApprovalRecord | None = None
    patches: list[RevisionPatch] = Field(default_factory=list)
    diffs: list[RevisionDiff] = Field(default_factory=list)
    impact: CorrectionImpact | None = None
    revision: DocumentRevision | None = None
    derived_document: ParsedDocument | None = None
    plan: RevalidationPlan | None = None
    revalidation: RevalidationResult | None = None
    comparison: CorrectionComparison | None = None
    audit: list[CorrectionAuditEvent] = Field(default_factory=list)
    metrics: CorrectionMetrics = Field(default_factory=CorrectionMetrics)
    coverage: CorrectionCoverage = Field(default_factory=CorrectionCoverage)
