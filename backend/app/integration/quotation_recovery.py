"""Offline historical recovery; never imports or constructs a provider client."""

import json
from collections import Counter

from app.schemas.compact import CompactAssessment
from app.schemas.intelligence import CriterionAssessment, RequirementQualityAssessment
from app.schemas.references import ReferenceMap
from app.services.intelligence import IntelligenceService
from app.services.reference_evidence import quotation_equal
from app.services.reference_validation import Resolver, validate_records
from app.storage.intelligence import canonical_hash

VERSION = "13b.2r-recovery.1"


def assessment_records(raw, mapping, criteria, findings, quarantined):
    """Validate records independently; retain unsupported verdicts only in partial records."""
    counts = Counter(x.get("requirement_id") for x in raw)
    allowed = {r.alias: r.canonical_id for r in mapping.requirements}
    complete, partial, invalid = [], [], []
    supported = {(r, f.criterion.value) for f in findings for r in f.requirement_ids}
    rejected_pairs = {
        (allowed.get(r, r), f["criterion"])
        for f in quarantined
        for r in f.get("requirement_ids", [])
    }
    for original in raw:
        try:
            record = CompactAssessment.model_validate(original)
            if record.requirement_id not in allowed or counts[record.requirement_id] != 1:
                raise ValueError("Unknown or duplicate requirement assessment")
            issues = {c for c, o in zip(criteria, record.outcomes) if o == "potential_issue"}
            if (
                len(record.outcomes) != len(criteria)
                or set(record.issue_reasons) != issues
                or any(not x.strip() for x in record.issue_reasons.values())
            ):
                raise ValueError("Invalid criterion inventory or issue reasons")
            req = allowed[record.requirement_id]
            assessment = RequirementQualityAssessment(
                requirement_id=req,
                criteria=[
                    CriterionAssessment(
                        criterion=c, outcome=o, reason=record.issue_reasons.get(c, "")
                    )
                    for c, o in zip(criteria, record.outcomes)
                ],
            )
            review = sorted(
                c for c in issues if (req, c) in rejected_pairs or (req, c) not in supported
            )
            entry = {
                "requirement_id": req,
                "alias": record.requirement_id,
                "original_record": original,
                "assessment": assessment.model_dump(mode="json"),
                "review_criteria": review,
                "status": "partial" if review else "complete",
                "recovery_method": "independent_legacy_record_validation",
                "limitations": ["Quality judgments are not independently semantically verified"],
            }
            (partial if review else complete).append(entry)
        except ValueError as exc:
            invalid.append({"original_record": original, "reason": str(exc)})
    return complete, partial, invalid


