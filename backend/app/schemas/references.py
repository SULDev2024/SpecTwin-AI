"""Request-bound reference maps and independent record validation contracts."""

import copy
from typing import Any, Literal

from app.document_processing.common import stable_id
from app.schemas.compact import CompactGlobal
from app.schemas.documents import SourceReference
from app.schemas.intelligence import DefectFinding, StrictModel
from pydantic import Field, model_validator

VERSION = "3d.1"


class SourceBinding(StrictModel):
    alias: str = Field(pattern=r"^S[1-9][0-9]*$")
    reference: SourceReference


class RequirementBinding(StrictModel):
    alias: str = Field(pattern=r"^R[1-9][0-9]*$")
    canonical_id: str = Field(pattern=r"^(?:semantic|req)_[a-f0-9]{32}$")
    source_aliases: list[str]


class SectionBinding(StrictModel):
    alias: str = Field(pattern=r"^H[1-9][0-9]*$")
    canonical_id: str = Field(pattern=r"^sec_[a-f0-9]{32}$")


class ReferenceMap(StrictModel):
    version: Literal["3d.1"] = VERSION
    mapping_id: str | None = Field(default=None, pattern=r"^reference_map_[a-f0-9]{32}$")
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    document_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    parser_version: str
    stage: str
    request_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    payload_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    prompt_metadata: dict[str, str]
    sources: list[SourceBinding] = Field(max_length=1000)
    requirements: list[RequirementBinding] = Field(max_length=500)
    sections: list[SectionBinding] = Field(max_length=1000)
    tracking: list[dict] = Field(default_factory=list)
    provenance: str = "prepared_request_snapshot"

    @model_validator(mode="after")
    def identities(self):
        for values in (self.sources, self.requirements, self.sections):
            if len({v.alias for v in values}) != len(values):
                raise ValueError("Alias collision within one request")
        for values in (self.requirements, self.sections):
            if len({v.canonical_id for v in values}) != len(values):
                raise ValueError("Canonical identifier has multiple aliases in one request")
        if len({s.reference.source_id for s in self.sources}) != len(self.sources):
            raise ValueError("Source has multiple aliases in one request")
        allowed = {s.alias for s in self.sources}
        if any(not set(r.source_aliases) <= allowed for r in self.requirements):
            raise ValueError("Requirement binding cites an unsupplied source alias")
        expected = stable_id(
            "reference_map",
            self.model_dump(mode="json", exclude={"mapping_id", "tracking", "provenance"}),
        )
        if self.mapping_id is not None and self.mapping_id != expected:
            raise ValueError("Reference mapping content or request context changed")
        self.mapping_id = expected
        return self


class ReferenceOperation(StrictModel):
    field: str
    original: str
    resolved: str
    operation: Literal["strip_outer_whitespace", "alias_to_canonical"]


class FindingValidation(StrictModel):
    record_id: str
    index: int
    status: Literal["accepted", "rejected"]
    finding_id: str | None = None
    code: str
    reason: str
    original_record: Any
    normalizations: list[ReferenceOperation] = Field(default_factory=list)
    mapping_id: str
    semantic_support: Literal["not_independently_verified"] = "not_independently_verified"


class ConsistencyValidation(StrictModel):
    version: Literal["3d.1"] = VERSION
    mapping_id: str
    status: Literal["complete", "partial"]
    findings: list[DefectFinding]
    records: list[FindingValidation]
    response_issues: list[str] = Field(default_factory=list)
    valid_section_ids: list[str] = Field(default_factory=list)
    valid_questions: list[dict] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    header_normalizations: list[ReferenceOperation] = Field(default_factory=list)


class ConsistencyEnvelope(StrictModel):
    """Complete JSON root; each finding/question is validated independently afterward."""

    findings: list[Any] = Field(max_length=200)
    reviewed_section_ids: list[str] = Field(max_length=1000)
    limitations: list[str] = Field(max_length=50)
    clarification_questions: list[Any] = Field(max_length=200)

    @model_validator(mode="before")
    @classmethod
    def bound(cls, value):
        stack, count = [(value, 0)], 0
        while stack:
            item, depth = stack.pop()
            if isinstance(item, (dict, list)):
                count += 1
                if depth > 70 or count > 100000:
                    raise ValueError("Consistency response exceeds structure bounds")
                stack.extend(
                    (v, depth + 1) for v in (item.values() if isinstance(item, dict) else item)
                )
        return value


def response_schema(mapping):
    """Small serving enums guide output; local validation still retains bad records."""
    schema = copy.deepcopy(CompactGlobal.model_json_schema())
    groups = {
        "source": [s.alias for s in mapping.sources],
        "requirement": [r.alias for r in mapping.requirements],
        "section": [s.alias for s in mapping.sections],
    }
    use_enums = (
        all(0 < len(v) <= 64 for v in groups.values()) and sum(map(len, groups.values())) <= 128
    )

    def constraint(kind):
        return (
            {"type": "string", "enum": groups[kind]}
            if use_enums
            else {
                "type": "string",
                "pattern": {
                    "source": "^S[1-9][0-9]*$",
                    "requirement": "^R[1-9][0-9]*$",
                    "section": "^H[1-9][0-9]*$",
                }[kind],
            }
        )

    schema["$defs"]["EvidenceCitation"]["properties"]["source_id"] = constraint("source")
    for name in ("FindingDraft", "ClarificationQuestion"):
        schema["$defs"][name]["properties"]["requirement_ids"]["items"] = constraint("requirement")
    schema["properties"]["reviewed_section_ids"]["items"] = constraint("section")
    return schema, "bounded_enums" if use_enums else "patterns_plus_payload_allowlists"


def bound_envelope(mapping):
    serving, policy = response_schema(mapping)

    class RequestConsistencyEnvelope(ConsistencyEnvelope):
        @classmethod
        def model_json_schema(cls, *args, **kwargs):
            return copy.deepcopy(serving)

    return RequestConsistencyEnvelope, policy
