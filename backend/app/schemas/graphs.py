"""Offline knowledge graph contracts; reuse source and semantic records verbatim."""

from enum import StrEnum
from typing import Literal

from app.schemas.documents import SourceReference
from app.schemas.intelligence import StrictModel
from pydantic import Field

VERSION = "5.0.0"
RULES_VERSION = "5.0.0"


class NodeType(StrEnum):
    document = "Document"
    section = "Section"
    requirement = "Requirement"
    business_rule = "BusinessRule"
    functional = "FunctionalRequirement"
    non_functional = "NonFunctionalRequirement"
    acceptance = "AcceptanceCriterion"
    api = "APIContract"
    data = "DataDefinition"
    actor = "Actor"
    component = "SystemComponent"
    constraint = "Constraint"
    finding = "DefectFinding"
    evidence = "Evidence"
    question = "ClarificationQuestion"
    recommendation = "Recommendation"


class RelationshipType(StrEnum):
    contains = "CONTAINS"
    depends = "DEPENDS_ON"
    related = "RELATED_TO"
    contradicts = "POTENTIALLY_CONTRADICTS"
    duplicates = "DUPLICATES"
    refines = "REFINES"
    constrains = "CONSTRAINS"
    implemented = "IMPLEMENTED_BY"
    tested = "TESTED_BY"
    references = "REFERENCES"
    affects = "AFFECTS"
    supported = "SUPPORTED_BY"
    finding = "HAS_FINDING"
    clarification = "REQUIRES_CLARIFICATION"
    recommendation = "HAS_RECOMMENDATION"


class RelationshipVerificationStatus(StrEnum):
    explicit = "explicit_source_validated"
    grounded = "source_validated_semantics_unverified"
    candidate = "unverified_candidate"


class RelationshipProvenance(StrictModel):
    method: Literal["document", "gemini", "deterministic", "accepted_finding", "synthetic"]
    rationale: str = Field(min_length=1)
    sources: list[SourceReference] = Field(min_length=1)
    analysis_id: str | None = None
    investigation_id: str | None = None
    finding_id: str | None = None
    uncertainty: list[str] = Field(default_factory=list)


class GraphNode(StrictModel):
    node_id: str = Field(pattern=r"^node_[a-f0-9]{32}$")
    document_id: str
    type: NodeType
    label: str
    text: str = ""
    original_identifier: str | None = None
    classification: str | None = None
    sources: list[SourceReference] = Field(default_factory=list)
    origin: str
    validation_status: str = "source_validated_semantics_unverified"
    analysis_id: str | None = None
    investigation_id: str | None = None
    payload: dict = Field(default_factory=dict)


class GraphEdge(StrictModel):
    edge_id: str = Field(pattern=r"^edge_[a-f0-9]{32}$")
    source: str
    target: str
    type: RelationshipType
    verification: RelationshipVerificationStatus
    provenance: RelationshipProvenance


class GraphMetadata(StrictModel):
    document_id: str
    document_fingerprint: str
    parser_version: str
    mode: Literal["document_only", "validated_analysis", "investigation", "synthetic"]
    schema_version: str = VERSION
    rules_version: str = RULES_VERSION
    graph_version: str
    analysis_id: str | None = None
    investigation_id: str | None = None
    limitations: list[str] = Field(default_factory=list)
    input_provenance: dict = Field(default_factory=dict)


class GraphValidationIssue(StrictModel):
    code: str
    message: str
    item_id: str | None = None


class GraphCoverage(StrictModel):
    denominator: int
    confirmed: list[str]
    candidate: list[str]
    without_observed_links: list[str]
    orphan_acceptance_criteria: list[str]
    unresolved_references: list[GraphValidationIssue]
    confirmed_ratio: float | None
    source_linked_ratio: float | None
    limitations: list[str]


class GraphMetrics(StrictModel):
    total_nodes: int
    total_edges: int
    nodes_by_type: dict[str, int]
    edges_by_type: dict[str, int]
    relationships_by_method: dict[str, int]
    relationships_by_verification: dict[str, int]
    explicit_relationships: int
    inferred_relationships: int
    source_validated_relationships: int
    unverified_candidate_relationships: int
    potential_contradictions: int
    connected_components: int
    isolated_requirements: int
    dependency_cycle_components: int
    traceability_coverage: float | None
    acceptance_linkage_coverage: float | None


class KnowledgeGraph(StrictModel):
    graph_id: str = Field(pattern=r"^graph_[a-f0-9]{32}$")
    metadata: GraphMetadata
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    validation: list[GraphValidationIssue] = Field(default_factory=list)


class GraphQuery(StrictModel):
    node_id: str
    relationship_types: list[RelationshipType] = Field(default_factory=list)
    direction: Literal["incoming", "outgoing", "both"] = "both"
    depth: int = Field(default=2, ge=1, le=20)
    limit: int = Field(default=100, ge=1, le=1000)


class GraphQueryResult(StrictModel):
    node_ids: list[str]
    paths: dict[str, list[str]]
    edge_paths: dict[str, list[str]]
    sources: list[SourceReference]
    explanations: dict[str, str]
    truncated: bool = False
    limitations: list[str] = Field(default_factory=list)


class ImpactAnalysisResult(GraphQueryResult):
    categories: dict[str, str]
    direct_requirements: list[str] = Field(default_factory=list)
    indirect_requirements: list[str] = Field(default_factory=list)
    nodes_by_type: dict[str, list[str]] = Field(default_factory=dict)


class TraceabilityResult(GraphQueryResult):
    pass


class GraphBuildRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    mode: Literal["document_only", "validated_analysis", "investigation"] = "document_only"
    analysis_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    investigation_id: str | None = Field(default=None, pattern=r"^investigation_[a-f0-9]{32}$")
