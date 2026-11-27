"""Typed graph contracts; credentials and runtime clients are deliberately absent."""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from app.schemas.documents import SourceReference
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisMetrics,
    AnalysisResult,
    AnalysisStatus,
    DefectFinding,
    RejectedItem,
    RequirementClassification,
    RequirementQualityAssessment,
    StrictModel,
)
from pydantic import ConfigDict, Field, StrictBool, model_validator

VERSION = "4.0.0"


class Role(StrEnum):
    extraction = "requirement_extraction"
    business = "business_analyst"
    logic = "logic_consistency"
    qa = "quality_assurance"
    technical = "technical_architecture"
    standards = "requirements_standards"
    challenger = "challenger"
    coordinator = "coordinator"


class AgentStatus(StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    partial = "partial"
    blocked = "blocked"
    skipped = "skipped"
    failed = "failed"


class Immutable(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InvestigationRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    mode: Literal["live", "cache_only", "fixture"] = "cache_only"
    authorize_live: StrictBool = False
    output_language: Literal["ru", "en"] = "ru"
    max_requests: int = Field(default=3, ge=0, le=30)
    fixture_name: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    resume_id: str | None = Field(default=None, pattern=r"^investigation_[a-f0-9]{32}$")
    inference_strategy: Literal["shared"] = "shared"


class AgentDefinition(Immutable):
    role: Role
    responsibilities: tuple[str, ...]
    execution_method: Literal["shared_phase", "shared_response_projection", "deterministic"]
    criteria: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()


class AgentExecution(Immutable):
    execution_id: str
    role: Role | None
    node: str
    status: AgentStatus
    started_at: datetime
    completed_at: datetime
    duration_seconds: float = Field(ge=0)
    method: str
    limitations: tuple[str, ...] = ()


class AgentFinding(Immutable):
    finding: DefectFinding
    originating_roles: tuple[Role, ...] = Field(min_length=1)
    shared_inference_ids: tuple[str, ...] = Field(min_length=1)
    request_ids: tuple[str, ...] = ()
    source_validation: Literal["pending", "valid", "rejected"] = "pending"
    semantic_verification: Literal["not_independently_verified"] = "not_independently_verified"


class AgentContribution(Immutable):
    contribution_id: str
    role: Role
    requirement_ids: tuple[str, ...]
    sources: tuple[SourceReference, ...]
    assessments: tuple[RequirementQualityAssessment, ...] = ()
    finding_ids: tuple[str, ...] = ()
    execution_method: str
    input_provenance: tuple[str, ...]
    shared_inference_ids: tuple[str, ...]
    started_at: datetime
    completed_at: datetime
    duration_seconds: float = Field(ge=0)
    validation_status: AgentStatus
    limitations: tuple[str, ...] = ()


class InvestigationEvent(Immutable):
    event_id: str
    sequence: int = Field(ge=1)
    timestamp: datetime
    kind: str
    node: str
    role: Role | None = None
    summary: str
    inference_ids: tuple[str, ...] = ()


class AgentDisagreement(Immutable):
    disagreement_id: str
    kind: Literal["assessment_outcome", "severity"]
    contribution_ids: tuple[str, ...]
    requirement_ids: tuple[str, ...]
    source_ids: tuple[str, ...]
    summary: str
    unresolved: Literal[True] = True
    independent_opinions: Literal[False] = False


class EvidenceOutcome(Immutable):
    item_id: str
    valid: bool
    reason: str
    source_ids: tuple[str, ...] = ()
    semantic_verification: Literal["not_performed"] = "not_performed"


class WorkflowCoverage(StrictModel):
    analysis: AnalysisCoverage
    executed_nodes: list[str] = Field(default_factory=list)
    completed_roles: list[Role] = Field(default_factory=list)
    blocked_roles: list[Role] = Field(default_factory=list)
    prepared_source_ids: list[str] = Field(default_factory=list)
    independent_model_opinions: Literal[0] = 0
    exhaustive_defect_detection: Literal[False] = False


class InvestigationState(Immutable):
    investigation_id: str = Field(pattern=r"^investigation_[a-f0-9]{32}$")
    document_id: str
    document_fingerprint: str
    configuration: InvestigationRequest
    compatibility_hash: str
    schema_version: str = VERSION
    revision: int = Field(default=0, ge=0)
    status: AnalysisStatus = AnalysisStatus.pending
    analysis: AnalysisResult
    classifications: dict[str, RequirementClassification] = Field(default_factory=dict)
    candidate_findings: list[AgentFinding] = Field(default_factory=list)
    accepted_findings: list[AgentFinding] = Field(default_factory=list)
    rejected_findings: list[RejectedItem] = Field(default_factory=list)
    evidence_outcomes: list[EvidenceOutcome] = Field(default_factory=list)
    agents: list[AgentDefinition]
    executions: list[AgentExecution] = Field(default_factory=list)
    contributions: list[AgentContribution] = Field(default_factory=list)
    disagreements: list[AgentDisagreement] = Field(default_factory=list)
    completed_nodes: list[str] = Field(default_factory=list)
    pending_nodes: list[str] = Field(default_factory=list)
    phase_status: dict[str, AgentStatus] = Field(default_factory=dict)
    request_budget: int = Field(ge=0, le=30)
    usage: AnalysisMetrics = Field(default_factory=AnalysisMetrics)
    coverage: WorkflowCoverage
    errors: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    execution_provenance: list[str] = Field(default_factory=list)
    events: list[InvestigationEvent] = Field(default_factory=list)
    started_at: datetime
    updated_at: datetime
    execution_duration_seconds: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def consistent(self):
        if self.document_id != self.analysis.request.document_id:
            raise ValueError("Investigation document identity mismatch")
        if self.document_fingerprint != self.analysis.document_fingerprint:
            raise ValueError("Investigation fingerprint mismatch")
        if len(self.completed_nodes) != len(set(self.completed_nodes)):
            raise ValueError("Duplicate completed nodes")
        if set(self.completed_nodes) & set(self.pending_nodes):
            raise ValueError("Completed and pending nodes conflict")
        return self


class InvestigationResult(InvestigationState):
    """The persisted typed graph snapshot, including partial and failed investigations."""
