"""Generic synthetic banking scenarios; policies are explicit modeled assumptions."""

from app.document_processing.common import stable_id
from app.document_processing.engine import parse_document
from app.schemas.formal import (
    FormalCondition,
    FormalConstraint,
    FormalizationProvenance,
    FormalRule,
    FormalUnit,
    FormalVariable,
    RuleException,
    RuleScope,
    VariableDomain,
    VerificationRequest,
)
from app.schemas.simulations import (
    BankingPolicy,
    EventInput,
    ScenarioProvenance,
    ScheduledEvent,
    SimulationAssumption,
    SimulationEvent,
    SimulationScenario,
    SimulationState,
    SimulationVariable,
    VirtualAccount,
    VirtualCard,
    VirtualCustomer,
)
from app.schemas.simulations import (
    SimulationEventType as E,
)
from app.simulation.evaluator import key
from app.verification.fixtures import constant, expression, var

CASES = (
    "threshold",
    "conflicting_notifications",
    "exception",
    "threshold_modification",
    "refund",
    "declined",
    "duplicate",
    "multiple_customers",
    "multiple_cards",
    "period",
    "delay",
    "money_boundary",
    "exclusive",
    "invalid_initial",
    "unsupported",
    "conflicting_updates",
    "missing_precedence",
)


def scheduled(type, scope, at, index, **data):
    event = SimulationEvent(type=type, scope=scope, input=EventInput(**data))
    return ScheduledEvent(
        event_id=stable_id("event", index, at, event.model_dump(mode="json")), at=at, event=event
    )


def reconfigure(scenario, **updates):
    data = scenario.model_dump(mode="python", exclude={"scenario_id"})
    data.update(updates)
    return SimulationScenario.model_validate(data)


