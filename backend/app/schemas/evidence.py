"""Versioned evidence passports; source, meaning, models and approval stay separate."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from app.schemas.documents import SourceReference
from app.schemas.formal import VerificationRequest
from app.schemas.intelligence import DefectFinding, EvidenceCitation, StrictModel
from pydantic import Field, StrictBool, model_validator

VERSION = "8.0.0"
ClaimKind = Literal[
    "documented_fact",
    "semantic_interpretation",
    "logical_conclusion",
    "simulated_outcome",
    "potential_business_impact",
    "assumption",
    "recommendation",
]


class EvidenceSupportStatus(StrEnum):
    supported = "supported"
    partial = "partially_supported"
    contradicted = "contradicted"
    ambiguous = "ambiguous"
    insufficient = "insufficient_evidence"
    not_assessable = "not_assessable"
    not_run = "not_run"


class EvidenceClaim(StrictModel):
    claim_id: str = Field(pattern=r"^claim_[a-f0-9]{32}$")
    kind: ClaimKind
    text: str = Field(min_length=1, max_length=6000)
    requirement_ids: list[str] = Field(default_factory=list, max_length=30)
    source_ids: list[str] = Field(default_factory=list, max_length=20)
    assertion: Literal["general", "incompatible_mandatory_outcomes", "modeled_conflict"] = "general"
    assumptions: list[str] = Field(default_factory=list, max_length=20)


class EvidenceSource(StrictModel):
    reference: SourceReference
    match: Literal["exact", "normalized"]
    cited_quote: str = Field(max_length=20000)


class EvidenceItem(StrictModel):
    item_id: str
    method: Literal["source", "semantic", "graph", "z3", "simpy", "human"]
    artifact_id: str | None = None
    claim_ids: list[str] = Field(default_factory=list)
    summary: str
    details: dict = Field(default_factory=dict)
    assumptions: list[str] = Field(default_factory=list)


class EvidenceCheck(StrictModel):
    method: str
    applicable_claim_ids: list[str] = Field(default_factory=list)


class EvidenceCheckResult(EvidenceCheck):
    check_id: str
    status: Literal[
        "passed",
        "failed",
        "supported",
        "contradicted",
        "ambiguous",
        "unavailable",
        "not_applicable",
        "not_run",
        "incomplete",
    ]
    summary: str
    source_ids: list[str] = Field(default_factory=list)
    artifact_id: str | None = None


class SemanticSupportAssessment(StrictModel):
    claim_id: str = Field(pattern=r"^claim_[a-f0-9]{32}$")
    status: EvidenceSupportStatus
    rationale: str = Field(min_length=1, max_length=2000)
    citations: list[EvidenceCitation] = Field(default_factory=list, max_length=20)
    missing_information: list[str] = Field(default_factory=list, max_length=10)


class SemanticReviewResponse(StrictModel):
    assessments: list[SemanticSupportAssessment] = Field(max_length=50)


class AlternativeInterpretation(StrictModel):
    interpretation_id: str = Field(min_length=1, max_length=100)
    claim_id: str = Field(pattern=r"^claim_[a-f0-9]{32}$")
    original_interpretation: str = Field(min_length=1, max_length=3000)
    alternative_interpretation: str = Field(min_length=1, max_length=3000)
    supporting_source_ids: list[str] = Field(default_factory=list, max_length=20)
    contradicting_source_ids: list[str] = Field(default_factory=list, max_length=20)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    missing_information: list[str] = Field(default_factory=list, max_length=20)
    required_clarification: str = Field(min_length=1, max_length=2000)
    provenance: Literal["human_supplied", "synthetic_fixture"]


class VerificationDisagreement(StrictModel):
    disagreement_id: str
    dimension: str
    original: str
    challenger: str
    summary: str
    unresolved: Literal[True] = True


class ChallengerAssessment(StrictModel):
    method: Literal["deterministic_extended_stage4"] = "deterministic_extended_stage4"
    objections: list[str] = Field(default_factory=list)
    duplicate_of: str | None = None
    summary: str
    independent_model_diversity: Literal[False] = False


DecisionStatus = Literal[
    "supported_finding",
    "partially_supported_finding",
    "formally_inconsistent_under_reviewed_assumptions",
    "formally_inconsistent_under_unreviewed_assumptions",
    "behaviorally_reproduced_in_a_modeled_scenario",
    "rejected_unsupported_claim",
    "contradicted_by_available_evidence",
    "duplicate_finding",
    "clarification_required",
    "insufficient_evidence",
    "verification_incomplete",
    "not_applicable",
]


class VerificationDecision(StrictModel):
    status: DecisionStatus
    reasons: list[str]
    claim_statuses: dict[str, str]
    dimensions: dict[str, str]
    strength: list[str]
    human_approval: Literal["not_approved"] = "not_approved"


class VerificationProvenance(StrictModel):
    mode: Literal["offline", "cache_only", "fixture", "live"]
    semantic_method: Literal[
        "not_run", "synthetic_fixture", "human_supplied", "cache", "live", "mixed"
    ] = "not_run"
    original_finding_provenance: list[str]
    supplied_author: str | None = None
    independent_inference: bool = False
    model_diversity_claimed: Literal[False] = False
    schema_version: Literal["8.0.0"] = VERSION


class VerificationLimitation(StrictModel):
    code: str
    message: str


class HumanReviewRequirement(StrictModel):
    review_id: str
    finding_id: str
    requirement_ids: list[str]
    source_ids: list[str]
    unresolved_question: str
    alternatives: list[str]
    potential_consequences: str
    required_decision: str
    current_status: str
    business_approval_granted: Literal[False] = False


class FindingIntake(StrictModel):
    finding: DefectFinding
    claims: list[EvidenceClaim] = Field(default_factory=list, max_length=30)
    alternatives: list[AlternativeInterpretation] = Field(default_factory=list, max_length=10)
    semantic_assessments: list[SemanticSupportAssessment] = Field(
        default_factory=list, max_length=30
    )
    assessment_provenance: Literal["human_supplied", "synthetic_fixture"] | None = None
    author: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def attribution(self):
        import re

        if not re.fullmatch(r"finding_[a-f0-9]{32}", self.finding.finding_id):
            raise ValueError("Invalid stable finding identifier")
        if self.semantic_assessments and (not self.assessment_provenance or not self.author):
            raise ValueError("Supplied review requires explicit provenance and attribution")
        return self


class EvidenceVerificationRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    document_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    analysis_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    investigation_id: str | None = Field(default=None, pattern=r"^investigation_[a-f0-9]{32}$")
    graph_id: str | None = Field(default=None, pattern=r"^graph_[a-f0-9]{32}$")
    verification_ids: list[str] = Field(
        default_factory=list, max_length=10, description="Actual stored Stage 6 execution IDs"
    )
    simulation_ids: list[str] = Field(default_factory=list, max_length=10)
    candidates: list[FindingIntake] = Field(default_factory=list, max_length=200)
    mode: Literal["offline", "cache_only", "fixture", "live"] = "offline"
    provenance: Literal["existing_analysis", "human_authored", "synthetic_fixture"] = (
        "existing_analysis"
    )
    author: str | None = Field(default=None, min_length=1, max_length=100)
    authorize_live: StrictBool = False
    max_requests: int = Field(default=0, ge=0, le=10)
    batch_size: int = Field(default=20, ge=1, le=50)
    max_context_characters: int = Field(default=30000, ge=1000, le=60000)
    max_wall_seconds: float = Field(default=10, gt=0, le=30, allow_inf_nan=False)
    output_language: Literal["ru", "en"] = "en"
    bypass_cache: Literal[False] = False

    @model_validator(mode="before")
    @classmethod
    def bounded(cls, value):
        return VerificationRequest.bound_raw_tree(value)

    @model_validator(mode="after")
    def modes(self):
        import re

        if any(not re.fullmatch(r"verification_[a-f0-9]{32}", v) for v in self.verification_ids):
            raise ValueError("Invalid formal verification ID")
        if any(not re.fullmatch(r"simulation_[a-f0-9]{32}", v) for v in self.simulation_ids):
            raise ValueError("Invalid simulation ID")
        if len(self.verification_ids) != len(set(self.verification_ids)) or len(
            self.simulation_ids
        ) != len(set(self.simulation_ids)):
            raise ValueError("Duplicate artifact ID")
        if self.provenance == "synthetic_fixture" and self.mode != "fixture":
            raise ValueError("Synthetic inputs require fixture mode")
        if self.candidates and self.provenance == "human_authored" and not self.author:
            raise ValueError("Human-authored input requires attribution")
        for c in self.candidates:
            if (
                c.assessment_provenance == "synthetic_fixture"
                or any(a.provenance == "synthetic_fixture" for a in c.alternatives)
            ) and self.mode != "fixture":
                raise ValueError("Synthetic assessments must be isolated")
        return self


class EvidenceCoverage(StrictModel):
    total_candidates: int = 0
    assessed_findings: int = 0
    unprocessed_finding_ids: list[str] = Field(default_factory=list)
    source_valid_findings: int = 0
    semantic_reviewed_claims: int = 0
    semantic_not_run_claims: int = 0
    by_decision: dict[str, int] = Field(default_factory=dict)
    exhaustive_verification: Literal[False] = False


class EvidenceVerificationMetrics(StrictModel):
    finding_count: int = 0
    check_count: int = 0
    verification_seconds: float = 0
    passport_seconds: float = 0
    persistence_seconds: float = 0
    semantic_requests: list[dict] = Field(default_factory=list)
    actual_live_requests: int = 0


class EvidencePassport(StrictModel):
    passport_id: str = Field(pattern=r"^passport_[a-f0-9]{32}$")
    run_id: str = Field(pattern=r"^evidence_run_[a-f0-9]{32}$")
    finding_id: str
    document_id: str
    document_fingerprint: str
    analysis_id: str | None
    investigation_id: str | None
    graph_id: str | None
    finding: DefectFinding
    claims: list[EvidenceClaim]
    sources: list[EvidenceSource]
    checks: list[EvidenceCheckResult]
    semantic_assessments: list[SemanticSupportAssessment]
    evidence: list[EvidenceItem]
    alternatives: list[AlternativeInterpretation]
    disagreements: list[VerificationDisagreement]
    challenger: ChallengerAssessment
    decision: VerificationDecision
    human_review: list[HumanReviewRequirement]
    assumptions: list[str]
    limitations: list[VerificationLimitation]
    provenance: VerificationProvenance
    related_graph_nodes: list[str] = Field(default_factory=list)
    evidence_paths: list[dict] = Field(default_factory=list)
    severity_review: dict
    input_identity: str
    schema_version: Literal["8.0.0"] = VERSION
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class EvidenceVerificationRun(StrictModel):
    run_id: str = Field(pattern=r"^evidence_run_[a-f0-9]{32}$")
    request: EvidenceVerificationRequest
    input_identity: str
    context_hashes: dict[str, str]
    status: Literal["completed", "partial", "insufficient_information", "resource_limit_reached"]
    passports: list[EvidencePassport]
    events: list[dict]
    coverage: EvidenceCoverage
    metrics: EvidenceVerificationMetrics
    limitations: list[str]
    schema_version: Literal["8.0.0"] = VERSION
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
