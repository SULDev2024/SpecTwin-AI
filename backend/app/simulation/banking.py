"""Conservative event adapters; all accounting/reset/idempotency choices are explicit."""

from dataclasses import dataclass, field

from app.document_processing.common import stable_id
from app.schemas.formal import VariableType as T
from app.schemas.simulations import (
    TRANSACTIONS,
    NotificationRecord,
    ProposedTransition,
    TransactionRecord,
)
from app.schemas.simulations import (
    SimulationEventType as E,
)
from app.simulation.evaluator import MissingValue, UnsupportedBehavior, decode, key


@dataclass
class Adapted:
    proposals: list = field(default_factory=list)
    transactions: list = field(default_factory=list)
    notifications: list = field(default_factory=list)
    skip_rules: bool = False
    outcome: str = "processed"


def proposal(state, scope, name, value, origin, rationale, source_ids=(), rule_id=None):
    variable_key = key(scope, name)
    if variable_key not in state.variables:
        raise UnsupportedBehavior("Event or action targets an undeclared scoped variable")
    return ProposedTransition(
        variable_key=variable_key,
        old_value=state.variables[variable_key].value,
        value=value,
        origin=origin,
        rationale=rationale,
        source_ids=list(source_ids),
        rule_id=rule_id,
    )


def binding(state, scope, policy, role, kind=None):
    name = policy.bindings.get(role)
    if name is None or key(scope, name) not in state.variables:
        raise UnsupportedBehavior("Banking behavior requires an explicit state binding: " + role)
    variable = state.variables[key(scope, name)]
    if kind is not None and variable.definition.unit.kind != kind:
        raise UnsupportedBehavior("Banking binding has incompatible units: " + role)
    if kind == "money_minor" and variable.definition.unit.currency != scope.currency:
        raise UnsupportedBehavior("Banking binding currency mismatch")
    return name, decode(variable.definition, variable.value)


