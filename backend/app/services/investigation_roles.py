"""Explicit specialist scopes and deterministic projections of SHARED model responses."""

from app.schemas.intelligence import QualityCriterion
from app.schemas.investigations import AgentDefinition, Role

DEFINITIONS = (
    AgentDefinition(
        role=Role.extraction,
        execution_method="shared_phase",
        responsibilities=("Extract and classify explicit/inferred source-supported requirements",),
    ),
    AgentDefinition(
        role=Role.business,
        execution_method="shared_response_projection",
        responsibilities=("Business conditions, actors, responsibilities and incomplete outcomes",),
        criteria=("clarity", "completeness", "necessity"),
        categories=("functional", "business_rule"),
    ),
    AgentDefinition(
        role=Role.logic,
        execution_method="shared_response_projection",
        responsibilities=(
            "Potential contradictions, numerical/time rules and cross-section outcomes",
        ),
        criteria=("consistency", "unambiguity"),
        categories=("business_rule",),
    ),
    AgentDefinition(
        role=Role.qa,
        execution_method="shared_response_projection",
        responsibilities=(
            "Testability, acceptance coverage, expected outcomes and test mismatches",
        ),
        criteria=("verifiability", "completeness"),
        categories=("acceptance_criterion", "non_functional"),
    ),
    AgentDefinition(
        role=Role.technical,
        execution_method="shared_response_projection",
        responsibilities=("API methods/contracts, data definitions and integration consistency",),
        criteria=("consistency", "completeness", "implementation_independence"),
        categories=("api", "data", "interface", "security", "operational"),
    ),
    AgentDefinition(
        role=Role.standards,
        execution_method="shared_response_projection",
        responsibilities=(
            "Applicable quality taxonomy; no ISO certification or external assumptions",
        ),
        criteria=tuple(c.value for c in QualityCriterion),
    ),
    AgentDefinition(
        role=Role.challenger,
        execution_method="deterministic",
        responsibilities=("Validate identities, evidence, quotations, shape and completeness",),
    ),
    AgentDefinition(
        role=Role.coordinator,
        execution_method="deterministic",
        responsibilities=(
            "Consolidate conservatively; preserve provenance and unresolved disagreements",
        ),
    ),
)


def scopes():
    return [
        {"role": d.role.value, "focus": list(d.responsibilities), "criteria": list(d.criteria)}
        for d in DEFINITIONS
        if d.execution_method == "shared_response_projection"
    ]


def relevant_requirements(definition, requirements):
    return {
        r.requirement_id
        for r in requirements
        if not definition.categories or r.category.value in definition.categories
    }


def relevant_finding(definition, finding, selected):
    if definition.role == Role.standards:
        return True
    if definition.role == Role.logic:
        return (
            finding.category in {"contradiction", "terminology", "dependency", "duplicate"}
            or finding.criterion.value == "consistency"
        )
    if definition.role == Role.qa:
        return (
            finding.category in {"acceptance_mismatch", "unverifiable"}
            or finding.criterion.value == "verifiability"
        )
    if definition.role == Role.technical:
        return finding.category == "api_inconsistency" or bool(
            set(finding.requirement_ids) & selected
        )
    return (
        bool(set(finding.requirement_ids) & selected)
        and finding.criterion.value in definition.criteria
    )
