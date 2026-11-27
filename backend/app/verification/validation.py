"""Source grounding and formalization admission, independent of solver truth."""

import re
from dataclasses import dataclass, field

from app.document_processing.common import DocumentError
from app.document_processing.evidence import validate_reference
from app.knowledge_graph.engine import GraphEngine
from app.schemas.formal import (
    FORMALIZATION_VERSION,
    LANGUAGE_VERSION,
    FormalizationIssue,
    VerificationRequest,
)
from app.schemas.formal import (
    FormalizationStatus as F,
)
from app.schemas.formal import (
    Operator as O,
)
from app.schemas.formal import (
    VariableType as T,
)
from app.verification.compiler import Compiler, exact, scope_key, walk


@dataclass
class Admission:
    rules: list = field(default_factory=list)
    statuses: dict = field(default_factory=dict)
    issues: list = field(default_factory=list)
    anchors: dict = field(default_factory=dict)
    compiler: Compiler | None = None
    guards: dict = field(default_factory=dict)
    consequences: dict = field(default_factory=dict)
    initial: dict = field(default_factory=dict)


def numeric_literals(text):
    values = set()
    for match in re.finditer(r"(?<![\w.,/\-−–])-?\d+(?:\.\d+|/\d+)?(?!\w|[.,/]\d|-\d)", text):
        # Do not reinterpret locale-grouped numbers, date pieces or Unicode minus signs.
        if re.search(r"\d\s+$", text[: match.start()]) or re.match(r"\s+\d", text[match.end() :]):
            continue
        if len(match.group()) <= 80:
            values.add(exact(match.group()))
    return values


def grounded_number(value, text, assumption, assumptions):
    if assumption is not None:
        if assumption not in assumptions:
            raise ValueError("Numerical assumption must be explicitly listed")
    elif exact(value) not in numeric_literals(text):
        raise ValueError("Numerical constant is not present in source or an explicit assumption")


def ground_expression(expression, text, assumptions):
    for node, _ in walk(expression):
        if node.op == O.const and node.value_type in {T.integer, T.rational}:
            grounded_number(node.value, text, node.assumption, assumptions)


