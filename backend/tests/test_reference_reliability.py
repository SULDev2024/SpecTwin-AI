"""Synthetic offline reference maps and independent finding validation."""

import copy
import json

import pytest
from app.document_processing.common import DocumentError
from app.document_processing.engine import parse_document
from app.schemas.references import (
    ConsistencyEnvelope,
    ReferenceMap,
    bound_envelope,
    response_schema,
)
from app.services.gemini import serving_schema
from app.services.reference_validation import Resolver, validate_envelope, validate_records
from app.services.reliable_consistency import ReliablePilotConsistency, resume_preflight
from app.storage.reference_maps import ReferenceMapStore
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from test_stage03c import harness, seed_all


def setup(tmp_path):
    parsed, documents, config, store = harness(tmp_path)
    provider, request = seed_all(parsed, config, store)
    from app.services.pilot_intelligence import PilotIntelligenceService

    source = PilotIntelligenceService(documents, store, provider).run(request)
    service = ReliablePilotConsistency(documents, store, provider)
    prepared = service.prepare_consistency(parsed.content, source)
    service.active_key = prepared["mapping"].request_key
    return parsed, source, service, prepared, store


def draft(mapping):
    source = next(s for s in mapping.sources if s.reference.quote.startswith("REQ-"))
    return dict(
        category="missing_information",
        criterion="completeness",
        requirement_ids=["R1"],
        severity="medium",
        explanation="SYNTHETIC finding.",
        impact="Synthetic uncertainty.",
        related_behavior="Synthetic requirement behavior.",
        evidence=[dict(source_id=source.alias, quote=source.reference.quote, match="exact")],
        recommendation=dict(kind="clarification", text="Clarify."),
    )


def validate(parsed, source, service, mapping, records):
    return validate_records(
        parsed.content,
        mapping,
        records,
        service._builder(parsed.content, source.model_copy(deep=True), "global", mapping),
    )


