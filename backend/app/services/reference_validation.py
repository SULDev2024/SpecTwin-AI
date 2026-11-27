"""Exact namespaces/context membership; no fuzzy matching or missing-evidence inference."""

import json
import re

from app.document_processing.common import DocumentError, stable_id
from app.document_processing.evidence import all_references, validate_reference
from app.schemas.intelligence import ClarificationQuestion, FindingDraft
from app.schemas.references import (
    ConsistencyValidation,
    FindingValidation,
    ReferenceMap,
    ReferenceOperation,
    RequirementBinding,
    SectionBinding,
    SourceBinding,
)
from app.storage.intelligence import canonical_hash


class ReferenceError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def capture_map(document, context, payload, requirement_ids, stage, request_key, prompt_metadata):
    sources = []
    for row in payload.get("sources", []):
        alias = row["id"]
        ref = context.references.get(alias)
        if ref is None or row["t"] != ref.quote:
            raise ValueError("Request source text or alias differs from original mapping")
        validate_reference(document, ref)
        sources.append(SourceBinding(alias=alias, reference=ref))
    reverse_sections = {alias: key for key, alias in context.sections.items()}
    return ReferenceMap(
        document_id=document.document_id,
        document_fingerprint=document.fingerprint,
        parser_version=document.parser_version,
        stage=stage,
        request_key=request_key,
        payload_hash=canonical_hash(payload),
        prompt_metadata=prompt_metadata,
        sources=sources,
        requirements=[
            RequirementBinding(
                alias=r["id"], canonical_id=requirement_ids[r["id"]], source_aliases=r["s"]
            )
            for r in payload.get("requirements", [])
        ],
        sections=[
            SectionBinding(alias=h["id"], canonical_id=reverse_sections[h["id"]])
            for h in payload.get("headings", [])
        ],
    )


class Resolver:
    def __init__(self, document, mapping, *, expected_payload_hash=None, expected_mapping_id=None):
        self.mapping = ReferenceMap.model_validate(mapping.model_dump(mode="json"))
        if (
            mapping.document_id != document.document_id
            or mapping.document_fingerprint != document.fingerprint
            or (mapping.parser_version != document.parser_version)
        ):
            raise ReferenceError(
                "stale_mapping", "Document/parser/fingerprint differs from the request map"
            )
        if (expected_payload_hash and mapping.payload_hash != expected_payload_hash) or (
            expected_mapping_id and mapping.mapping_id != expected_mapping_id
        ):
            raise ReferenceError("request_context_mismatch", "Request mapping is incompatible")
        for source in mapping.sources:
            validate_reference(document, source.reference)
        self.document = document
        self.sources = {s.alias: s.reference.source_id for s in mapping.sources}
        self.requirements = {r.alias: r.canonical_id for r in mapping.requirements}
        self.sections = {s.alias: s.canonical_id for s in mapping.sections}

    def resolve(self, value, kind, field, operations):
        original = value
        value = value.strip()
        if value != original:
            operations.append(
                ReferenceOperation(
                    field=field,
                    original=original,
                    resolved=value,
                    operation="strip_outer_whitespace",
                )
            )
        groups = {
            "source": self.sources,
            "requirement": self.requirements,
            "section": self.sections,
        }
        allowed = groups[kind]
        if value in allowed:
            canonical = allowed[value]
            operations.append(
                ReferenceOperation(
                    field=field, original=value, resolved=canonical, operation="alias_to_canonical"
                )
            )
            return canonical
        if value in allowed.values():
            return value  # Only exact canonical identity within this request.
        namespace = (
            "source"
            if re.fullmatch(r"S[1-9][0-9]*|src_[a-f0-9]{32}", value)
            else "requirement"
            if re.fullmatch(r"R[1-9][0-9]*|(?:semantic|req)_[a-f0-9]{32}", value)
            else "section"
            if re.fullmatch(r"H[1-9][0-9]*|sec_[a-f0-9]{32}", value)
            else "finding"
            if value.startswith("finding_")
            else "graph_node"
            if value.startswith("node_")
            else "formal_rule"
            if value.startswith("rule_")
            else "simulation"
            if value.startswith("simulation_")
            else "unknown"
        )
        if namespace != "unknown" and namespace != kind:
            raise ReferenceError(
                "identifier_namespace_confusion",
                f"{namespace} identifier is not a {kind} identifier; no substitution performed",
            )
        if kind == "source" and any(r.source_id == value for r in all_references(self.document)):
            raise ReferenceError(
                "source_outside_request_context", "Valid source was not supplied to this request"
            )
        raise ReferenceError(
            "unknown_" + kind + "_identifier", f"Unknown or unsupplied {kind} identifier"
        )


