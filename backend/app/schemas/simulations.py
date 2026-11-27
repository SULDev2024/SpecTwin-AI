"""Versioned simulation contracts reusing the Stage 6 formal language verbatim."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from app.document_processing.common import stable_id
from app.schemas.documents import SourceReference
from app.schemas.formal import FormalExpression, FormalVariable, RuleScope, VerificationRequest
from app.schemas.intelligence import StrictModel
from pydantic import Field, StrictBool, StrictInt, model_validator

VERSION = "7.0.0"
Value = StrictBool | StrictInt | str | None
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$"


class VirtualCustomer(StrictModel):
    customer_id: str = Field(pattern=ID_PATTERN)


class VirtualAccount(StrictModel):
    account_id: str = Field(pattern=ID_PATTERN)
    customer_id: str = Field(pattern=ID_PATTERN)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class VirtualCard(StrictModel):
    card_id: str = Field(pattern=ID_PATTERN)
    account_id: str = Field(pattern=ID_PATTERN)
    customer_id: str = Field(pattern=ID_PATTERN)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    scope: RuleScope


class SimulationVariable(StrictModel):
    definition: FormalVariable
    scope: RuleScope
    value: Value


class TransactionRecord(StrictModel):
    event_id: str
    transaction_id: str
    scope: RuleScope
    amount_minor: StrictInt = Field(ge=0, le=10**30)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    status: Literal[
        "purchase_initiated",
        "purchase_completed",
        "purchase_declined",
        "transaction_processed",
        "refund_processed",
    ]
    occurrence_time: StrictInt = Field(ge=0)
    processing_time: StrictInt = Field(ge=0)
    occurrence_period: str
    processing_period: str


class NotificationRecord(StrictModel):
    event_id: str
    notification_id: str
    scope: RuleScope
    at: StrictInt
    period: str
    rule_ids: list[str]
    source_ids: list[str]


class SimulationState(StrictModel):
    customers: list[VirtualCustomer] = Field(default_factory=list, max_length=1000)
    accounts: list[VirtualAccount] = Field(default_factory=list, max_length=1000)
    cards: list[VirtualCard] = Field(default_factory=list, max_length=1000)
    variables: dict[str, SimulationVariable] = Field(default_factory=dict, max_length=512)
    transactions: list[TransactionRecord] = Field(default_factory=list, max_length=10000)
    notifications: list[NotificationRecord] = Field(default_factory=list, max_length=10000)


class SimulationEventType(StrEnum):
    check = "rule_check"
    update = "state_update"
    purchase_initiated = "purchase_initiated"
    purchase_completed = "purchase_completed"
    purchase_declined = "purchase_declined"
    transaction_processed = "transaction_processed"
    refund = "refund_processed"
    threshold = "threshold_changed"
    notification = "notification_requested"
    period = "calendar_period_changed"
    card_state = "card_state_changed"
    account_state = "account_state_changed"
    duplicate = "duplicate_transaction_received"


class StateUpdate(StrictModel):
    variable: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    value: Value


class EventInput(StrictModel):
    updates: list[StateUpdate] = Field(default_factory=list, max_length=64)
    transaction_id: str | None = Field(default=None, pattern=ID_PATTERN)
    amount_minor: StrictInt | None = Field(default=None, ge=0, le=10**30)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    occurrence_time: StrictInt | None = Field(default=None, ge=0)
    processing_time: StrictInt | None = Field(default=None, ge=0)
    occurrence_period: str | None = Field(default=None, min_length=1, max_length=80)
    processing_period: str | None = Field(default=None, min_length=1, max_length=80)
    threshold_minor: StrictInt | None = Field(default=None, ge=0, le=10**30)
    period: str | None = Field(default=None, min_length=1, max_length=80)


TRANSACTIONS = {
    SimulationEventType.purchase_initiated,
    SimulationEventType.purchase_completed,
    SimulationEventType.purchase_declined,
    SimulationEventType.transaction_processed,
    SimulationEventType.refund,
    SimulationEventType.duplicate,
}


class SimulationEvent(StrictModel):
    type: SimulationEventType
    scope: RuleScope
    input: EventInput = Field(default_factory=EventInput)

    @model_validator(mode="after")
    def event_fields(self):
        supplied = self.input.model_fields_set
        common = (
            {"updates"}
            if self.type
            in {
                SimulationEventType.update,
                SimulationEventType.card_state,
                SimulationEventType.account_state,
            }
            else set()
        )
        if self.type in TRANSACTIONS:
            common = {
                "transaction_id",
                "amount_minor",
                "currency",
                "occurrence_time",
                "processing_time",
                "occurrence_period",
                "processing_period",
            }
            if any(getattr(self.input, k) is None for k in common):
                raise ValueError("Transaction events require explicit money, times and periods")
            if self.input.processing_time < self.input.occurrence_time:
                raise ValueError("Processing cannot precede occurrence")
        elif self.type == SimulationEventType.threshold:
            common = {"threshold_minor", "currency"}
            if self.input.threshold_minor is None or self.input.currency is None:
                raise ValueError("Threshold event requires exact amount/currency")
        elif self.type == SimulationEventType.period:
            common = {"period"}
            if self.input.period is None:
                raise ValueError("Period event requires an explicit new period")
        if any(k not in common and getattr(self.input, k) not in (None, []) for k in supplied):
            raise ValueError("Unsupported fields for event type")
        if (
            self.type
            in {
                SimulationEventType.update,
                SimulationEventType.card_state,
                SimulationEventType.account_state,
            }
            and not self.input.updates
        ):
            raise ValueError("State update event requires typed changes")
        if len({u.variable for u in self.input.updates}) != len(self.input.updates):
            raise ValueError("Duplicate event state update targets")
        return self


class ScheduledEvent(StrictModel):
    event_id: str = Field(pattern=r"^event_[a-f0-9]{32}$")
    at: StrictInt = Field(ge=0, le=10**12)
    priority: StrictInt | None = Field(default=None, ge=-100, le=100)
    event: SimulationEvent


class SimulationAssumption(StrictModel):
    assumption_id: str = Field(pattern=ID_PATTERN)
    text: str = Field(min_length=1, max_length=2000)


class ScenarioProvenance(StrictModel):
    kind: Literal[
        "synthetic", "human_authored", "rule_derived", "seeded_synthetic", "witness_initialized"
    ]
    description: str = Field(min_length=1, max_length=2000)
    author: str | None = Field(default=None, max_length=100)
    bank_approval_claimed: Literal[False] = False


class TransitionAssignment(StrictModel):
    variable: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    expression: FormalExpression


class TransitionMapping(StrictModel):
    rule_id: str = Field(pattern=r"^rule_[a-f0-9]{32}$")
    assignments: list[TransitionAssignment] = Field(min_length=1, max_length=32)
    event_types: list[SimulationEventType] = Field(min_length=1, max_length=16)
    sources: list[SourceReference] = Field(default_factory=list, max_length=20)
    assumption_id: str | None = Field(default=None, pattern=ID_PATTERN)


class BankingPolicy(StrictModel):
    bindings: dict[str, str] = Field(default_factory=dict, max_length=16)
    spending_on_completion: Literal["add", "none"] | None = None
    spending_on_processing: Literal["add", "none"] | None = None
    spending_on_initiation: Literal["none"] | None = None
    spending_on_decline: Literal["add", "none"] | None = None
    refund_accounting: Literal["subtract", "none"] | None = None
    duplicate_handling: Literal["ignore", "process_again", "block"] | None = None
    threshold_notification_count: Literal["reset", "preserve"] | None = None
    period_spending: Literal["reset", "preserve"] | None = None
    period_notification_count: Literal["reset", "preserve"] | None = None
    period_accounting: Literal["processing_period", "occurrence_period"] | None = None
    notification_on: list[SimulationEventType] = Field(default_factory=list, max_length=16)
    notification_count_on_send: Literal["increment", "unchanged"] | None = None
    sources: list[SourceReference] = Field(default_factory=list, max_length=20)
    assumption_id: str | None = Field(default=None, pattern=ID_PATTERN)


class SimulationConfiguration(StrictModel):
    ordering: Literal["unique_times", "declared_order", "explicit_priority"] = "unique_times"
    conflict_policy: Literal["stop", "preserve_continue"] = "stop"
    max_events: int = Field(default=1000, ge=1, le=10000)
    max_virtual_time: int = Field(default=100000, ge=0, le=10**12)
    max_wall_seconds: float = Field(default=10, gt=0, le=30, allow_inf_nan=False)
    max_state_variables: int = Field(default=256, ge=1, le=512)
    max_timeline_bytes: int = Field(default=5_000_000, ge=1000, le=10_000_000)
    max_export_bytes: int = Field(default=10_000_000, ge=1000, le=20_000_000)
    max_numeric_bits: int = Field(default=4096, ge=64, le=8192)
    snapshot_interval: int = Field(default=50, ge=1, le=1000)


class SimulationScenario(StrictModel):
    scenario_id: str | None = Field(default=None, pattern=r"^scenario_[a-f0-9]{32}$")
    label: str = Field(min_length=1, max_length=160)
    engine_version: str = VERSION
    rule_request: VerificationRequest
    verification_id: str | None = Field(default=None, pattern=r"^verification_[a-f0-9]{32}$")
    witness_index: int | None = Field(default=None, ge=0, le=511)
    initial_state: SimulationState
    events: list[ScheduledEvent] = Field(default_factory=list, max_length=10000)
    time_representation: Literal["relative_seconds", "absolute_seconds"] = "relative_seconds"
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    epoch: str | None = Field(default=None, min_length=1, max_length=80)
    seed: StrictInt | None = Field(default=None, ge=0, le=2**32 - 1)
    provenance: ScenarioProvenance
    assumptions: list[SimulationAssumption] = Field(default_factory=list, max_length=64)
    mappings: list[TransitionMapping] = Field(default_factory=list, max_length=128)
    banking_policy: BankingPolicy | None = None
    configuration: SimulationConfiguration = Field(default_factory=SimulationConfiguration)
    supported_behavior: list[str] = Field(default_factory=list, max_length=64)
    unsupported_behavior: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def raw_bound(cls, value):
        return VerificationRequest.bound_raw_tree(value)

    @model_validator(mode="after")
    def identity(self):
        if self.time_representation == "absolute_seconds" and (not self.timezone or not self.epoch):
            raise ValueError("Absolute time requires explicit timezone and epoch")
        if self.scenario_id is None:
            self.scenario_id = stable_id(
                "scenario", self.model_dump(mode="json", exclude={"scenario_id"})
            )
        return self


class SimulationStatus(StrEnum):
    completed = "completed"
    observed_conflicts = "completed_with_observed_conflicts"
    partial = "partial"
    blocked = "blocked_by_unresolved_conflict"
    invalid = "invalid_scenario"
    insufficient = "insufficient_information"
    unsupported = "unsupported_formalization"
    resource = "resource_limit_reached"
    failed = "execution_failed"


class SimulationWarning(StrictModel):
    code: str
    message: str
    event_id: str | None = None
    rule_id: str | None = None


class ProposedTransition(StrictModel):
    variable_key: str
    old_value: Value
    value: Value
    origin: Literal["event_adapter", "rule", "notification_adapter"]
    rule_id: str | None = None
    rationale: str
    source_ids: list[str] = Field(default_factory=list)


class CommittedTransition(StrictModel):
    variable_key: str
    old_value: Value
    value: Value
    origins: list[str]
    rule_ids: list[str]


class RuleEvaluation(StrictModel):
    rule_id: str
    applicable: bool | None
    mode: Literal["executable", "check_only", "permission", "unsupported"]
    consequence_satisfied: bool | None = None
    reason: str


class SimulationConflict(StrictModel):
    conflict_id: str
    event_id: str
    scope: RuleScope
    variable_keys: list[str]
    rule_ids: list[str]
    proposals: list[ProposedTransition]
    evaluation_state: dict[str, Value]
    source_ids: list[str]
    verification_id: str | None
    interpretation: Literal["unresolved_modeled_policy_conflict"] = (
        "unresolved_modeled_policy_conflict"
    )


class SimulationViolation(StrictModel):
    code: str
    message: str
    event_id: str
    rule_id: str | None = None
    proposal: ProposedTransition | None = None
    source_ids: list[str] = Field(default_factory=list)


class TimelineEntry(StrictModel):
    event_id: str
    sequence: int
    virtual_time: int
    scheduled: ScheduledEvent
    state_before_hash: str
    evaluation_state: dict[str, Value]
    evaluations: list[RuleEvaluation]
    proposals: list[ProposedTransition]
    committed: list[CommittedTransition]
    conflicts: list[SimulationConflict]
    violations: list[SimulationViolation]
    warnings: list[SimulationWarning]
    added_transactions: list[TransactionRecord] = Field(default_factory=list)
    added_notifications: list[NotificationRecord] = Field(default_factory=list)
    state_after_hash: str
    source_ids: list[str]
    outcome: str


class StateSnapshot(StrictModel):
    after_sequence: int
    virtual_time: int
    values: dict[str, Value]
    transaction_count: int
    notification_count: int


class SimulationTimeline(StrictModel):
    entries: list[TimelineEntry]
    snapshots: list[StateSnapshot]


class SimulationMetrics(StrictModel):
    wall_seconds: float = 0
    rule_evaluation_seconds: float = 0
    timeline_seconds: float = 0
    virtual_duration: int = 0
    scheduled_events: int = 0
    executed_events: int = 0
    attempted_events: int = 0
    skipped_events: int = 0
    committed_transitions: int = 0
    observed_conflicts: int = 0
    observed_violations: int = 0
    unresolved_transitions: int = 0


class SimulationCoverage(StrictModel):
    total_rules: int
    executable_rules: list[str]
    check_only_rules: list[str]
    unsupported_rules: list[str]
    evaluated_rules: list[str] = Field(default_factory=list)
    activated_rules: list[str] = Field(default_factory=list)
    completed_scenarios: int = 0
    incomplete_scenarios: int = 1
    exhaustive_behavioral_testing: Literal[False] = False
    document_coverage_claimed: Literal[False] = False


class SimulationResult(StrictModel):
    simulation_id: str = Field(pattern=r"^simulation_[a-f0-9]{32}$")
    scenario: SimulationScenario
    input_identity: str
    context_version: dict[str, str] = Field(default_factory=dict)
    engine_version: str = VERSION
    simpy_version: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    replay_of: str | None = None
    status: SimulationStatus
    final_state: SimulationState
    timeline: SimulationTimeline
    metrics: SimulationMetrics
    coverage: SimulationCoverage
    warnings: list[SimulationWarning]
    evidence: dict[str, SourceReference]
    substantive_hash: str
    graph_overlay: dict | None = None
    reachability: Literal[
        "not_assessed",
        "witness_initialized_not_event_sequence_reachable",
        "trigger_observed_during_execution",
    ] = "not_assessed"
    live_requests: Literal[0] = 0
    limitations: list[str] = Field(
        default_factory=lambda: [
            "Modeled execution only; not actual bank production behavior.",
            "Source validity and simulation do not prove natural-language interpretation.",
            "Accounting, event order and clock policies are explicit scenario declarations.",
            "No exhaustive document or behavioral coverage is claimed.",
        ]
    )


class ScenarioComparison(StrictModel):
    comparison_id: str
    original: SimulationResult
    alternative: SimulationResult
    first_divergence: int | None
    state_differences: dict[str, dict]
    comparison_seconds: float
    alternative_approved_by_bank: Literal[False] = False
    rule_activation_differences: dict[str, dict] = Field(default_factory=dict)
    status: Literal["compared", "unsupported_comparison"] = "compared"


class ReplayResult(StrictModel):
    original_simulation_id: str
    replay: SimulationResult
    substantive_match: bool
    replay_seconds: float


class WitnessScenario(StrictModel):
    status: Literal["witness_initialized", "unsupported"]
    scenario: SimulationScenario | None
    warnings: list[SimulationWarning]
    event_sequence_reachability_established: Literal[False] = False


class SimulationComparisonRequest(StrictModel):
    original: SimulationScenario
    alternative: SimulationScenario


class WitnessScenarioRequest(StrictModel):
    verification_id: str = Field(pattern=r"^verification_[a-f0-9]{32}$")
    witness_index: int = Field(default=0, ge=0, le=511)
    supplied_state: SimulationState | None = None


class SimulationSummary(StrictModel):
    simulation_id: str
    scenario_id: str
    status: SimulationStatus
    executed_events: int
    graph_id: str | None


class SimulationValidation(StrictModel):
    status: str
    warnings: list[SimulationWarning]
    simpy_executed: Literal[False] = False


class SimulationReplayRequest(StrictModel):
    expected_engine_version: Literal["7.0.0"] = "7.0.0"
    expected_input_identity: str | None = Field(
        default=None, pattern=r"^simulation_input_[a-f0-9]{32}$"
    )