def validate(request, document, *, graph=None, analysis=None, investigation=None):
    VerificationRequest.model_validate(request.model_dump(mode="json"))
    admitted = Admission()

    def issue(code, message, rule=None, severity="error"):
        admitted.issues.append(
            FormalizationIssue(
                code=code,
                message=message,
                rule_id=rule.rule_id if rule else None,
                requirement_id=rule.requirement_id if rule else None,
                severity=severity,
            )
        )

    if (
        request.document_id != document.document_id
        or request.document_fingerprint != document.fingerprint
        or request.language_version != LANGUAGE_VERSION
        or request.formalization_version != FORMALIZATION_VERSION
    ):
        issue("incompatible_input", "Document identity or formal language version is incompatible.")
        return admitted
    for candidate in document.requirements:
        admitted.anchors[candidate.candidate_id] = (
            candidate.explicit_id,
            candidate.original_text,
            candidate.sources,
        )
    if graph is not None:
        GraphEngine(graph, document)
        if graph.graph_id != request.graph_id:
            issue("incompatible_graph", "Graph identity does not match the request.")
        for node in graph.nodes:
            key = node.payload.get("requirement_id") or node.payload.get("candidate_id")
            if key:
                original = (
                    node.payload.get("original_source_text")
                    or node.payload.get("original_text")
                    or "\n".join(r.quote for r in node.sources)
                )
                admitted.anchors[key] = (node.original_identifier, original, node.sources)
    elif request.graph_id:
        issue("missing_graph", "Requested graph was not supplied.")
    if investigation is not None:
        analysis = investigation.analysis
        if request.investigation_id != investigation.investigation_id:
            issue("incompatible_investigation", "Investigation identity mismatch.")
    elif request.investigation_id:
        issue("missing_investigation", "Requested investigation was not supplied.")
    if analysis is not None:
        if (
            analysis.request.document_id != document.document_id
            or analysis.document_fingerprint != document.fingerprint
            or analysis.parser_version != document.parser_version
            or analysis.schema_version != "3.0.2"
            or analysis.status not in {"completed", "partial"}
            or (request.analysis_id and request.analysis_id != analysis.analysis_id)
        ):
            issue("incompatible_analysis", "Analysis source/version is incompatible.")
        for requirement in analysis.requirements:
            admitted.anchors[requirement.requirement_id] = (
                requirement.original_identifier,
                requirement.original_source_text,
                [e.reference for e in requirement.evidence],
            )
    elif request.analysis_id:
        issue("missing_analysis", "Requested analysis was not supplied.")
    if request.graph_id and graph:
        if request.analysis_id and graph.metadata.analysis_id != request.analysis_id:
            issue("incompatible_analysis", "Graph does not reference this analysis.")
        if request.investigation_id and graph.metadata.investigation_id != request.investigation_id:
            issue("incompatible_investigation", "Graph does not reference this investigation.")
    if any(r not in admitted.anchors for r in request.unsupported_requirement_ids):
        issue("unknown_requirement", "Unsupported inventory contains unknown requirement IDs.")
    config = request.configuration
    ids = [r.rule_id for r in request.rules]
    if len(ids) != len(set(ids)) or len(ids) > config.max_rules:
        issue("rule_limit", "Rule count limit or unique rule identifiers violated.")
    rule_map = {r.rule_id: r for r in request.rules}
    node_count = 0
    for rule in request.rules:
        admitted.statuses[rule.rule_id] = F.structurally_valid
        try:
            anchor = admitted.anchors.get(rule.requirement_id)
            if anchor is None:
                raise ValueError("Unknown originating requirement identifier")
            if rule.original_identifier != anchor[0] or rule.original_statement != anchor[1]:
                raise ValueError("Original requirement content or identifier does not match source")
            for ref in rule.sources:
                validate_reference(document, ref)
                if not any(
                    ref.block_id == a.block_id and a.start <= ref.start <= ref.end <= a.end
                    for a in anchor[2]
                ):
                    raise ValueError("Rule evidence is not within originating requirement evidence")
            all_sources = list(rule.sources)
            for exception in rule.exceptions:
                all_sources.extend(exception.sources)
            for precedence in rule.precedence:
                all_sources.extend(precedence.sources)
                higher = rule_map.get(precedence.higher_rule_id)
                if higher is None or higher.scope != rule.scope or higher.rule_id == rule.rule_id:
                    raise ValueError("Invalid precedence target or incompatible scope")
            for ref in all_sources:
                validate_reference(document, ref)
            text = "\n".join(r.quote for r in all_sources)
            expressions = [rule.condition.expression, rule.consequence.expression] + [
                e.condition.expression for e in rule.exceptions
            ]
            if rule.consequence.scope is not None and rule.consequence.scope != rule.scope:
                raise ValueError("Consequence scope mismatch")
            if rule.consequence.sources or rule.consequence.assumptions:
                raise ValueError("Use rule-level sources/assumptions for consequences")
            for expression in expressions:
                for _, depth in walk(expression):
                    node_count += 1
                    if (
                        depth > config.max_expression_depth
                        or node_count > config.max_expression_nodes
                    ):
                        raise ValueError("Expression complexity limit exceeded")
                ground_expression(expression, text, rule.assumptions)
            for variable in rule.variables:
                Compiler.validate_variable(variable)
                domain = variable.domain
                if domain.assumption and domain.assumption not in rule.assumptions:
                    raise ValueError("Domain assumption is not declared")
                for value in (domain.minimum, domain.maximum):
                    if value is not None:
                        grounded_number(value, text, domain.assumption, rule.assumptions)
                if (
                    variable.unit.currency
                    and variable.unit.currency not in text
                    and not (domain.assumption)
                ):
                    raise ValueError(
                        "Currency must occur in evidence or explicit domain assumption"
                    )
                if (
                    variable.domain.values
                    and not domain.assumption
                    and any(
                        not re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", text)
                        for v in domain.values
                    )
                ):
                    raise ValueError("Enumeration members require source or explicit assumption")
                if (
                    rule.scope.currency
                    and variable.unit.currency
                    and (rule.scope.currency != variable.unit.currency)
                ):
                    raise ValueError("Variable currency conflicts with declared scope")
            if rule.status in {F.rejected, F.unsupported, F.ambiguous}:
                admitted.statuses[rule.rule_id] = rule.status
                issue(
                    "not_admitted",
                    "Formalization is explicitly rejected/unsupported/ambiguous.",
                    rule,
                    "clarification",
                )
                continue
            if (
                rule.scope.kind == "ambiguous"
                or rule.uncertainty
                or any(not e.documented for e in rule.exceptions)
                or any(not p.documented for p in rule.precedence)
            ):
                admitted.statuses[rule.rule_id] = F.ambiguous
                issue(
                    "clarification_required",
                    "Scope, exception or precedence requires clarification.",
                    rule,
                    "clarification",
                )
                continue
            if rule.assumptions and not request.allow_assumptions:
                admitted.statuses[rule.rule_id] = F.assumption_dependent
                issue(
                    "assumptions_not_admitted",
                    "Enable assumptions explicitly to execute this model.",
                    rule,
                    "clarification",
                )
                continue
            if request.policy == "human_reviewed_only" and not rule.provenance.human_reviewed:
                admitted.statuses[rule.rule_id] = F.source_grounded
                issue(
                    "review_required",
                    "Policy requires declared human review.",
                    rule,
                    "clarification",
                )
                continue
            admitted.statuses[rule.rule_id] = (
                F.assumption_dependent
                if rule.assumptions
                else (F.human_reviewed if rule.provenance.human_reviewed else F.source_grounded)
            )
            admitted.rules.append(rule)
        except (ValueError, DocumentError) as exc:
            # Preserve a safe fixed diagnostic, never raw payloads/paths from external exceptions.
            admitted.statuses[rule.rule_id] = F.rejected
            issue(
                "invalid_formalization",
                str(exc)
                if isinstance(exc, ValueError)
                else "Source reference failed existing evidence validation.",
                rule,
            )
    if any(i.severity == "error" for i in admitted.issues):
        return admitted
    try:
        if len({(scope_key(r.scope), v.name) for r in admitted.rules for v in r.variables}) > (
            config.max_variables
        ):
            raise ValueError("Variable count limit exceeded")
        compiler = Compiler(admitted.rules)
        admitted.compiler = compiler
        if len(compiler.variables) > config.max_variables:
            raise ValueError("Variable count limit exceeded")
        admitted_ids = {r.rule_id for r in admitted.rules}
        for rule in admitted.rules:
            if any(p.higher_rule_id not in admitted_ids for p in rule.precedence):
                raise ValueError("Precedence cannot suppress a rule using a skipped formalization")
            scope, names = scope_key(rule.scope), {v.name for v in rule.variables}
            condition_expressions = [rule.condition.expression] + [
                e.condition.expression for e in rule.exceptions
            ]
            for expression in condition_expressions:
                if any(
                    compiler.variables[(scope, n.name)].role != "input"
                    for n, _ in walk(expression)
                    if n.op == O.var and (scope, n.name) in compiler.variables
                ):
                    raise ValueError("Rule conditions must use input state, not outcome variables")
            admitted.guards[rule.rule_id] = compiler.boolean(
                rule.condition.expression, scope, names
            )
            for exception in rule.exceptions:
                import z3

                admitted.guards[rule.rule_id] = z3.And(
                    admitted.guards[rule.rule_id],
                    z3.Not(compiler.boolean(exception.condition.expression, scope, names)),
                )
            admitted.consequences[rule.rule_id] = compiler.boolean(
                rule.consequence.expression, scope, names
            )
        visiting, done = set(), set()

        def precedence_guard(identity):
            import z3

            if identity in visiting:
                raise ValueError("Cyclic precedence is unsupported")
            if identity in done:
                return admitted.guards[identity]
            visiting.add(identity)
            for p in rule_map[identity].precedence:
                admitted.guards[identity] = z3.And(
                    admitted.guards[identity], z3.Not(precedence_guard(p.higher_rule_id))
                )
            visiting.remove(identity)
            done.add(identity)
            return admitted.guards[identity]

        for rule in admitted.rules:
            precedence_guard(rule.rule_id)
        initial_ids = set()
        for constraint in request.initial_constraints:
            if constraint.scope is None or scope_key(constraint.scope) not in compiler.scopes:
                raise ValueError("Initial constraint requires an existing explicit scope")
            if constraint.constraint_id in initial_ids:
                raise ValueError("Duplicate initial constraint identifier")
            initial_ids.add(constraint.constraint_id)
            text = "\n".join(validate_reference(document, r) for r in constraint.sources)
            if not constraint.sources and not constraint.assumptions:
                raise ValueError("Initial constraint requires evidence or explicit assumptions")
            if constraint.assumptions and not request.allow_assumptions:
                raise ValueError("Initial assumptions require explicit admission")
            for _, depth in walk(constraint.expression):
                node_count += 1
                if depth > config.max_expression_depth or node_count > config.max_expression_nodes:
                    raise ValueError("Initial expression complexity exceeded")
            ground_expression(constraint.expression, text, constraint.assumptions)
            if any(
                compiler.variables[(scope_key(constraint.scope), n.name)].role != "input"
                for n, _ in walk(constraint.expression)
                if n.op == O.var and (scope_key(constraint.scope), n.name) in compiler.variables
            ):
                raise ValueError("Initial state must constrain inputs, not required outcomes")
            admitted.initial["initial:" + constraint.constraint_id] = compiler.boolean(
                constraint.expression, scope_key(constraint.scope)
            )
        if any(
            len(group) > config.max_rules
            or len(group) != len(set(group))
            or any(r not in admitted_ids for r in group)
            for group in request.candidate_rule_sets
        ):
            raise ValueError("Invalid candidate rule set")
        if (
            len(compiler.domains())
            + len(admitted.initial)
            + sum(r.modality == "mandatory" for r in admitted.rules)
            > config.max_constraints
        ):
            raise ValueError("Tracked constraint count limit exceeded")
    except ValueError as exc:
        admitted.compiler = None
        for rule in admitted.rules:
            admitted.statuses[rule.rule_id] = F.rejected
        issue("invalid_formalization", str(exc))
    return admitted
