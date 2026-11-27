"""One canonical report model shared by every deterministic renderer."""

from datetime import UTC, datetime
from typing import Literal

from app.schemas.corrections import CorrectionWorkspace
from app.schemas.documents import SourceReference
from app.schemas.evidence import EvidencePassport
from app.schemas.formal import VerificationResult
from app.schemas.intelligence import DefectFinding, RequirementQualityAssessment, StrictModel
from app.schemas.simulations import SimulationResult
from pydantic import Field

FORMAT = Literal["pdf", "json", "html", "docx", "md"]


class ReportConfiguration(StrictModel):
    profile: Literal["full_technical", "executive"] = "full_technical"
    synthetic_demo: bool = False
    language: Literal["ru"] = "ru"
    formats: list[FORMAT] = Field(
        default_factory=lambda: ["pdf", "json", "html", "docx", "md"], min_length=1, max_length=5
    )
    max_findings: int = Field(default=500, ge=1, le=1000)
    max_requirements: int = Field(default=1000, ge=1, le=2000)
    max_pages: int = Field(default=500, ge=2, le=1000)
    max_export_bytes: int = Field(default=30_000_000, ge=10000, le=100_000_000)
    max_charts: int = Field(default=3, ge=0, le=3)


class ReportRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    document_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    analysis_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    investigation_id: str | None = Field(default=None, pattern=r"^investigation_[a-f0-9]{32}$")
    graph_id: str | None = Field(default=None, pattern=r"^graph_[a-f0-9]{32}$")
    verification_ids: list[str] = Field(default_factory=list, max_length=10)
    simulation_ids: list[str] = Field(default_factory=list, max_length=10)
    evidence_run_ids: list[str] = Field(default_factory=list, max_length=10)
    correction_ids: list[str] = Field(default_factory=list, max_length=100)
    configuration: ReportConfiguration = Field(default_factory=ReportConfiguration)


class ReportMetadata(StrictModel):
    engine_versions: dict[str, str] = Field(default_factory=dict)
    report_id: str = Field(pattern=r"^report_[a-f0-9]{32}$")
    document_id: str
    document_fingerprint: str
    document_version: str
    analysis_id: str | None
    investigation_id: str | None
    graph_id: str | None
    verification_ids: list[str]
    simulation_ids: list[str]
    passport_ids: list[str]
    correction_ids: list[str]
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    schema_version: Literal["10.1"] = "10.1"
    agent_version: str = "SpecTwin 10.1"
    agent_source_identity: str
    model: str | None
    provenance: list[str]
    analysis_status: str
    synthetic: bool


class ReportDocumentSummary(StrictModel):
    candidate_mapping: list[dict] = Field(default_factory=list)
    filename: str
    format: str
    file_bytes: int
    pages: int | None
    sections: int
    tables: int
    blocks: int
    candidates: int
    semantic_requirements: int
    parsing_warnings: list[str]


class ReportExecutiveSummary(StrictModel):
    requirement_count: int
    assessed_count: int
    potential_findings: int
    supported_findings: int
    rejected_findings: int
    historical_rejections: int
    clarification_count: int
    approved_corrections: int
    applied_corrections: int
    readiness: str


class ReportRequirementAssessment(StrictModel):
    requirement_id: str
    original_identifier: str | None
    original_text: str
    statement: str
    category: str
    sources: list[SourceReference]
    assessment: RequirementQualityAssessment | None
    finding_ids: list[str]