def validate_records(document, mapping, candidates, builder):
    resolver = Resolver(document, mapping)
    findings, records = [], []
    for index, supplied in enumerate(candidates):
        raw = supplied.model_dump(mode="json") if hasattr(supplied, "model_dump") else supplied
        operations = []
        identity = stable_id("finding_record", mapping.mapping_id, index, raw)
        try:
            draft = FindingDraft.model_validate_json(json.dumps(raw), strict=True)
            if not draft.explanation.strip():
                raise ReferenceError("finding_explanation_missing", "Explanation is required")
            data = draft.model_dump(mode="json")
            data["requirement_ids"] = [
                resolver.resolve(r, "requirement", f"requirement_ids[{i}]", operations)
                for i, r in enumerate(draft.requirement_ids)
            ]
            for i, evidence in enumerate(draft.evidence):
                data["evidence"][i]["source_id"] = resolver.resolve(
                    evidence.source_id, "source", f"evidence[{i}].source_id", operations
                )
            canonical = FindingDraft.model_validate_json(json.dumps(data), strict=True)
            accepted, reason = builder(canonical)
            if not accepted:
                raise ReferenceError("finding_evidence_invalid", reason)
            findings.extend(accepted)
            records.append(
                FindingValidation(
                    record_id=identity,
                    index=index,
                    status="accepted",
                    finding_id=accepted[0].finding_id,
                    code="source_grounded_semantics_unverified",
                    reason=(
                        "Identifiers and quotation/finding checks passed; semantics unverified."
                    ),
                    original_record=raw,
                    normalizations=operations,
                    mapping_id=mapping.mapping_id,
                )
            )
        except (ValueError, DocumentError) as exc:
            records.append(
                FindingValidation(
                    record_id=identity,
                    index=index,
                    status="rejected",
                    code=getattr(exc, "code", "invalid_finding_structure"),
                    reason=str(exc)
                    if isinstance(exc, ReferenceError)
                    else "Finding structure/category/evidence did not validate",
                    original_record=raw,
                    normalizations=operations,
                    mapping_id=mapping.mapping_id,
                )
            )
    return ConsistencyValidation(
        mapping_id=mapping.mapping_id,
        status="partial" if any(r.status == "rejected" for r in records) else "complete",
        findings=findings,
        records=records,
    )


def validate_envelope(document, mapping, response, builder):
    report = validate_records(document, mapping, response.findings, builder)
    resolver = Resolver(document, mapping)
    operations = []
    for section in response.reviewed_section_ids:
        try:
            report.valid_section_ids.append(
                resolver.resolve(section, "section", "reviewed_section_ids", operations)
            )
        except ReferenceError as exc:
            report.response_issues.append(exc.code)
    if set(report.valid_section_ids) != set(resolver.sections.values()):
        report.response_issues.append("section_coverage_incomplete")
    for raw in response.clarification_questions:
        try:
            question = ClarificationQuestion.model_validate_json(json.dumps(raw), strict=True)
            refs = [
                resolver.resolve(r, "requirement", "question.requirement_ids", operations)
                for r in question.requirement_ids
            ]
            report.valid_questions.append(dict(text=question.text, requirement_ids=refs))
        except (ValueError, DocumentError) as exc:
            report.response_issues.append(getattr(exc, "code", "invalid_clarification"))
    report.limitations = list(response.limitations)
    report.header_normalizations = operations
    if report.response_issues:
        report.status = "partial"
    return report