def adapt(scheduled, state, policy):
    event, payload = scheduled.event, scheduled.event.input
    scope, type = event.scope, event.type
    result = Adapted()
    if type in {E.check, E.update, E.card_state, E.account_state}:
        for update in payload.updates:
            result.proposals.append(
                proposal(
                    state,
                    scope,
                    update.variable,
                    update.value,
                    "event_adapter",
                    "Explicit typed event state update",
                )
            )
        return result
    if policy is None:
        raise UnsupportedBehavior("Banking event has no explicit adapter policy")
    sources = [r.source_id for r in policy.sources]
    rationale = "Explicit banking policy: " + (policy.assumption_id or "source_supported")

    def update(role, value, kind=None):
        name, _ = binding(state, scope, policy, role, kind)
        result.proposals.append(
            proposal(state, scope, name, value, "event_adapter", rationale, sources)
        )

    if type in TRANSACTIONS:
        for role in ("occurrence_time", "processing_time"):
            if role in policy.bindings:
                update(role, getattr(payload, role), "seconds")
        _, period = binding(state, scope, policy, "period", "period")
        period_variable = state.variables[key(scope, policy.bindings["period"])].definition
        if payload.occurrence_period not in period_variable.domain.values or (
            payload.processing_period not in period_variable.domain.values
        ):
            raise UnsupportedBehavior(
                "Transaction period is not in the explicitly modeled calendar"
            )
        if payload.processing_period != period:
            raise UnsupportedBehavior("Processing period does not match current modeled period")
        status = type.value
        existing = [
            t
            for t in state.transactions
            if t.scope == scope and t.transaction_id == payload.transaction_id
        ]
        if type == E.duplicate:
            if not existing or len({t.status for t in existing}) != 1:
                raise UnsupportedBehavior(
                    "Duplicate needs one unambiguous original lifecycle stage"
                )
            status = existing[-1].status
        same = [t for t in existing if t.status == status]
        if same:
            if any(
                (t.amount_minor, t.currency, t.occurrence_time, t.occurrence_period)
                != (
                    payload.amount_minor,
                    payload.currency,
                    payload.occurrence_time,
                    payload.occurrence_period,
                )
                for t in same
            ):
                raise ValueError("Duplicate payload differs from original transaction")
            if policy.duplicate_handling is None:
                raise UnsupportedBehavior("Duplicate accounting policy is unspecified")
            if policy.duplicate_handling == "block":
                raise UnsupportedBehavior("Duplicate is blocked by the declared scenario policy")
            if policy.duplicate_handling == "ignore":
                result.skip_rules, result.outcome = True, "duplicate_ignored"
                return result
        if policy.period_accounting is None:
            raise UnsupportedBehavior(
                "Occurrence versus processing period accounting is unspecified"
            )
        selected_period = (
            payload.processing_period
            if policy.period_accounting == ("processing_period")
            else payload.occurrence_period
        )
        action = None
        if status == E.purchase_completed.value:
            action = policy.spending_on_completion
        elif status == E.transaction_processed.value:
            action = policy.spending_on_processing
        elif status == E.purchase_declined.value:
            action = policy.spending_on_decline
        elif status == E.refund.value:
            action = policy.refund_accounting
        elif status == E.purchase_initiated.value:
            action = policy.spending_on_initiation
        if action is None:
            raise UnsupportedBehavior("Accounting behavior is unspecified for this event family")
        if action in {"add", "subtract"} and selected_period == period:
            _, spent = binding(state, scope, policy, "spending", "money_minor")
            value = (
                spent + payload.amount_minor if action == "add" else spent - payload.amount_minor
            )
            update("spending", value, "money_minor")
        if selected_period != period:
            result.outcome = "other_period_not_aggregated"
        result.transactions.append(
            TransactionRecord(
                event_id=scheduled.event_id,
                transaction_id=payload.transaction_id,
                scope=scope,
                amount_minor=payload.amount_minor,
                currency=payload.currency,
                status=status,
                occurrence_time=payload.occurrence_time,
                processing_time=payload.processing_time,
                occurrence_period=payload.occurrence_period,
                processing_period=payload.processing_period,
            )
        )
    elif type == E.threshold:
        if policy.threshold_notification_count is None:
            raise UnsupportedBehavior("Threshold-change notification reset policy is unspecified")
        update("threshold", payload.threshold_minor, "money_minor")
        if policy.threshold_notification_count == "reset":
            update("notification_count", 0, "count")
    elif type == E.period:
        if policy.period_spending is None or policy.period_notification_count is None:
            raise UnsupportedBehavior("Period-change reset semantics are unspecified")
        update("period", payload.period, "period")
        if policy.period_spending == "reset":
            update("spending", 0, "money_minor")
        if policy.period_notification_count == "reset":
            update("notification_count", 0, "count")
    elif type != E.notification:
        raise UnsupportedBehavior("Unsupported banking event")
    return result


def notification_effects(scheduled, read_state, decision_proposals, policy):
    result = Adapted()
    if policy is None or scheduled.event.type not in policy.notification_on:
        return result
    scope = scheduled.event.scope
    name = policy.bindings.get("send")
    if not name or key(scope, name) not in read_state.variables:
        raise UnsupportedBehavior("Notification decision binding is missing")
    definition = read_state.variables[key(scope, name)].definition
    if definition.type != T.boolean:
        raise ValueError("Notification decision must be Boolean")
    decisions = [
        p for p in decision_proposals if p.variable_key == key(scope, name) and p.origin == "rule"
    ]
    if not decisions:
        raise MissingValue("No applicable rule defines this event's notification decision")
    if not any(p.value is True for p in decisions):
        return result
    if policy.notification_count_on_send is None:
        raise UnsupportedBehavior("Notification counter effect is unspecified")
    if policy.notification_count_on_send == "increment":
        counter, current = binding(read_state, scope, policy, "notification_count", "count")
        result.proposals.append(
            proposal(
                read_state,
                scope,
                counter,
                current + 1,
                "notification_adapter",
                "Explicit notification counting policy",
                [r.source_id for r in policy.sources],
            )
        )
    result.notifications.append(
        NotificationRecord(
            event_id=scheduled.event_id,
            notification_id=stable_id("notification", scheduled.event_id, scope.model_dump()),
            scope=scope,
            at=scheduled.at,
            period=binding(read_state, scope, policy, "period", "period")[1],
            rule_ids=sorted({p.rule_id for p in decisions if p.rule_id}),
            source_ids=sorted({s for p in decisions for s in p.source_ids}),
        )
    )
    return result