class ReportEvidence(StrictModel):
    reference: SourceReference
    cited_quote: str
    evidence_scope: Literal["source_block", "selected_span"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    semantic_support: str = "not_independently_verified"


class ReportFinding(StrictModel):
    finding: DefectFinding
    evidence: list[ReportEvidence]
    passport_status: str
    correction_statuses: list[str]
    review_status: str = "potential"
    review_note: str = ""
    issue_group_id: str | None = None


class ReportIssueGroup(StrictModel):
    group_id: str
    title: str
    classification: str
    finding_ids: list[str]
    requirement_ids: list[str]
    criteria: list[str]
    sources: list[SourceReference]
    original: str
    problem: str
    consequence: str
    proposed_correction: str
    acceptance_test: str


class ReportGraphSummary(StrictModel):
    graph_id: str
    mode: str
    nodes: int
    edges: int
    requirement_nodes: int
    relationships: dict[str, int]
    potential_contradictions: int
    acceptance_linked_requirements: int
    limitations: list[str]


class ReportFormalVerification(StrictModel):
    result: VerificationResult


class ReportSimulationSummary(StrictModel):
    result: SimulationResult


class ReportEvidencePassport(StrictModel):
    passport: EvidencePassport


class ReportCorrectionSummary(StrictModel):
    workspace: CorrectionWorkspace


class ReportClarification(StrictModel):
    finding_id: str | None
    requirement_ids: list[str]
    question: str
    why: str
    status: str
    sources: list[SourceReference]
    alternatives: list[str] = Field(default_factory=list)


class ReportCoverage(StrictModel):
    nonblank_source_blocks: int | None = None
    blank_source_blocks: int | None = None
    individually_assessed_source_blocks: int | None = None
    unassessed_nonblank_source_blocks: int | None = None
    total_source_blocks: int
    supplied_source_blocks: int
    unassessed_source_blocks: int
    supplied_block_ids: list[str]
    semantic_requirements: int
    individually_assessed: int
    reviewed_section_ids: list[str]
    unassessed_section_ids: list[str]
    consistency_complete: bool
    passport_count: int
    executable_rules: int
    executed_simulations: int
    interpretation: str = (
        "Включение текста в контекст не доказывает полноту семантической проверки."
    )


class ReportLimitation(StrictModel):
    code: str
    message: str
    artifact_id: str | None = None


class ReportMetrics(StrictModel):
    aggregation_seconds: float = 0
    render_seconds: dict[str, float] = Field(default_factory=dict)
    file_bytes: dict[str, int] = Field(default_factory=dict)
    pdf_pages: int | None = None
    current_provider_attempts: Literal[0] = 0
    historical_inference: list[dict] = Field(default_factory=list)
    peak_python_bytes: int | None = None


class ReportSection(StrictModel):
    section_id: str
    title: str
    paragraphs: list[str] = Field(default_factory=list)
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class ReportData(StrictModel):
    configuration: ReportConfiguration | None = None
    metadata: ReportMetadata
    document: ReportDocumentSummary
    summary: ReportExecutiveSummary
    requirements: list[ReportRequirementAssessment]
    findings: list[ReportFinding]
    rejected: list[dict]
    graph: ReportGraphSummary | None
    formal: list[ReportFormalVerification]
    simulations: list[ReportSimulationSummary]
    passports: list[ReportEvidencePassport]
    corrections: list[ReportCorrectionSummary]
    clarifications: list[ReportClarification]
    coverage: ReportCoverage
    limitations: list[ReportLimitation]
    sections: list[ReportSection]
    input_hashes: dict[str, str]
    metrics: ReportMetrics
    redactions: int = 0
    issue_groups: list[ReportIssueGroup] = Field(default_factory=list)
    quality_review: dict = Field(default_factory=dict)


class ReportArtifact(StrictModel):
    format: str
    filename: str
    sha256: str
    bytes: int


class ReportManifest(StrictModel):
    generation_id: str = Field(pattern=r"^generation_[a-f0-9]{32}$")
    report_id: str = Field(pattern=r"^report_[a-f0-9]{32}$")
    input_fingerprint: str
    execution_mode: str
    started_at: datetime
    completed_at: datetime
    completed_stages: list[str]
    partial_stages: list[str]
    failed_stages: list[str]
    skipped_stages: dict[str, str]
    artifact_identifiers: dict[str, list[str]]
    actual_provider_attempts: Literal[0] = 0
    current_report_token_usage: Literal[0] = 0
    output_files: list[ReportArtifact]
    coverage: ReportCoverage
    status: Literal["completed", "partial", "failed"]
    report_status: Literal["generated", "partial_render_failure", "failed"]
    errors: list[str] = Field(default_factory=list)
    metrics: ReportMetrics


class ReportGenerationResult(StrictModel):
    report: ReportData
    manifest: ReportManifest
