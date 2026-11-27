"""Typed offline integration and source-grounded formalization contracts."""

from datetime import UTC, datetime
from typing import Literal

from app.schemas.formal import FormalRule, VerificationRequest
from app.schemas.intelligence import GeminiRequestMetrics, StrictModel
from app.schemas.simulations import SimulationScenario
from pydantic import Field, StrictBool

VERSION = "13a.1"


class UnsupportedFormalization(StrictModel):
    requirement_id: str
    reason: str = Field(min_length=1, max_length=2000)
    uncertainty: list[str] = Field(default_factory=list, max_length=20)


class FormalizationResponse(StrictModel):
    rules: list[FormalRule] = Field(default_factory=list, max_length=64)
    unsupported: list[UnsupportedFormalization] = Field(default_factory=list, max_length=64)
    limitations: list[str] = Field(default_factory=list, max_length=30)


class FormalizationRun(StrictModel):
    formalization_id: str
    version: Literal["13a.1"] = "13a.1"
    document_id: str
    document_fingerprint: str
    analysis_id: str
    input_identity: str
    mode: Literal["cache_only", "fixture"]
    status: str = "pending"
    rules: list[FormalRule] = Field(default_factory=list)
    unsupported: list[UnsupportedFormalization] = Field(default_factory=list)
    eligibility: list[dict] = Field(default_factory=list)
    rejected: list[dict] = Field(default_factory=list)
    metrics: list[GeminiRequestMetrics] = Field(default_factory=list)
    completed_batches: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    live_requests: Literal[0] = 0


class IntegrationRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    mode: Literal["document_only", "cache_only", "existing"] = "document_only"
    authorize_live: StrictBool = False
    max_requests: int = Field(default=0, ge=0, le=0)
    analysis_id: str | None = None
    investigation_id: str | None = None
    formalization: Literal["skip", "cache_only"] = "skip"
    verification: VerificationRequest | None = None
    scenario: SimulationScenario | None = None
    semantic_review: Literal["skip", "cache_only"] = "skip"
    graph_id: str | None = Field(default=None, pattern=r"^graph_[a-f0-9]{32}$")
    evidence_run_ids: list[str] = Field(default_factory=list, max_length=10)
    correction_ids: list[str] = Field(default_factory=list, max_length=100)
    prepare_corrections: bool = True
    formats: list[Literal["pdf", "json", "html", "docx", "md"]] = Field(
        default_factory=lambda: ["pdf", "json", "html", "docx", "md"], min_length=1, max_length=5
    )
    resume_id: str | None = Field(default=None, pattern=r"^execution_[a-f0-9]{32}$")


class ExecutionPhase(StrictModel):
    name: str
    status: Literal[
        "pending",
        "running",
        "completed",
        "partial",
        "failed",
        "skipped",
        "blocked",
        "unsupported",
        "not_applicable",
        "cache_reused",
        "human_clarification_required",
    ] = "pending"
    artifact_ids: list[str] = Field(default_factory=list)
    seconds: float = 0
    code: str | None = None
    limitations: list[str] = Field(default_factory=list)


class IntegrationRun(StrictModel):
    execution_id: str
    version: Literal["13a.1"] = "13a.1"
    request: IntegrationRequest
    input_identity: str
    document_fingerprint: str
    provenance: Literal["offline", "synthetic_fixture"] = "offline"
    status: str = "running"
    phases: list[ExecutionPhase]
    artifacts: dict[str, list[str]] = Field(default_factory=dict)
    attempts: int = 1
    coverage: dict = Field(default_factory=dict)
    errors: list[dict] = Field(default_factory=list)
    total_seconds: float = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    live_requests: Literal[0] = 0
    semantic_completeness_claimed: Literal[False] = False