def build(case="threshold", *, customers=1, cards_per_customer=1, event_count=None):
    if case not in CASES and case != "generated":
        raise ValueError("Unknown synthetic simulation fixture")
    if case == "multiple_customers":
        customers = 2
    if case == "multiple_cards":
        cards_per_customer = 2
    text = (
        "# SYNTHETIC simulation policy\n\n"
        "REQ-1: For an active card, when spending reaches the threshold and count is below 1, "
        "send true; otherwise send false. Currency KZT; count domain starts at 0; values 0, 1, 2. "
        "An explicit exception flag permits another notification. Card states active blocked.\n\n"
        "REQ-2: When the condition is false send false; a conflicting alternative forbids send "
        "when count is at least 1. Currency KZT; count domain starts at 0; values 0, 1, 2. "
        "An explicit exception flag permits another notification. Card states active blocked.\n"
    )
    parsed = parse_document(text.encode(), "synthetic-simulation.md")
    money = FormalUnit(kind="money_minor", currency="KZT")
    count_unit = FormalUnit(kind="count")
    card_unit = FormalUnit(enumeration="card_status")
    period_unit = FormalUnit(
        kind="period",
        enumeration="modeled_period",
        timezone="UTC",
        convention="explicit_scenario_period",
    )
    rules, variables, clients, accounts, cards = [], {}, [], [], []
    conflict = case in {"conflicting_notifications", "exception", "missing_precedence"}
    for customer in range(customers):
        customer_id = f"customer_{customer}"
        account_id = f"account_{customer}"
        clients.append(VirtualCustomer(customer_id=customer_id))
        accounts.append(
            VirtualAccount(account_id=account_id, customer_id=customer_id, currency="KZT")
        )
        for card_index in range(cards_per_customer):
            card_id = f"card_{customer}_{card_index}"
            scope = RuleScope(
                kind="entity",
                customer=customer_id,
                account=account_id,
                card=card_id,
                currency="KZT",
            )
            cards.append(
                VirtualCard(
                    card_id=card_id,
                    account_id=account_id,
                    customer_id=customer_id,
                    currency="KZT",
                    scope=scope,
                )
            )
            definitions = [
                FormalVariable(
                    name="spent",
                    type="integer",
                    unit=money,
                    role="input",
                    domain=VariableDomain(minimum="0"),
                ),
                FormalVariable(
                    name="threshold",
                    type="integer",
                    unit=money,
                    role="input",
                    domain=VariableDomain(minimum="0"),
                ),
                FormalVariable(
                    name="count",
                    type="integer",
                    unit=count_unit,
                    role="input",
                    domain=VariableDomain(minimum="0"),
                ),
                FormalVariable(name="send", type="boolean"),
                FormalVariable(
                    name="card_status",
                    type="enum",
                    unit=card_unit,
                    role="input",
                    domain=VariableDomain(values=["active", "blocked"]),
                ),
            ]
            if case == "exception":
                definitions.append(
                    FormalVariable(name="exception_allowed", type="boolean", role="input")
                )
            eligible = expression(
                "and",
                expression("ge", var("spent"), var("threshold")),
                expression(
                    "eq", var("card_status"), constant("active", type="enum", unit=card_unit)
                ),
            )
            guard = (
                eligible
                if conflict
                else expression(
                    "and", eligible, expression("lt", var("count"), constant(1, unit=count_unit))
                )
            )
            conditions = [
                guard,
                expression("ge", var("count"), constant(1, unit=count_unit))
                if conflict
                else expression("not", guard),
            ]
            for i, candidate in enumerate(parsed.content.requirements):
                rule = FormalRule(
                    requirement_id=candidate.candidate_id,
                    original_identifier=candidate.explicit_id,
                    original_statement=candidate.original_text,
                    sources=candidate.sources,
                    variables=definitions,
                    condition=FormalCondition(expression=conditions[i]),
                    scope=scope,
                    consequence=FormalConstraint(
                        expression=expression("eq", var("send"), constant(i == 0))
                    ),
                    provenance=FormalizationProvenance(
                        method="synthetic",
                        description="Hand-authored SYNTHETIC model, not extracted bank policy.",
                    ),
                )
                if case == "exception" and i == 1:
                    rule.exceptions = [
                        RuleException(
                            documented=True,
                            condition=FormalCondition(expression=var("exception_allowed")),
                            sources=candidate.sources,
                            rationale="Explicit synthetic exception to the notification cap.",
                        )
                    ]
                rules.append(rule)
            initial = {
                "spent": 0,
                "threshold": 100,
                "count": 0,
                "send": None,
                "card_status": "active",
                "exception_allowed": True,
            }
            for definition in definitions:
                variables[key(scope, definition.name)] = SimulationVariable(
                    definition=definition, scope=scope, value=initial[definition.name]
                )
            definition = FormalVariable(
                name="period",
                type="enum",
                unit=period_unit,
                role="input",
                domain=VariableDomain(values=["P1", "P2"]),
            )
            variables[key(scope, "period")] = SimulationVariable(
                definition=definition, scope=scope, value="P1"
            )
    request = VerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        rules=rules,
    )
    request.configuration.max_rules = 128
    request.configuration.max_variables = 512
    policy = BankingPolicy(
        bindings={
            "spending": "spent",
            "threshold": "threshold",
            "notification_count": "count",
            "send": "send",
            "period": "period",
            "card_state": "card_status",
        },
        spending_on_completion="add",
        spending_on_processing="add",
        spending_on_initiation="none",
        spending_on_decline="none",
        refund_accounting="subtract",
        duplicate_handling="ignore",
        threshold_notification_count="reset",
        period_spending="reset",
        period_notification_count="reset",
        period_accounting="processing_period",
        notification_count_on_send="increment",
        notification_on=[E.purchase_completed, E.transaction_processed, E.notification],
        assumption_id="adapter",
    )
    events = []

    def transaction(
        scope,
        at,
        amount,
        type=E.purchase_completed,
        tx=None,
        occurrence=None,
        occurrence_period="P1",
        processing_period="P1",
    ):
        events.append(
            scheduled(
                type,
                scope,
                at,
                len(events),
                transaction_id=tx or f"tx_{len(events)}",
                amount_minor=amount,
                currency="KZT",
                occurrence_time=at if occurrence is None else occurrence,
                processing_time=at,
                occurrence_period=occurrence_period,
                processing_period=processing_period,
            )
        )

    scope = cards[0].scope
    if case == "generated":
        for i in range(event_count or 10):
            card = cards[i % len(cards)]
            amount = variables[key(card.scope, "threshold")].value if i < len(cards) else 1
            transaction(card.scope, i + 1, amount)
    elif case in {"multiple_customers", "multiple_cards"}:
        for i, card in enumerate(cards):
            transaction(card.scope, i + 1, 100 if i == 0 else 99)
    elif case == "period":
        transaction(scope, 1, 100)
        events.append(scheduled(E.period, scope, 2, 1, period="P2"))
        transaction(scope, 3, 100, occurrence_period="P2", processing_period="P2")
    elif case == "delay":
        events.append(scheduled(E.period, scope, 2, 0, period="P2"))
        transaction(
            scope,
            10,
            100,
            type=E.transaction_processed,
            occurrence=1,
            occurrence_period="P1",
            processing_period="P2",
        )
    elif case == "threshold_modification":
        transaction(scope, 1, 100)
        events.append(scheduled(E.threshold, scope, 2, 1, threshold_minor=50, currency="KZT"))
        events.append(scheduled(E.notification, scope, 3, 2))
    elif case == "refund":
        transaction(scope, 1, 100)
        transaction(scope, 2, 40, type=E.refund)
    elif case == "declined":
        transaction(scope, 1, 100, type=E.purchase_declined)
        transaction(scope, 2, 100)
    elif case == "duplicate":
        transaction(scope, 1, 100, tx="tx_original")
        transaction(scope, 2, 100, type=E.duplicate, tx="tx_original", occurrence=1)
    else:
        transaction(scope, 1, 100 if case != "money_boundary" else 99)
        transaction(scope, 2, 1)
    if case == "invalid_initial":
        variables[key(scope, "spent")].value = -1
    if case == "unsupported":
        for rule in request.rules:
            from app.schemas.formal import FormalizationStatus

            rule.status = FormalizationStatus.unsupported
    if case == "conflicting_updates":
        # Opposing explicit Boolean assignments already share the existing language and state.
        request.rules[1].condition = FormalCondition(
            expression=request.rules[0].condition.expression
        )
    scenario = SimulationScenario(
        label="SYNTHETIC " + case,
        rule_request=request,
        initial_state=SimulationState(
            customers=clients, accounts=accounts, cards=cards, variables=variables
        ),
        events=events,
        timezone="UTC",
        provenance=ScenarioProvenance(
            kind="synthetic",
            description="Synthetic scenario; no bank behavior or model accuracy claim.",
        ),
        assumptions=[
            SimulationAssumption(
                assumption_id="adapter",
                text="Synthetic choices: spending uses the declared processing period; "
                "refunds, declines, duplicates, resets and counters follow the supplied policy. "
                "These are scenario assumptions, not universal banking behavior.",
            )
        ],
        banking_policy=policy,
    )
    return parsed, scenario
