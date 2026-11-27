"""Explicitly synthetic correction inputs and supplied review actions, never bank approvals."""

from types import SimpleNamespace

from app.corrections.engine import CorrectionService
from app.document_processing.common import DocumentError
from app.evidence_verification.engine import run
from app.evidence_verification.fixtures import build
from app.schemas.corrections import CorrectionRequest, HumanReview, RevisionPatch
from app.schemas.intelligence import IntelligenceSettings
from app.storage.evidence import EvidenceStore
from app.storage.intelligence import IntelligenceStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore


def fixture(root, case="ambiguity"):
    parsed, request, context = build(case)

    def get(identity):
        if identity != parsed.content.document_id:
            raise DocumentError("document_not_found", "Synthetic document not found.", 404)
        return parsed

    documents = SimpleNamespace(get=get)
    store = IntelligenceStore(root, IntelligenceSettings())
    for result in context["verifications"]:
        VerificationStore(store, documents).save(result)
    for result in context["simulations"]:
        SimulationStore(store, documents).save(result)
    passports = run(
        request, parsed.content, **context, persist=EvidenceStore(store, documents).save
    )
    service = CorrectionService(documents, store)
    passport = passports.passports[-1]
    w = service.create(
        CorrectionRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            finding_id=passport.finding_id,
            passport_id=passport.passport_id,
            provenance="synthetic_fixture",
            author="synthetic-fixture-author",
        )
    )
    return parsed, service, w, context


def approve(service, workspace, wording=None, *, operation="replace"):
    target = workspace.proposal.requirement_ids[0]
    original = workspace.base_requirements[target]
    patch = RevisionPatch(
        operation=operation,
        requirement_id=target,
        expected_text=original,
        replacement=[
            wording or original + " Clarification explicitly supplied by synthetic reviewer."
        ],
        expected_version=workspace.base_version,
        rationale="Explicit synthetic reviewed alternative.",
    )
    return service.review(
        workspace.correction_id,
        HumanReview(
            expected_sequence=workspace.sequence,
            action="approve",
            reviewer="synthetic-reviewer",
            rationale="Synthetic approval action for backend execution, not an employee decision.",
            patches=[patch],
            approve_substantive=True,
            provenance="synthetic_fixture",
        ),
    )


def mapped_model(workspace, original, *, consistent=True, introduce_conflict=False):
    """Explicit synthetic policy mapping for demonstrations only, not prose formalization."""
    from app.schemas.formal import FormalRule, VerificationRequest
    from app.verification.fixtures import constant, expression, var

    derived = workspace.derived_document.content
    logical = list(workspace.revision.requirements)
    candidates = derived.requirements
    if len(candidates) != len(logical):
        raise ValueError("Synthetic lineage requires one parsed candidate per overlay item")
    mapping = {old: new.candidate_id for old, new in zip(logical, candidates)}
    by_id = {old: new for old, new in zip(logical, candidates)}
    rules = []
    for index, rule in enumerate(original.rules):
        candidate = by_id[rule.requirement_id]
        data = rule.model_dump(mode="python", exclude={"rule_id"})
        data.update(
            requirement_id=candidate.candidate_id,
            original_identifier=candidate.explicit_id,
            original_statement=candidate.original_text,
            sources=candidate.sources,
        )
        # Explicit fixture decision: compatible upper/lower bounds or equal Boolean mandates.
        if introduce_conflict and index == 1:
            data["consequence"] = rule.consequence.model_copy(
                update={"expression": expression("le", var("x"), constant(5))}
            )
        elif consistent and index == 1:
            if any(v.name == "x" for v in rule.variables):
                data["consequence"] = rule.consequence.model_copy(
                    update={"expression": expression("le", var("x"), constant(10))}
                )
            else:
                data["consequence"] = rule.consequence.model_copy(
                    update={"expression": expression("eq", var("send"), constant(True))}
                )
        rules.append(FormalRule.model_validate(data))
    request = VerificationRequest(
        document_id=derived.document_id,
        document_fingerprint=derived.fingerprint,
        rules=rules,
        initial_constraints=original.initial_constraints,
        allow_assumptions=original.allow_assumptions,
    )
    return request, mapping


def mapped_scenario(workspace, original_scenario, revised_formal):
    from app.simulation.fixtures import reconfigure

    policy = original_scenario.banking_policy.model_copy(deep=True)
    policy.sources = [s for c in workspace.derived_document.content.requirements for s in c.sources]
    return reconfigure(
        original_scenario,
        label="SYNTHETIC explicitly reviewed revised policy",
        rule_request=revised_formal,
        verification_id=None,
        banking_policy=policy,
    )


