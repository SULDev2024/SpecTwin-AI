"""Simulation admission reuses Stage 6 grounding/compiler and Stage 2 references."""

from dataclasses import dataclass, field

from app.document_processing.common import DocumentError
from app.document_processing.evidence import validate_reference
from app.schemas.formal import VariableType as T
from app.schemas.simulations import TRANSACTIONS, VERSION, SimulationScenario, SimulationWarning
from app.schemas.simulations import SimulationEventType as E
from app.simulation.evaluator import auto_assignments, context, decode, key
from app.verification.compiler import Compiler, scope_key, walk
from app.verification.validation import ground_expression, validate


@dataclass
class Preparation:
    admission: object = None
    assignments: dict = field(default_factory=dict)
    mapping_events: dict = field(default_factory=dict)
    mapping_sources: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    error_status: str | None = None


def prepare(
    scenario, document, *, graph=None, analysis=None, investigation=None, verification=None
):
    SimulationScenario.model_validate(scenario.model_dump(mode="json"))
    result = Preparation()

    def fail(code, message, status="invalid_scenario"):
        result.warnings.append(SimulationWarning(code=code, message=message))
        result.error_status = status

    try:
        if scenario.engine_version != VERSION:
            raise ValueError("Simulation engine version is incompatible")
        if scenario.provenance.kind == "seeded_synthetic" and scenario.seed is None:
            raise ValueError("Seeded generation requires an explicit seed")
        if scenario.verification_id:
            if verification is None or verification.verification_id != scenario.verification_id:
                raise ValueError("Requested verification was not supplied")
            if verification.document_fingerprint != document.fingerprint or (
                verification.request.document_id != document.document_id
            ):
                raise ValueError("Verification belongs to an incompatible document")
            originals = {r.rule_id: r.model_dump(mode="json") for r in verification.rules}
            if any(
                originals.get(r.rule_id) != r.model_dump(mode="json")
                for r in scenario.rule_request.rules
            ):
                raise ValueError("Scenario rules differ from their linked verification")
            if scenario.witness_index is not None and scenario.witness_index >= len(
                verification.conflicts
            ):
                raise ValueError("Witness index is unavailable")
        elif scenario.witness_index is not None:
            raise ValueError("Witness index requires a verification link")
        admitted = validate(
            scenario.rule_request,
            document,
            graph=graph,
            analysis=analysis,
            investigation=investigation,
        )
        result.admission = admitted
        for issue in admitted.issues:
            result.warnings.append(
                SimulationWarning(code=issue.code, message=issue.message, rule_id=issue.rule_id)
            )
        if any(i.severity == "error" for i in admitted.issues) or admitted.compiler is None:
            result.error_status = "invalid_scenario"
            return result
        if not admitted.rules:
            fail(
                "no_supported_rules",
                "No admitted executable/checkable rules are available.",
                "insufficient_information"
                if not scenario.rule_request.rules
                else "unsupported_formalization",
            )
            return result
        if len(scenario.initial_state.variables) > scenario.configuration.max_state_variables:
            raise ValueError("Initial state variable count exceeds configuration")
        state = scenario.initial_state
        for name, variable in state.variables.items():
            if name != key(variable.scope, variable.definition.name):
                raise ValueError("State key does not match exact declared scope/variable")
            Compiler.validate_variable(variable.definition)
            decode(
                variable.definition,
                variable.value,
                allow_unknown=True,
                bits=scenario.configuration.max_numeric_bits,
            )
        for (scope, name), definition in admitted.compiler.variables.items():
            stored = state.variables.get(scope + ":" + name)
            if stored is None or stored.definition.model_dump(exclude={"description"}) != (
                definition.model_dump(exclude={"description"})
            ):
                raise ValueError(
                    "Formal variables require compatible explicitly supplied initial state"
                )
        customers = {c.customer_id: c for c in state.customers}
        accounts = {a.account_id: a for a in state.accounts}
        cards = {c.card_id: c for c in state.cards}
        if (
            len(customers) != len(state.customers)
            or len(accounts) != len(state.accounts)
            or (len(cards) != len(state.cards))
        ):
            raise ValueError("Virtual entity identifiers must be unique")
        for account in accounts.values():
            if account.customer_id not in customers:
                raise ValueError("Account owner is unknown")
        for card in cards.values():
            account = accounts.get(card.account_id)
            if (
                account is None
                or account.customer_id != card.customer_id
                or (
                    account.currency != card.currency
                    or card.scope.card != card.card_id
                    or card.scope.account != card.account_id
                    or card.scope.customer != card.customer_id
                    or card.scope.currency != card.currency
                )
            ):
                raise ValueError("Card/account/customer/currency scope ownership mismatch")

        def validate_scope(scope):
            if scope.card and (scope.card not in cards or cards[scope.card].scope != scope):
                raise ValueError("State/event scope does not match its virtual card")
            if scope.account:
                account = accounts.get(scope.account)
                if (
                    account is None
                    or (scope.customer is not None and scope.customer != account.customer_id)
                    or (scope.currency is not None and scope.currency != account.currency)
                ):
                    raise ValueError("Account scope ownership/currency mismatch")
            if scope.customer and scope.customer not in customers:
                raise ValueError("Scope customer is unknown")

        for variable in state.variables.values():
            validate_scope(variable.scope)
        for record in state.transactions:
            validate_scope(record.scope)
            if (
                record.currency != record.scope.currency
                or record.processing_time < record.occurrence_time
            ):
                raise ValueError("Initial transaction has invalid currency or time ordering")
        for record in state.notifications:
            validate_scope(record.scope)
        assumptions = {a.assumption_id: a.text for a in scenario.assumptions}
        if len(assumptions) != len(scenario.assumptions):
            raise ValueError("Duplicate scenario assumption IDs")

        def support(item):
            if not item.sources and item.assumption_id not in assumptions:
                raise ValueError(
                    "Adapter/transition mapping requires source or explicit assumption"
                )
            if item.assumption_id is not None and item.assumption_id not in assumptions:
                raise ValueError("Unknown scenario assumption reference")
            for ref in item.sources:
                validate_reference(document, ref)
                result.evidence[ref.source_id] = ref

        rules = {r.rule_id: r for r in admitted.rules}
        for rule in admitted.rules:
            result.assignments[rule.rule_id] = (
                auto_assignments(rule) if rule.modality == "mandatory" else []
            )
            for ref in (
                rule.sources
                + [s for e in rule.exceptions for s in e.sources]
                + [s for p in rule.precedence for s in p.sources]
            ):
                result.evidence[ref.source_id] = ref
        mapped = set()
        mapping_nodes = 0
        for mapping in scenario.mappings:
            support(mapping)
            rule = rules.get(mapping.rule_id)
            if rule is None or rule.modality != "mandatory" or mapping.rule_id in mapped:
                raise ValueError("Mapping must target one admitted mandatory rule")
            mapped.add(mapping.rule_id)
            names = {v.name: v for v in rule.variables}
            if len({a.variable for a in mapping.assignments}) != len(mapping.assignments):
                raise ValueError("Duplicate explicit assignment targets")
            text = "\n".join(r.quote for r in mapping.sources + rule.sources)
            for assignment in mapping.assignments:
                if assignment.variable not in names:
                    raise ValueError("Mapping target is not declared by its rule")
                for _, depth in walk(assignment.expression):
                    mapping_nodes += 1
                    if mapping_nodes > scenario.rule_request.configuration.max_expression_nodes:
                        raise ValueError("Mapping expression node limit exceeded")
                    if depth > scenario.rule_request.configuration.max_expression_depth:
                        raise ValueError("Mapping expression exceeds depth limit")
                _, type, unit = admitted.compiler.compile(
                    assignment.expression, scope_key(rule.scope), names
                )
                target = names[assignment.variable]
                if unit != target.unit or (
                    type != target.type
                    and not (
                        type in {T.integer, T.rational} and target.type in {T.integer, T.rational}
                    )
                ):
                    raise ValueError("Mapping expression type/unit mismatch")
                if mapping.assumption_id is None:
                    ground_expression(assignment.expression, text, [])
            result.assignments[rule.rule_id] = mapping.assignments
            result.mapping_events[rule.rule_id] = mapping.event_types
            result.mapping_sources[rule.rule_id] = sorted(
                {r.source_id for r in mapping.sources + rule.sources}
            )
        if scenario.banking_policy:
            support(scenario.banking_policy)
            if set(scenario.banking_policy.bindings) - {
                "spending",
                "threshold",
                "notification_count",
                "send",
                "period",
                "card_state",
                "account_state",
                "occurrence_time",
                "processing_time",
            }:
                raise ValueError("Unknown banking binding")
            if len(set(scenario.banking_policy.bindings.values())) != len(
                scenario.banking_policy.bindings
            ):
                raise ValueError("Banking roles cannot silently alias one state variable")
            for scope in {
                scope_key(e.event.scope): e.event.scope for e in scenario.events
            }.values():
                if scope.card:
                    for name in scenario.banking_policy.bindings.values():
                        if key(scope, name) not in state.variables:
                            raise ValueError("Banking binding targets an unknown scoped variable")
                    for role in ("occurrence_time", "processing_time"):
                        name = scenario.banking_policy.bindings.get(role)
                        if name:
                            unit = state.variables[key(scope, name)].definition.unit
                            expected = (
                                "elapsed"
                                if scenario.time_representation == "relative_seconds"
                                else ("occurrence" if role == "occurrence_time" else "processing")
                            )
                            if (
                                unit.kind != "seconds"
                                or unit.temporal_basis != expected
                                or (
                                    expected != "elapsed"
                                    and (
                                        unit.timezone != scenario.timezone
                                        or unit.convention != scenario.epoch
                                    )
                                )
                            ):
                                raise ValueError(
                                    "Timestamp binding and declared clock basis differ"
                                )
        ids = [e.event_id for e in scenario.events]
        if len(ids) != len(set(ids)):
            raise ValueError("Event identifiers must be unique")
        if scenario.configuration.ordering == "unique_times" and len(
            {e.at for e in scenario.events}
        ) != (len(scenario.events)):
            raise ValueError(
                "Same-time ordering is unspecified; supply an explicit ordering policy"
            )
        if scenario.configuration.ordering == "explicit_priority" and any(
            e.priority is None for e in scenario.events
        ):
            raise ValueError("Priority ordering requires every event priority")
        for scheduled in scenario.events:
            event, payload = scheduled.event, scheduled.event.input
            validate_scope(event.scope)
            if event.scope.kind == "ambiguous":
                raise ValueError("Event scope is ambiguous")
            if event.type == E.card_state and not event.scope.card:
                raise ValueError("Card-state events require an explicit card scope")
            if event.type == E.account_state and not event.scope.account:
                raise ValueError("Account-state events require an explicit account scope")
            if event.scope.card:
                if event.scope.card not in cards or cards[event.scope.card].scope != event.scope:
                    raise ValueError("Event does not match an exact virtual card scope")
            if event.scope.account and event.scope.account not in accounts:
                raise ValueError("Event account is unknown")
            if event.scope.customer and event.scope.customer not in customers:
                raise ValueError("Event customer is unknown")
            if event.type in TRANSACTIONS or event.type in {E.threshold, E.period, E.notification}:
                if scenario.banking_policy is None or not event.scope.card:
                    raise ValueError(
                        "Banking event requires explicit adapter policy and virtual card"
                    )
                period_name = scenario.banking_policy.bindings.get("period")
                if period_name and key(event.scope, period_name) in state.variables:
                    unit = state.variables[key(event.scope, period_name)].definition.unit
                    if scenario.timezone is None or unit.timezone != scenario.timezone:
                        raise ValueError("Calendar events require a matching explicit timezone")
            if payload.currency is not None and (payload.currency != event.scope.currency):
                raise ValueError("Event currency differs from scope currency")
            if event.type in TRANSACTIONS and payload.processing_time != scheduled.at:
                raise ValueError("Processing timestamp must equal its scheduled execution time")
            for update in payload.updates:
                variable = state.variables.get(key(event.scope, update.variable))
                if variable is None:
                    raise ValueError("Event updates an undeclared variable")
                decode(
                    variable.definition, update.value, bits=scenario.configuration.max_numeric_bits
                )
        from app.simulation.evaluator import compute

        for constraint in scenario.rule_request.initial_constraints:
            if compute(constraint.expression, context(state, constraint.scope)) is not True:
                raise ValueError("Initial state violates declared initial constraints")
        if any(
            e.event.scope == r.scope for e in scenario.events for r in admitted.rules
        ) is False and (scenario.events):
            fail(
                "no_matching_scope",
                "No event scope matches an admitted rule.",
                "insufficient_information",
            )
        if scenario.configuration.ordering != "unique_times":
            result.warnings.append(
                SimulationWarning(
                    code="explicit_scenario_order",
                    message="Same-time order is declared by the scenario, not inferred.",
                )
            )
        if len(admitted.rules) != len(scenario.rule_request.rules):
            result.warnings.append(
                SimulationWarning(
                    code="partial_rule_inventory",
                    message="Some formalizations were withheld; document completeness is unknown.",
                )
            )
    except (ValueError, DocumentError) as exc:
        fail(
            "invalid_scenario",
            str(exc)
            if isinstance(exc, ValueError)
            else "Source validation failed; no evidence was substituted.",
        )
    return result
