"""Versioned restricted AST and qualified solver results. No executable source strings."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from app.document_processing.common import stable_id
from app.schemas.documents import SourceReference
from app.schemas.intelligence import StrictModel
from pydantic import Field, StrictBool, StrictInt, model_validator

LANGUAGE_VERSION = "6.0.0"
FORMALIZATION_VERSION = "6.0.0"


class VariableType(StrEnum):
    boolean = "boolean"
    integer = "integer"
    rational = "rational"
    enumeration = "enum"


class FormalUnit(StrictModel):
    kind: Literal["dimensionless", "count", "money_minor", "money_major", "seconds", "period"] = (
        "dimensionless"
    )
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    temporal_basis: Literal["elapsed", "occurrence", "processing"] | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    convention: str | None = Field(default=None, min_length=1, max_length=100)
    enumeration: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")

    @model_validator(mode="after")
    def coherent(self):
        money = self.kind in {"money_minor", "money_major"}
        if money != (self.currency is not None):
            raise ValueError("Currency required only for monetary units")
        if self.kind == "seconds":
            if self.temporal_basis is None:
                raise ValueError("Time basis required")
            if self.temporal_basis != "elapsed" and (not self.timezone or not self.convention):
                raise ValueError("Absolute time requires timezone and epoch convention")
        elif self.temporal_basis is not None:
            raise ValueError("Time basis only allowed for seconds")
        if self.kind == "period" and (
            not self.timezone or not self.convention or not self.enumeration
        ):
            raise ValueError("Period requires timezone, calendar convention and enumeration")
        if self.kind not in {"seconds", "period"} and (self.timezone or self.convention):
            raise ValueError("Unexpected calendar metadata")
        return self


class VariableDomain(StrictModel):
    minimum: str | None = Field(default=None, max_length=80)
    maximum: str | None = Field(default=None, max_length=80)
    values: list[str] = Field(default_factory=list, max_length=64)
    assumption: str | None = Field(default=None, min_length=1, max_length=500)


class FormalVariable(StrictModel):
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    type: VariableType
    unit: FormalUnit = Field(default_factory=FormalUnit)
    domain: VariableDomain = Field(default_factory=VariableDomain)
    role: Literal["input", "outcome"] = "outcome"
    description: str = Field(default="", max_length=500)


class Operator(StrEnum):
    var = "var"
    const = "const"
    eq = "eq"
    ne = "ne"
    lt = "lt"
    le = "le"
    gt = "gt"
    ge = "ge"
    and_ = "and"
    or_ = "or"
    not_ = "not"
    implies = "implies"
    ite = "ite"
    add = "add"
    sub = "sub"
    mul = "mul"
    div = "div"


class FormalExpression(StrictModel):
    op: Operator
    args: list["FormalExpression"] = Field(default_factory=list, max_length=16)
    name: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    value: StrictBool | StrictInt | str | None = None
    value_type: VariableType | None = None
    unit: FormalUnit | None = None
    assumption: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def shape(self):
        if self.op == Operator.var:
            if not self.name or self.args or self.value is not None or self.value_type or self.unit:
                raise ValueError("Variable expression must contain only name")
        elif self.op == Operator.const:
            if self.value is None or self.value_type is None or self.args or self.name:
                raise ValueError("Constant requires type/value and no operands")
            if isinstance(self.value, str) and len(self.value) > 80:
                raise ValueError("Constant too long")
        else:
            expected = 1 if self.op == Operator.not_ else 3 if self.op == Operator.ite else 2
            if self.op in {Operator.and_, Operator.or_}:
                if not 2 <= len(self.args) <= 16:
                    raise ValueError("Logical group requires 2..16 operands")
            elif len(self.args) != expected:
                raise ValueError("Invalid operator arity")
            if (
                self.name
                or self.value is not None
                or self.value_type
                or self.unit
                or self.assumption
                or self.assumption
            ):
                raise ValueError("Unexpected operator fields")
        return self


class FormalCondition(StrictModel):
    expression: FormalExpression


class RuleScope(StrictModel):
    kind: Literal["global", "entity", "ambiguous"]
    customer: str | None = Field(default=None, max_length=100)
    card: str | None = Field(default=None, max_length=100)
    account: str | None = Field(default=None, max_length=100)
    transaction: str | None = Field(default=None, max_length=100)
    calendar_period: str | None = Field(default=None, max_length=100)
    transaction_type: str | None = Field(default=None, max_length=100)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    component: str | None = Field(default=None, max_length=100)
    operational_state: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def explicit_scope(self):
        entities = [v for k, v in self.model_dump().items() if k != "kind" and v is not None]
        if self.kind == "entity" and not entities:
            raise ValueError("Entity scope requires explicit dimensions")
        if self.kind == "global" and entities:
            raise ValueError("Global scope cannot carry entity dimensions")
        return self


class FormalConstraint(StrictModel):
    expression: FormalExpression
    constraint_id: str = Field(default="consequence", pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    scope: RuleScope | None = None
    sources: list[SourceReference] = Field(default_factory=list, max_length=20)
    assumptions: list[str] = Field(default_factory=list, max_length=20)


class RuleException(StrictModel):
    condition: FormalCondition
    documented: StrictBool = False
    rationale: str = Field(min_length=1, max_length=1000)
    sources: list[SourceReference] = Field(min_length=1, max_length=20)


class RulePrecedence(StrictModel):
    higher_rule_id: str = Field(pattern=r"^rule_[a-f0-9]{32}$")
    documented: StrictBool = False
    rationale: str = Field(min_length=1, max_length=1000)
    sources: list[SourceReference] = Field(min_length=1, max_length=20)


class FormalizationStatus(StrEnum):
    structurally_valid = "structurally_valid"
    source_grounded = "source_grounded"
    human_reviewed = "human_reviewed"
    assumption_dependent = "assumption_dependent"
    ambiguous = "ambiguous"
    unsupported = "unsupported"
    rejected = "rejected"


class FormalizationProvenance(StrictModel):
    method: Literal["structured", "deterministic", "human", "synthetic", "gemini_candidate"]
    human_reviewed: StrictBool = False
    reviewer: str | None = Field(default=None, min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def review(self):
        if self.human_reviewed and not self.reviewer:
            raise ValueError("Human review declaration requires reviewer attribution")
        return self


class FormalRule(StrictModel):
    rule_id: str | None = Field(default=None, pattern=r"^rule_[a-f0-9]{32}$")
    requirement_id: str = Field(min_length=1, max_length=100)
    original_identifier: str | None = Field(default=None, max_length=100)
    original_statement: str = Field(min_length=1, max_length=20000)
    sources: list[SourceReference] = Field(min_length=1, max_length=20)
    variables: list[FormalVariable] = Field(max_length=128)
    condition: FormalCondition
    consequence: FormalConstraint
    scope: RuleScope
    modality: Literal["mandatory", "permitted"] = "mandatory"
    provenance: FormalizationProvenance
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    uncertainty: list[str] = Field(default_factory=list, max_length=20)
    exceptions: list[RuleException] = Field(default_factory=list, max_length=10)
    precedence: list[RulePrecedence] = Field(default_factory=list, max_length=10)
    status: FormalizationStatus = FormalizationStatus.structurally_valid

    @model_validator(mode="after")
    def identity(self):
        if self.rule_id is None:
            self.rule_id = stable_id("rule", self.model_dump(mode="json", exclude={"rule_id"}))
        return self


class FormalizationIssue(StrictModel):
    code: str
    message: str
    rule_id: str | None = None
    requirement_id: str | None = None
    severity: Literal["error", "limitation", "clarification"] = "error"


class SolverConfiguration(StrictModel):
    timeout_ms: int = Field(default=1000, ge=1, le=5000)
    total_timeout_ms: int = Field(default=10000, ge=1, le=30000)
    resource_limit: int = Field(default=200000, ge=1, le=2000000)
    max_queries: int = Field(default=128, ge=1, le=512)
    max_expression_depth: int = Field(default=24, ge=1, le=32)
    max_expression_nodes: int = Field(default=10000, ge=1, le=20000)
    max_variables: int = Field(default=256, ge=1, le=512)
    max_rules: int = Field(default=64, ge=1, le=128)
    max_constraints: int = Field(default=2048, ge=1, le=4096)
    minimize_core_checks: int = Field(default=8, ge=0, le=32)


class VerificationRequest(StrictModel):
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    document_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    language_version: str = LANGUAGE_VERSION
    formalization_version: str = FORMALIZATION_VERSION
    graph_id: str | None = Field(default=None, pattern=r"^graph_[a-f0-9]{32}$")
    analysis_id: str | None = Field(default=None, pattern=r"^analysis_[a-f0-9]{32}$")
    investigation_id: str | None = Field(default=None, pattern=r"^investigation_[a-f0-9]{32}$")
    rules: list[FormalRule] = Field(default_factory=list, max_length=128)
    initial_constraints: list[FormalConstraint] = Field(default_factory=list, max_length=64)
    candidate_rule_sets: list[list[str]] = Field(default_factory=list, max_length=32)
    unsupported_requirement_ids: list[str] = Field(default_factory=list, max_length=1000)
    policy: Literal["grounded_candidates", "human_reviewed_only"] = "grounded_candidates"
    allow_assumptions: StrictBool = False
    additional_checks: StrictBool = False
    configuration: SolverConfiguration = Field(default_factory=SolverConfiguration)

    @model_validator(mode="before")
    @classmethod
    def bound_raw_tree(cls, value):
        stack, containers = [(value, 0)], 0
        while stack:
            item, depth = stack.pop()
            if isinstance(item, (dict, list)):
                containers += 1
                if depth > 80 or containers > 100000:
                    raise ValueError("Structured input exceeds complexity limits")
                stack.extend(
                    (v, depth + 1) for v in (item.values() if isinstance(item, dict) else item)
                )
        return value


class SolverStatus(StrEnum):
    sat = "sat"
    unsat = "unsat"
    unknown = "unknown"
    timeout = "timeout"
    not_run = "not_run"


class AssignedValue(StrictModel):
    name: str
    scope: RuleScope
    type: VariableType
    value: StrictBool | StrictInt | str
    unit: FormalUnit
    model_completion: Literal[False] = False


class SatisfyingAssignment(StrictModel):
    values: dict[str, AssignedValue]
    unassigned: list[str]
    applicable_rule_ids: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    interpretation: str = (
        "One modeled state; not correctness of every state or source interpretation."
    )


class UnsatisfiableCore(StrictModel):
    original_tracked_ids: list[str]
    tracked_ids: list[str]
    rule_ids: list[str]
    requirement_ids: list[str]
    domain_constraints: list[str]
    initial_constraints: list[str]
    trigger_constraints: list[str] = Field(default_factory=list)
    sources: list[SourceReference]
    subset_minimal: bool = False
    minimum_cardinality_claimed: Literal[False] = False


class ConflictWitness(StrictModel):
    rule_ids: list[str]
    triggering_state: SatisfyingAssignment
    reachability_status: Literal["sat"] = "sat"
    consequence_status: Literal["unsat"] = "unsat"
    core: UnsatisfiableCore
    scope: RuleScope
    qualification: str


class FormalCheck(StrictModel):
    operation: str
    rule_ids: list[str]
    status: SolverStatus
    interpretation: str
    reason_unknown: str | None = None


class VerificationMetrics(StrictModel):
    variable_count: int = 0
    constraint_count: int = 0
    compilation_seconds: float = 0
    solver_seconds: float = 0
    core_extraction_seconds: float = 0
    witness_seconds: float = 0
    elapsed_seconds: float = 0
    solver_queries: int = 0
    query_budget_exhausted: bool = False


class VerificationCoverage(StrictModel):
    available_requirement_ids: list[str]
    formalized_requirement_ids: list[str]
    unsupported_requirement_ids: list[str]
    skipped_rule_ids: list[str]
    total_submitted_rules: int
    executed_rules: int
    exhaustive_semantic_verification: Literal[False] = False
    conflict_search_complete: bool = False


class VerificationOverlay(StrictModel):
    overlay_id: str
    graph_id: str
    verification_id: str
    version: Literal["6.0.0"] = "6.0.0"
    associations: list[dict]
    preserves_original_findings: Literal[True] = True
    semantic_correctness: Literal["not_independently_verified"] = "not_independently_verified"


class VerificationResult(StrictModel):
    verification_id: str = Field(pattern=r"^verification_[a-f0-9]{32}$")
    input_identity: str = Field(pattern=r"^formal_input_[a-f0-9]{32}$")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    request: VerificationRequest
    document_fingerprint: str
    parser_version: str
    solver_version: str
    solver_status: SolverStatus
    formal_status: str
    formalization_qualification: Literal[
        "source_grounded_candidate",
        "human_reviewed",
        "assumption_dependent",
        "mixed_or_incomplete",
        "invalid",
    ] = "invalid"
    rule_statuses: dict[str, FormalizationStatus]
    rules: list[FormalRule]
    issues: list[FormalizationIssue]
    reason_unknown: str | None = None
    core: UnsatisfiableCore | None = None
    assignment: SatisfyingAssignment | None = None
    conflicts: list[ConflictWitness] = Field(default_factory=list)
    checks: list[FormalCheck] = Field(default_factory=list)
    coverage: VerificationCoverage
    metrics: VerificationMetrics
    overlay: VerificationOverlay | None = None
    assumptions: list[str] = Field(default_factory=list)
    limitations: list[str]
    execution_provenance: Literal["offline_z3"] = "offline_z3"
    live_requests: Literal[0] = 0


class FormalizationValidation(StrictModel):
    admitted_rule_ids: list[str]
    rule_statuses: dict[str, FormalizationStatus]
    issues: list[FormalizationIssue]
    solver_executed: Literal[False] = False


class VerificationSummary(StrictModel):
    verification_id: str
    input_identity: str
    document_id: str
    graph_id: str | None
    solver_status: SolverStatus
    formal_status: str