def impact_fixture(root):
    from app.document_processing.common import stable_id
    from app.knowledge_graph.construction import build_graph
    from app.knowledge_graph.fixtures import semantic_fixture
    from app.schemas.evidence import EvidenceVerificationRequest
    from app.schemas.intelligence import DefectFinding, Recommendation
    from app.storage.graphs import GraphStore

    parsed, analysis = semantic_fixture()
    requirement = analysis.requirements[0]
    finding = DefectFinding(
        finding_id=stable_id("finding", "synthetic-impact"),
        category="ambiguity",
        criterion="clarity",
        requirement_ids=[requirement.requirement_id],
        severity="medium",
        explanation="Synthetic selected setting needs its intended scope clarified.",
        impact="Dependent behavior may need review.",
        related_behavior="Synthetic setting policy",
        evidence=requirement.evidence,
        recommendation=Recommendation(
            kind="clarification", text="Which setting scope is intended?"
        ),
        verification_status="source_validated_semantics_unverified",
        provenance=["synthetic_fixture"],
    )
    analysis.findings = [finding]
    documents = SimpleNamespace(
        get=lambda identity: parsed if identity == parsed.content.document_id else None
    )
    store = IntelligenceStore(root, IntelligenceSettings())
    store.save(analysis)
    graph = GraphStore(store, documents).save(
        build_graph(parsed.content, mode="synthetic", analysis=analysis)
    )
    request = EvidenceVerificationRequest(
        document_id=parsed.content.document_id,
        document_fingerprint=parsed.content.fingerprint,
        analysis_id=analysis.analysis_id,
        graph_id=graph.graph_id,
        mode="fixture",
    )
    passports = run(
        request,
        parsed.content,
        analysis=analysis,
        graph=graph,
        persist=EvidenceStore(store, documents).save,
    )
    passport = passports.passports[0]
    service = CorrectionService(documents, store)
    w = service.create(
        CorrectionRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            finding_id=finding.finding_id,
            passport_id=passport.passport_id,
            analysis_id=analysis.analysis_id,
            graph_id=graph.graph_id,
            provenance="synthetic_fixture",
            author="fixture-author",
        )
    )
    return parsed, service, w, graph


def clarification_fixture(root, kind):
    from app.document_processing.common import stable_id
    from app.document_processing.engine import parse_document
    from app.schemas.evidence import EvidenceVerificationRequest, FindingIntake
    from app.schemas.intelligence import DefectFinding, EvidenceCitation, Recommendation
    from app.services.intelligence import ground

    cases = {
        "ambiguous_requirement": (
            "REQ-1: The system shall respond quickly.",
            "What measurable response time and triggering event define quickly?",
            "ambiguity",
        ),
        "incomplete_acceptance": (
            "AC-1: When a valid request is submitted, the operation succeeds.",
            "Which observable response, status and failure conditions define acceptance?",
            "missing_information",
        ),
        "unclear_scope": (
            "REQ-1: A limit applies to the customer account or card.",
            "Does the limit apply per customer, per account or per card?",
            "ambiguity",
        ),
    }
    text, question, category = cases[kind]
    parsed = parse_document(
        ("# SYNTHETIC clarification\n\n" + text).encode(), "synthetic-clarification.md"
    )
    candidate = parsed.content.requirements[0]
    finding = DefectFinding(
        finding_id=stable_id("finding", "stage09-synthetic", kind),
        category=category,
        criterion="completeness" if category == "missing_information" else "clarity",
        requirement_ids=[candidate.candidate_id],
        severity="medium",
        explanation=question,
        impact="Intended acceptance or scope needs an explicit business decision.",
        related_behavior=text,
        evidence=ground(
            parsed.content,
            [
                EvidenceCitation(source_id=s.source_id, quote=s.quote, match="exact")
                for s in candidate.sources
            ],
        ),
        recommendation=Recommendation(kind="clarification", text=question),
        verification_status="source_validated_semantics_unverified",
        provenance=["synthetic_fixture"],
    )
    documents = SimpleNamespace(get=lambda identity: parsed)
    store = IntelligenceStore(root, IntelligenceSettings())
    passports = run(
        EvidenceVerificationRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            mode="fixture",
            provenance="synthetic_fixture",
            candidates=[FindingIntake(finding=finding)],
        ),
        parsed.content,
        persist=EvidenceStore(store, documents).save,
    )
    service = CorrectionService(documents, store)
    w = service.create(
        CorrectionRequest(
            document_id=parsed.content.document_id,
            document_fingerprint=parsed.content.fingerprint,
            finding_id=finding.finding_id,
            passport_id=passports.passports[0].passport_id,
            provenance="synthetic_fixture",
            author="synthetic-author",
        )
    )
    return parsed, service, w, {}