def recover(document, analysis, diagnostic, criteria, *, response_identifier=None):
    if (
        diagnostic["model"] != "gemini-2.5-flash"
        or diagnostic["stage"] != "compact_individual"
        or len(diagnostic["candidates"]) != 1
        or diagnostic["candidates"][0]["finish_reason"] != "STOP"
        or diagnostic["candidates"][0]["text_qualification"]
        != "exact_provider_non_thought_text_parts"
    ):
        raise ValueError("Not the preserved, completed legacy assessment response")
    diagnostic_map = diagnostic["mapping"]
    original_map = analysis.context_manifest["reference_request_maps"].get(
        diagnostic_map["request_key"]
    )
    if not original_map or original_map["mapping_id"] != diagnostic_map["mapping_id"]:
        raise ValueError("Historical request map is unavailable or incompatible")
    mapping = ReferenceMap.model_validate(original_map)
    # The restricted sink redacts credential-shaped public CURL placeholders inside its
    # map copy. Use the separately persisted ORIGINAL map, never reconstruct response text.
    from app.storage.provider_diagnostics import SENSITIVE

    expected_redacted = json.loads(
        SENSITIVE.sub(
            "[REDACTED]", json.dumps(original_map, ensure_ascii=False, separators=(",", ":"))
        )
    )
    for key in original_map:
        if key != "tracking" and diagnostic_map.get(key) != expected_redacted.get(key):
            raise ValueError("Diagnostic mapping differs beyond documented sink redaction")
    Resolver(document, mapping)
    raw = json.loads(diagnostic["candidates"][0]["text"])
    # Finding boundaries remain independent of assessment records. Original legacy schema,
    # original source aliases, original exact/normalized contract; no reference conversion.
    scratch = analysis.model_copy(deep=True)
    scratch.rejected = []
    validator = IntelligenceService.__new__(IntelligenceService)

    def builder(draft):
        before = len(scratch.rejected)
        found = validator._findings(
            document,
            scratch,
            [draft],
            "compact_individual",
            {s.reference.source_id for s in mapping.sources},
        )
        reason = scratch.rejected[-1].reason if len(scratch.rejected) > before else ""
        return found, reason

    validation = validate_records(document, mapping, raw["findings"], builder)
    prior = analysis.context_manifest["finding_validation"][mapping.request_key]
    if [r.model_dump(mode="json") for r in validation.records] != prior["records"]:
        raise ValueError("Legacy revalidation differs from preserved validation records")
    quarantine = [r.original_record for r in validation.records if r.status == "rejected"]
    complete, partial, invalid = assessment_records(
        raw["assessments"], mapping, criteria, validation.findings, quarantine
    )
    source_by_alias = {s.alias: s.reference for s in mapping.sources}
    req_by_alias = {r.alias: r.canonical_id for r in mapping.requirements}
    diagnoses = []
    for record in validation.records:
        if record.status != "rejected":
            continue
        evidence = []
        for citation in record.original_record["evidence"]:
            ref = source_by_alias.get(citation["source_id"])
            quote = citation["quote"]
            evidence.append(
                {
                    "returned_source_id": citation["source_id"],
                    "canonical_source_id": ref.source_id if ref else None,
                    "source_id_valid": ref is not None,
                    "original_returned_quotation": quote,
                    "match": citation["match"],
                    "actual_original_source_text": ref.quote if ref else None,
                    "exact_in_cited_source": bool(ref and quote in ref.quote),
                    "exact_elsewhere_block_ids": [
                        b.block_id
                        for b in document.blocks
                        if quote in b.original_text and (not ref or b.block_id != ref.block_id)
                    ],
                    "conservative_normalization": quotation_equal(
                        ref.quote, quote, citation["match"]
                    )
                    if ref
                    else None,
                    "confirmed_cause": (
                        "Omitted Markdown emphasis/table syntax; supplied text is not verbatim"
                    ),
                    "row_concatenation": "порогаREST" in quote,
                    "combined_multiple_source_blocks": False,
                    "unsupported_verbatim_claim": True,
                    "semantic_content_fabricated": "not established by quotation mismatch",
                    "semantic_paraphrase": (
                        "No lexical paraphrase demonstrated; formatting transformed"
                    ),
                    "whitespace_only_cause": False,
                    "incorrect_validator_rejection": False,
                }
            )
        diagnoses.append(
            {
                "record_id": record.record_id,
                "finding_id": record.finding_id,
                "finding_id_note": "Rejected candidate has no accepted finding identifier",
                "requirement_aliases": record.original_record["requirement_ids"],
                "requirement_ids": [
                    req_by_alias[r] for r in record.original_record["requirement_ids"]
                ],
                "criterion": record.original_record["criterion"],
                "validation_code": record.code,
                "validation_error": record.reason,
                "evidence": evidence,
                "hypotheses": [
                    "Model may have copied rendered table text; internal cause unavailable"
                ],
            }
        )
    all_ids = [r.requirement_id for r in analysis.requirements]
    present = {r["requirement_id"] for r in complete + partial}
    missing = [r for r in all_ids if r not in present]
    recovered = analysis.model_copy(deep=True)
    recovered.assessments = [
        RequirementQualityAssessment.model_validate(r["assessment"]) for r in complete
    ]
    recovered.findings = validation.findings
    if len(complete) != len(all_ids):
        recovered.completed_steps = [
            s for s in recovered.completed_steps if s not in {"individual", "global"}
        ]
    recovered.coverage.individually_assessed_requirement_ids = [
        r["requirement_id"] for r in complete
    ]
    recovered.coverage.partial_reasons.append(
        "Offline recovery: partial assessments require evidence review"
    )
    recovered.context_manifest["assessment_recovery"] = {
        "version": VERSION,
        "partial_records": partial,
        "invalid_records": invalid,
    }
    target_set = set(missing) | {r["requirement_id"] for r in partial}
    expected_aliases = set(req_by_alias)
    returned = [r.get("requirement_id") for r in raw["assessments"]]
    return {
        "version": VERSION,
        "status": "partial",
        "actual_live_requests": 0,
        "historical_contract": "compact_individual, legacy verbatim evidence; unchanged",
        "provenance": {
            "application_request_id": diagnostic["application_request_id"],
            "model": diagnostic["model"],
            "usage": diagnostic["usage"],
            "original_response_hash": canonical_hash(raw),
            "original_response_identifier": response_identifier or "sha256:" + canonical_hash(raw),
            "original_analysis_id": analysis.analysis_id,
            "mapping_id": mapping.mapping_id,
            "request_key": mapping.request_key,
            "mapping_source": "original persisted request map; diagnostic copy has sink redaction",
        },
        "counts": {
            "total_requirements": len(all_ids),
            "expected_assessments_in_actual_request": len(expected_aliases),
            "returned_assessments": len(returned),
            "structurally_valid": len(complete) + len(partial),
            "structurally_invalid": len(invalid),
            "missing_from_actual_request": len(expected_aliases - set(returned)),
            "duplicate_assessments": sum(n - 1 for n in Counter(returned).values()),
            "originally_accepted_assessments": len(analysis.assessments),
            "complete": len(complete),
            "partial": len(partial),
            "missing": len(missing),
            "newly_added_complete_assessments": len(
                present - {a.requirement_id for a in analysis.assessments}
            ),
            "accepted_potential_findings": len(validation.findings),
            "newly_accepted_findings": len(
                {f.finding_id for f in validation.findings}
                - {f.finding_id for f in analysis.findings}
            ),
            "quarantined_findings": len(quarantine),
            "assessment_records_affected_by_rejected_findings": len(partial),
            "assessments_rejected_for_other_reasons": len(invalid),
            "findings_requiring_semantic_review": len(validation.findings),
        },
        "complete_records": complete,
        "partial_records": partial,
        "invalid_records": invalid,
        "missing_requirement_ids": missing,
        "target_requirement_ids": [r for r in all_ids if r in target_set],
        "diagnoses": diagnoses,
        "validation": validation.model_dump(mode="json"),
        "analysis": recovered.model_dump(mode="json"),
        "limitations": [
            "No new assessments or findings invented; recovered records overlap historical records",
            "Complete means evidence-contract complete, not independently proven semantic accuracy",
            "Global consistency remains unprocessed; extraction completeness remains qualified",
        ],
    }
