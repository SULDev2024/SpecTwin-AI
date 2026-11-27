"""Stage 3 wire contracts and locally grounded artifacts. No formal verification claims."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from app.schemas.documents import SourceReference
from pydantic import BaseModel, ConfigDict, Field, StrictBool

SCHEMA_VERSION = "3.0.2"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequirementClassification(StrEnum):
    functional = "functional"
    non_functional = "non_functional"
    business_rule = "business_rule"
    acceptance_criterion = "acceptance_criterion"
    api = "api"
    data = "data"
    security = "security"
    interface = "interface"
    operational = "operational"
    unspecified = "unspecified"


class AnalysisStatus(StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    partial = "partial"
    failed = "failed"
    quota_blocked = "quota_blocked"


class VerificationStatus(StrEnum):
    source_validated_semantics_unverified = "source_validated_semantics_unverified"
    rejected = "rejected"


class QualityCriterion(StrEnum):
    clarity = "clarity"
    unambiguity = "unambiguity"
    completeness = "completeness"
    consistency = "consistency"
    verifiability = "verifiability"
    feasibility = "feasibility"
    necessity = "necessity"
    singularity = "singularity"
    traceability = "traceability"
    implementation_independence = "implementation_independence"


class EvidenceCitation(StrictModel):
    source_id: str
    quote: str = Field(max_length=20000)
    match: Literal["exact", "normalized"]


class EvidenceReference(StrictModel):
    citation_method: Literal["model_quote", "local_source_resolution"] = "model_quote"
    evidence_scope: Literal["source_block", "selected_span"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    relevance_explanation: str | None = Field(default=None, exclude_if=lambda value: value is None)
    normalization_operations: dict[str, list[str]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cited_source_id: str
    reference: SourceReference
    cited_quote: str
    match: Literal["exact", "normalized"]
    source_valid: Literal[True] = True
    semantic_support: Literal["not_independently_verified"] = "not_independently_verified"


class RequirementDraft(StrictModel):
    key: str
    original_identifier: str | None
    statement: str = Field(min_length=1, max_length=6000)
    category: RequirementClassification
    interpretation: Literal["explicit", "inferred"]
    actor: str | None
    preconditions: list[str]
    expected_behavior: str | None
    constraints: list[str]
    related_keys: list[str]
    uncertainty: list[str]
    evidence: list[EvidenceCitation] = Field(min_length=1, max_length=20)


class ExtractionResponse(StrictModel):
    requirements: list[RequirementDraft] = Field(max_length=500)
    descriptive_source_ids: list[str]
    limitations: list[str]


class SemanticRequirement(StrictModel):
    requirement_id: str
    original_identifier: str | None
    original_source_text: str
    statement: str
    category: RequirementClassification
    interpretation: Literal["explicit", "inferred"]
    actor: str | None
    preconditions: list[str]
    expected_behavior: str | None
    constraints: list[str]
    related_requirement_ids: list[str]
    uncertainty: list[str]
    evidence: list[EvidenceReference]
    extraction_method: Literal["gemini", "fixture_replay"]


class CriterionAssessment(StrictModel):
    criterion: QualityCriterion
    outcome: Literal["satisfied", "potential_issue", "not_assessable", "not_applicable"]
    reason: str


class RequirementQualityAssessment(StrictModel):
    requirement_id: str
    criteria: list[CriterionAssessment]


class Recommendation(StrictModel):
    kind: Literal["suggested_correction", "clarification"]
    text: str


class ClarificationQuestion(StrictModel):
    text: str
    requirement_ids: list[str]


class FindingDraft(StrictModel):
    category: Literal[
        "ambiguity",
        "missing_information",
        "unverifiable",
        "contradiction",
        "terminology",
        "dependency",
        "acceptance_mismatch",
        "api_inconsistency",
        "duplicate",
        "compound",
        "unsupported_assumption",
        "other",
    ]
    criterion: QualityCriterion
    requirement_ids: list[str]
    severity: Literal["critical", "high", "medium", "low"]
    explanation: str
    impact: str
    related_behavior: str
    evidence: list[EvidenceCitation] = Field(min_length=1, max_length=20)
    recommendation: Recommendation


class DefectFinding(StrictModel):
    finding_id: str
    category: str
    criterion: QualityCriterion
    requirement_ids: list[str]
    severity: Literal["critical", "high", "medium", "low"]
    explanation: str
    impact: str
    related_behavior: str
    evidence: list[EvidenceReference]
    recommendation: Recommendation
    verification_status: VerificationStatus
    provenance: list[str]


class IndividualResponse(StrictModel):
    assessments: list[RequirementQualityAssessment] = Field(max_length=500)
    findings: list[FindingDraft] = Field(max_length=200)
    limitations: list[str]


class GlobalResponse(StrictModel):
    findings: list[FindingDraft] = Field(max_length=200)
    reviewed_section_ids: list[str]
    limitations: list[str]
    clarification_questions: list[ClarificationQuestion]


class CombinedResponse(StrictModel):
    individual: IndividualResponse
    global_review: GlobalResponse


class AnalysisRequest(StrictModel):
    transport_profile: Literal["legacy", "compact"] = "legacy"
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    mode: Literal["live", "cache_only", "fixture"] = "cache_only"
    authorize_live: StrictBool = Field(
        default=False,
        description="Explicit consent to transmit document content to Google for live inference.",
    )
    output_language: Literal["ru", "en"] = "ru"
    max_requests: int = Field(default=3, ge=0, le=30)
    bypass_cache: bool = False
    combine_reviews: bool = False
    resume_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    fixture_name: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class IntelligenceSettings(StrictModel):
    requests_per_minute: int = Field(default=5, ge=1)
    requests_per_day: int = Field(default=100, ge=1)
    tokens_per_minute: int = Field(default=100000, ge=1)
    max_requests_per_analysis: int = Field(default=3, ge=0, le=30)
    max_concurrent_requests: int = Field(default=1, ge=1, le=8)
    max_retry_attempts: int = Field(default=0, ge=0, le=0)
    timeout_seconds: int = Field(default=120, ge=1, le=300)
    max_output_tokens: int = Field(default=24000, ge=128, le=65536)
    thinking_budget: int | None = Field(default=None, ge=0, le=24576)
    max_input_characters: int = Field(default=70000, ge=2000, le=300000)
    max_response_bytes: int = Field(default=2_000_000, ge=1000, le=10_000_000)
    quality_criteria: list[QualityCriterion] = Field(default_factory=lambda: list(QualityCriterion))


class GeminiRequestMetrics(StrictModel):
    finish_reasons: list[str] = Field(default_factory=list)
    request_id: str
    stage: str
    model: Literal["gemini-2.5-flash", "gemini-4-hydrogen"] = "gemini-2.5-flash"
    provenance: Literal["live", "cache", "fixture_replay", "blocked"]
    cache_key: str
    cache_status: Literal["hit", "miss", "bypass", "not_applicable"] = "miss"
    status: str
    http_status: int | None = None
    returned_model: str | None = None
    error_category: str | None = None
    provider_status: str | None = None
    message: str | None = None
    latency_seconds: float = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    total_tokens: int | None = None
    estimated_input_tokens: int
    retry_after_seconds: int | None = None
    timestamp: datetime


class AnalysisMetrics(StrictModel):
    requests: list[GeminiRequestMetrics] = Field(default_factory=list)
    live_attempts: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    fixture_replays: int = 0
    blocked_requests: int = 0
    reported_total_tokens: int = 0
    token_usage_complete: bool = True


class AnalysisCoverage(StrictModel):
    total_source_blocks: int
    extraction_source_block_ids: list[str] = Field(default_factory=list)
    extraction_source_ids: list[str] = Field(default_factory=list)
    descriptive_source_ids: list[str] = Field(default_factory=list)
    extracted_requirements: int = 0
    individually_assessed_requirement_ids: list[str] = Field(default_factory=list)
    global_section_ids: list[str] = Field(default_factory=list)
    global_source_ids: list[str] = Field(default_factory=list)
    global_strategy: str = "not_run"
    all_relationships_exhaustively_checked: Literal[False] = False
    skipped_or_unsupported: list[str] = Field(default_factory=list)
    invalid_evidence_references: int = 0
    accepted_findings: int = 0
    rejected_findings: int = 0
    partial_reasons: list[str] = Field(default_factory=list)


class RejectedItem(StrictModel):
    stage: str
    kind: str
    reason: str
    payload: dict


class AnalysisResult(StrictModel):
    finding_inference_ids: dict[str, list[str]] = Field(default_factory=dict)
    context_manifest: dict = Field(default_factory=dict)
    batch_checkpoints: dict[str, dict] = Field(default_factory=dict)
    analysis_id: str
    request: AnalysisRequest
    status: AnalysisStatus
    document_fingerprint: str
    parser_version: str
    schema_version: str = SCHEMA_VERSION
    model: Literal["gemini-2.5-flash", "gemini-4-hydrogen"] = "gemini-2.5-flash"
    created_at: datetime
    updated_at: datetime
    prompt_metadata: dict[str, dict[str, str]] = Field(default_factory=dict)
    execution_provenance: list[str] = Field(default_factory=list)
    requirements: list[SemanticRequirement] = Field(default_factory=list)
    assessments: list[RequirementQualityAssessment] = Field(default_factory=list)
    findings: list[DefectFinding] = Field(default_factory=list)
    clarification_questions: list[ClarificationQuestion] = Field(default_factory=list)
    rejected: list[RejectedItem] = Field(default_factory=list)
    coverage: AnalysisCoverage
    metrics: AnalysisMetrics = Field(default_factory=AnalysisMetrics)
    completed_steps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