def test_stable_mapping_round_trip_and_exact_original_sources(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    mapping = prepared["mapping"]
    other = service.prepare_consistency(p.content, source)["mapping"]
    assert other.mapping_id == mapping.mapping_id
    assert ReferenceMap.model_validate_json(mapping.model_dump_json()) == mapping
    resolver = Resolver(p.content, mapping)
    for s in mapping.sources:
        assert resolver.resolve(s.alias, "source", "source_id", []) == s.reference.source_id
    assert len({s.alias for s in mapping.sources}) == len(mapping.sources)


@pytest.mark.parametrize(
    "mutation",
    ["alias_collision", "canonical_collision", "namespace", "content", "parser", "fingerprint"],
)
def test_mapping_collision_or_tampering_rejected(tmp_path, mutation):
    p, _, _, prepared, _ = setup(tmp_path)
    value = prepared["mapping"].model_dump(mode="json")
    if mutation == "alias_collision":
        value["sources"][1]["alias"] = value["sources"][0]["alias"]
    elif mutation == "canonical_collision":
        value["sources"][1]["reference"] = value["sources"][0]["reference"]
    elif mutation == "namespace":
        value["sources"][0]["alias"] = "R1"
    elif mutation == "content":
        value["sources"][0]["reference"]["quote"] = "changed"
    else:
        value["parser_version" if mutation == "parser" else "document_fingerprint"] = (
            "99" if mutation == "parser" else "0" * 64
        )
    with pytest.raises(ValidationError):
        ReferenceMap.model_validate(value)


def test_cross_document_and_changed_request_map_never_reused(tmp_path):
    p, _, _, prepared, _ = setup(tmp_path)
    other = parse_document(b"# Different bytes\n\nREQ-1: Wrong document.\n", "other.md")
    with pytest.raises(ValueError, match="differs"):
        Resolver(other.content, prepared["mapping"])
    with pytest.raises(ValueError, match="incompatible"):
        Resolver(p.content, prepared["mapping"], expected_payload_hash="0" * 64)


@pytest.mark.parametrize(
    "identifier",
    [
        "R1",
        "H1",
        "finding_" + "1" * 32,
        "node_" + "1" * 32,
        "rule_" + "1" * 32,
        "simulation_" + "1" * 32,
        "semantic_" + "1" * 32,
    ],
)
def test_source_namespace_confusion_is_precise_not_guessed(tmp_path, identifier):
    p, source, service, prepared, _ = setup(tmp_path)
    candidate = draft(prepared["mapping"])
    candidate["evidence"][0]["source_id"] = identifier
    report = validate(p, source, service, prepared["mapping"], [candidate])
    assert not report.findings
    assert report.records[0].code == "identifier_namespace_confusion"
    assert report.records[0].original_record["evidence"][0]["source_id"] == identifier


@pytest.mark.parametrize("identifier", ["S999", "s1", "S01", "S1 extra", "src_" + "0" * 32])
def test_unknown_or_ambiguous_ids_are_not_fuzzy_matched(tmp_path, identifier):
    p, source, service, prepared, _ = setup(tmp_path)
    candidate = draft(prepared["mapping"])
    candidate["evidence"][0]["source_id"] = identifier
    assert (
        validate(p, source, service, prepared["mapping"], [candidate]).records[0].status
        == "rejected"
    )


def test_valid_source_outside_request_context_rejected(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    outside = next(b for b in p.content.blocks if "Unselected context" in b.original_text)
    candidate = draft(prepared["mapping"])
    candidate["evidence"][0] = dict(
        source_id=outside.source.source_id, quote=outside.original_text, match="exact"
    )
    record = validate(p, source, service, prepared["mapping"], [candidate]).records[0]
    assert record.code == "source_outside_request_context"


def test_whitespace_and_exact_canonical_resolution_audited(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    candidate = draft(prepared["mapping"])
    candidate["requirement_ids"] = [" R1 "]
    alias = candidate["evidence"][0]["source_id"]
    candidate["evidence"][0]["source_id"] = " " + alias + " "
    report = validate(p, source, service, prepared["mapping"], [candidate])
    assert len(report.findings) == 1
    assert (
        sum(o.operation == "strip_outer_whitespace" for o in report.records[0].normalizations) == 2
    )
    canonical = copy.deepcopy(candidate)
    canonical["requirement_ids"] = [prepared["mapping"].requirements[0].canonical_id]
    canonical["evidence"][0]["source_id"] = next(
        s.reference.source_id for s in prepared["mapping"].sources if s.alias == alias
    )
    assert (
        validate(p, source, service, prepared["mapping"], [canonical]).findings == report.findings
    )


def test_mixed_records_retain_valid_and_reject_essential_bad_evidence(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    valid = draft(prepared["mapping"])
    invalid = copy.deepcopy(valid)
    invalid["evidence"].append(
        dict(source_id="R1", quote=valid["evidence"][0]["quote"], match="exact")
    )
    report = validate(p, source, service, prepared["mapping"], [valid, invalid, {"wrong": "shape"}])
    assert report.status == "partial" and len(report.findings) == 1
    assert [r.status for r in report.records] == ["accepted", "rejected", "rejected"]
    assert len(report.records[1].original_record["evidence"]) == 2
    assert report.findings[0].verification_status == "source_validated_semantics_unverified"


@pytest.mark.parametrize(
    "field,value",
    [
        ("category", "invented"),
        ("severity", "catastrophic"),
        ("requirement_ids", ["S1"]),
        ("explanation", ""),
        ("evidence", []),
    ],
)
def test_each_record_structure_is_independently_validated(tmp_path, field, value):
    p, source, service, prepared, _ = setup(tmp_path)
    bad = draft(prepared["mapping"])
    bad[field] = value
    report = validate(p, source, service, prepared["mapping"], [draft(prepared["mapping"]), bad])
    assert len(report.findings) == 1 and report.records[1].status == "rejected"


@pytest.mark.parametrize("bad_quote", ["invented quotation", "The amount", "REQ-1: wrong amount"])
def test_bad_quotes_do_not_pass_identifier_validation(tmp_path, bad_quote):
    p, source, service, prepared, _ = setup(tmp_path)
    candidate = draft(prepared["mapping"])
    candidate["evidence"][0]["quote"] = bad_quote
    # 'The amount' is a real substring, so explicitly exercise normalized full-range checks.
    candidate["evidence"][0]["match"] = "normalized"
    report = validate(p, source, service, prepared["mapping"], [candidate])
    assert report.records[0].status == "rejected"


def test_serving_enums_and_local_partial_parser_are_separate(tmp_path):
    p, source, service, prepared, _ = setup(tmp_path)
    schema, policy = response_schema(prepared["mapping"])
    assert policy == "bounded_enums"
    assert schema["$defs"]["EvidenceCitation"]["properties"]["source_id"]["enum"] == [
        s.alias for s in prepared["mapping"].sources
    ]
    wire, _ = bound_envelope(prepared["mapping"])
    candidate = draft(prepared["mapping"])
    candidate["evidence"][0]["source_id"] = "R1"
    response = wire.model_validate_json(
        json.dumps(
            dict(
                findings=[candidate],
                reviewed_section_ids=[s.alias for s in prepared["mapping"].sections],
                limitations=[],
                clarification_questions=[],
            )
        ),
        strict=True,
    )
    report = validate_envelope(
        p.content,
        prepared["mapping"],
        response,
        service._builder(p.content, source, "global", prepared["mapping"]),
    )
    assert report.status == "partial" and report.records[0].code == "identifier_namespace_confusion"
    assert serving_schema(wire)["$defs"]["EvidenceCitation"]["properties"]["source_id"]["enum"]


def test_large_enum_inventory_falls_back_to_patterns(tmp_path):
    _, _, _, prepared, _ = setup(tmp_path)
    mapping = prepared["mapping"].model_copy(deep=True)
    # Schema-size policy only; invalid duplicated map is never admitted for execution.
    mapping.sources *= 20
    schema, policy = response_schema(mapping)
    assert policy == "patterns_plus_payload_allowlists"
    assert "pattern" in schema["$defs"]["EvidenceCitation"]["properties"]["source_id"]


def test_malformed_or_truncated_json_is_never_salvaged():
    for raw in ('{"findings":[{"category":"ambiguity"}', '{"findings": []', "not JSON"):
        with pytest.raises(ValidationError):
            ConsistencyEnvelope.model_validate_json(raw, strict=True)


def test_mapping_persists_independently_and_detects_corruption(tmp_path):
    _, _, _, prepared, store = setup(tmp_path)
    persistence = ReferenceMapStore(store)
    identity = persistence.save(prepared["mapping"])
    assert persistence.get(identity).mapping_id == prepared["mapping"].mapping_id
    with store.connection() as db:
        db.execute("UPDATE reference_maps SET body='{}' WHERE id=?", (identity,))
    with pytest.raises(DocumentError):
        persistence.get(identity)


def test_resume_calls_only_consistency_without_sdk_or_upstream_reexecution(tmp_path, monkeypatch):
    p, source, service, _, store = setup(tmp_path)

    def forbidden(*args):
        raise AssertionError("Successful phases cannot repeat")

    monkeypatch.setattr(service, "_extract", forbidden)
    monkeypatch.setattr(service, "_individual", forbidden)
    result = service.resume_failed_phase(source)
    assert result.requirements == source.requirements and result.assessments == source.assessments
    assert "global" not in result.completed_steps
    assert result.metrics.live_attempts == 0 and store.usage()["requests_attempted"] == 0
    plan = resume_preflight(service, source)
    assert not plan["authorization_granted"] and plan["maximum_proposed_provider_attempts"] == 1
    assert plan["measurements"]["response_schema_bytes"] < 8000


@given(st.text(alphabet="0123456789", min_size=1, max_size=8))
@settings(max_examples=20, deadline=None)
def test_wrong_namespace_never_normalizes_into_source(digits):
    from app.services.pilot_intelligence import PilotContext
    from app.services.reference_validation import ReferenceError, capture_map

    parsed = parse_document(b"# Synthetic\n\n## Rules\n\nREQ-1: A.\n\nREQ-2: B.\n", "synthetic.md")
    context = PilotContext(parsed.content)
    mapping = capture_map(
        parsed.content,
        context,
        context.payload(),
        {},
        "compact_global",
        "0" * 64,
        {"version": "synthetic"},
    )
    resolver = Resolver(parsed.content, mapping)
    value = "R" + str(int(digits) + 1)
    with pytest.raises(ReferenceError) as exc:
        resolver.resolve(" " + value + " ", "source", "evidence.source_id", [])
    assert exc.value.code == "identifier_namespace_confusion"
