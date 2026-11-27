"""Sanitized historical failure pattern, upstream tampering and actual downstream execution."""

import json
from pathlib import Path

import pytest
from app.document_processing.common import DocumentError
from app.schemas.evidence import EvidenceVerificationRequest
from app.schemas.investigations import InvestigationRequest
from app.schemas.references import ReferenceMap
from app.services.retained_pilot_integration import RetainedPilotInvestigationReuse
from app.storage.intelligence import canonical_hash
from test_reference_reliability import draft, setup, validate


def test_sanitized_stage03c_r3_is_not_s27(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    values = prepared["mapping"].model_dump(mode="json")
    selected = next(s for s in values["sources"] if s["reference"]["quote"].startswith("REQ-1"))
    selected["alias"] = "S27"
    requirement = values["requirements"][0]
    requirement.update(alias="R3", source_aliases=["S27"])
    values.update(mapping_id=None, sources=[selected], requirements=[requirement])
    mapping = ReferenceMap.model_validate(values)
    fixture = json.loads(
        (Path(__file__).parent / "fixtures/stage03c-namespace-confusion.json").read_bytes()
    )
    record = fixture["finding"]
    before = json.dumps(record)
    result = validate(p, source, service, mapping, [record])
    assert not result.findings
    assert result.records[0].code == "identifier_namespace_confusion"
    assert result.records[0].original_record == record
    assert json.dumps(record) == before
    assert len(result.records[0].original_record["evidence"]) == 2


@pytest.mark.parametrize("tamper", ["checksum", "statement", "assessment", "prompt"])
def test_upstream_checkpoint_compatibility_fails_closed(tmp_path, tamper):
    _, source, service, _, _ = setup(tmp_path)
    if tamper == "checksum":
        next(iter(source.batch_checkpoints.values()))["checksum"] = "0" * 64
    elif tamper == "statement":
        source.requirements[0].statement += " changed"
    elif tamper == "assessment":
        source.assessments[0].criteria[0].reason = "Changed retained response"
    else:
        source.prompt_metadata["compact_individual"]["version"] = "changed"
    with pytest.raises(DocumentError):
        service.resume_failed_phase(source)


def test_partial_retained_records_reach_graph_challenger_and_passports(tmp_path):
    from app.evidence_verification.engine import run
    from app.knowledge_graph.construction import build_graph

    p, source, service, prepared, store = setup(tmp_path)
    report = validate(p, source, service, prepared["mapping"], [draft(prepared["mapping"])])
    finding = report.findings[0]
    source.findings = [finding]
    source.finding_inference_ids[finding.finding_id] = [prepared["mapping"].request_key]
    source.completed_steps.remove("global")
    source.context_manifest["unfinished_stages"] = ["global"]
    original = canonical_hash(source.model_dump(mode="json"))
    investigation = RetainedPilotInvestigationReuse(
        service.documents, store, service.gemini, source
    ).run(
        InvestigationRequest(document_id=p.content.document_id, mode="cache_only", max_requests=0)
    )
    assert investigation.phase_status["global"] == "partial"
    assert "global" not in investigation.analysis.completed_steps
    assert len(investigation.accepted_findings) == 1
    assert investigation.accepted_findings[0].shared_inference_ids == (
        prepared["mapping"].request_key,
    )
    assert all(
        c.input_provenance == ("retained_historical_live_records_partial_scope",)
        for c in investigation.contributions
    )
    assert any(e.kind == "retained_partial_findings_reused" for e in investigation.events)
    assert investigation.evidence_outcomes and investigation.usage.live_attempts == 0
    graph = build_graph(p.content, mode="validated_analysis", analysis=source)
    passports = run(
        EvidenceVerificationRequest(
            document_id=p.content.document_id,
            document_fingerprint=p.content.fingerprint,
            analysis_id=source.analysis_id,
            graph_id=graph.graph_id,
            mode="offline",
        ),
        p.content,
        analysis=source,
        graph=graph,
    )
    assert len(passports.passports) == 1
    assert passports.metrics.actual_live_requests == 0
    assert canonical_hash(source.model_dump(mode="json")) == original
