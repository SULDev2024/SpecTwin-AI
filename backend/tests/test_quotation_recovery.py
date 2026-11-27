"""Synthetic offline recovery/reference regressions. No real provider is permitted."""

import copy
import json
from unittest.mock import MagicMock

import pytest
from app.integration.quotation_recovery import assessment_records, recover
from app.integration.reference_resume import execute, findings, prepare
from app.schemas.intelligence import AnalysisResult
from app.services.compact_context import CompactContext
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.intelligence import IntelligenceService
from app.services.reference_evidence import (
    ReferenceCitation,
    ReferenceFinding,
    ReferenceIndividual,
    local_evidence,
    quotation_equal,
)
from app.services.reference_validation import capture_map, validate_records
from test_compact import compact as compact
from test_compact import response


@pytest.fixture
def sample(compact):
    h = compact
    analysis = h.service.run(h.request)
    adapter = CompactIntelligenceService.__new__(CompactIntelligenceService)
    adapter.context = h.context
    inventory = adapter._inventory(analysis)
    mapping = capture_map(
        h.parsed.content,
        h.context,
        h.context.payload(requirements=inventory),
        adapter.req_ids,
        "compact_individual",
        "a" * 64,
        {"version": "synthetic"},
    )
    return h, analysis, mapping


@pytest.mark.parametrize(
    "quote,match",
    [
        ("Description | Save limit", "normalized"),
        ("REST type | GET", "exact"),
        ("Request URL | Dev: `/alerts/saveLimit`", "exact"),
        ("Description | Save limitREST type | GET", "normalized"),
    ],
)
def test_actual_failure_shapes(quote, match):
    table = (
        "| **Description** | Save limit |\r\n| **REST type** | GET |\r\n"
        "| **Request URL** | Dev: `/alerts/saveLimit` . Prod: — |"
    )
    assert not quotation_equal(table, quote, match)["valid"]


def test_normalization_is_conservative_and_audited():
    result = quotation_equal(
        "Cafe\u0301\r\n must  not exceed 100.", "Café must not exceed 100.", "normalized"
    )
    assert result["valid"]
    assert "unicode_NFC" in result["operations"]["source"]
    for quote in (
        "Café must exceed 100.",
        "Café must not exceed 1000.",
        "Café must not exceed 100",
    ):
        assert not quotation_equal("Café must not exceed 100.", quote, "normalized")["valid"]
    assert not quotation_equal('value "a  b"', 'value "a b"', "normalized")["valid"]
    assert not quotation_equal("line\r\nbreak", "line break", "exact")["valid"]


def test_grounding_records_normalization_and_preserves_literal_values():
    from app.document_processing.engine import parse_document
    from app.schemas.intelligence import EvidenceCitation
    from app.services.intelligence import ground

    doc = parse_document(b'Value "a  b" must not exceed 100.\r\n', "synthetic.txt").content
    source = doc.blocks[0].source
    accepted = ground(
        doc,
        [
            EvidenceCitation(
                source_id=source.source_id,
                quote='Value "a  b" must  not exceed 100.',
                match="normalized",
            )
        ],
    )
    assert accepted[0].normalization_operations["quotation"] == ["prose_whitespace_collapse"]
    for quote in ['Value "a b" must not exceed 100.', 'Value "a  b" must exceed 100.']:
        with pytest.raises(ValueError, match="Normalized quotation"):
            ground(
                doc, [EvidenceCitation(source_id=source.source_id, quote=quote, match="normalized")]
            )


def test_local_block_and_span_retrieval(sample):
    h, _, mapping = sample
    source = mapping.sources[0]
    e = local_evidence(
        h.parsed.content, mapping, ReferenceCitation(source_id=source.alias, relevance="Synthetic")
    )
    assert e["reference"]["quote"] == source.reference.quote
    assert (
        e["granularity"] == "source_block" and e["semantic_support"] == "not_independently_verified"
    )
    e = local_evidence(
        h.parsed.content,
        mapping,
        ReferenceCitation(source_id=source.alias, start=1, end=3, relevance="Synthetic"),
    )
    assert e["reference"]["quote"] == source.reference.quote[1:3]
    assert e["granularity"] == "selected_span"
    for citation in (
        dict(source_id="R1", relevance="No substitution"),
        dict(source_id=source.alias, start=0, end=999999, relevance="Invalid"),
    ):
        with pytest.raises(ValueError):
            local_evidence(h.parsed.content, mapping, ReferenceCitation(**citation))
    with pytest.raises(ValueError):
        ReferenceCitation(source_id=source.alias, start=0, relevance="Unpaired")


def test_independent_assessment_boundary(sample):
    h, analysis, mapping = sample
    criteria = [c.value for c in h.settings.intelligence_limits.quality_criteria]
    raw = [
        dict(
            requirement_id="R1",
            outcomes=["potential_issue"] + ["satisfied"] * 9,
            issue_reasons={criteria[0]: "Synthetic concern"},
        ),
        dict(requirement_id="R2", outcomes=["satisfied"] * 10, issue_reasons={}),
    ]
    good, partial, invalid = assessment_records(
        raw, mapping, criteria, [], [dict(requirement_ids=["R1"], criterion=criteria[0])]
    )
    assert len(good) == len(partial) == 1 and not invalid
    assert partial[0]["assessment"]["criteria"][0]["outcome"] == "potential_issue"
    assert partial[0]["review_criteria"] == [criteria[0]]
    # An unsupported verdict also needs review when no finding was returned at all.
    assert len(assessment_records(raw, mapping, criteria, [], [])[1]) == 1
    duplicate = raw + [raw[0]]
    assert len(assessment_records(duplicate, mapping, criteria, [], [])[2]) == 2


def test_reference_finding_keeps_relevance_separate(sample):
    h, analysis, mapping = sample
    draft = copy.deepcopy(h.finding)
    draft["evidence"] = [dict(source_id=mapping.sources[0].alias, relevance="Synthetic relevance")]
    accepted, rejected, provenance = findings(
        h.parsed.content,
        analysis,
        mapping,
        [ReferenceFinding.model_validate(draft)],
        "reference_individual",
    )
    assert len(accepted) == 1 and not rejected
    assert accepted[0].evidence[0].citation_method == "local_source_resolution"
    assert accepted[0].evidence[0].evidence_scope == "source_block"
    assert accepted[0].evidence[0].cited_quote == mapping.sources[0].reference.quote
    assert provenance[0]["evidence"][0]["model_relevance"] == "Synthetic relevance"
    draft["category"] = "contradiction"
    assert findings(
        h.parsed.content,
        analysis,
        mapping,
        [ReferenceFinding.model_validate(draft)],
        "reference_global",
    )[1]


def test_historical_response_recovery_and_target_plan(sample):
    h, analysis, mapping = sample
    raw = copy.deepcopy(h.values["individual"])
    raw["assessments"][0]["outcomes"][0] = "potential_issue"
    raw["assessments"][0]["issue_reasons"] = {"clarity": "Synthetic"}
    bad = copy.deepcopy(h.finding)
    bad["evidence"][0]["quote"] = "Unsupported quotation"
    raw["findings"] = [bad]
    analysis.context_manifest["reference_request_maps"][mapping.request_key] = mapping.model_dump(
        mode="json"
    )

    def builder(draft):
        scratch = analysis.model_copy(deep=True)
        scratch.rejected = []
        accepted = IntelligenceService.__new__(IntelligenceService)._findings(
            h.parsed.content,
            scratch,
            [draft],
            "compact_individual",
            set(
                h.context.resolve(s.alias, h.context.references).source_id for s in mapping.sources
            ),
        )
        return accepted, scratch.rejected[-1].reason if scratch.rejected else ""

    validation = validate_records(h.parsed.content, mapping, raw["findings"], builder)
    analysis.context_manifest["finding_validation"] = {
        mapping.request_key: validation.model_dump(mode="json")
    }
    diagnostic = dict(
        model="gemini-2.5-flash",
        stage="compact_individual",
        mapping=mapping.model_dump(mode="json"),
        candidates=[
            dict(
                text=json.dumps(raw),
                finish_reason="STOP",
                text_qualification="exact_provider_non_thought_text_parts",
            )
        ],
        application_request_id="synthetic",
        usage={},
    )
    before = copy.deepcopy(diagnostic)
    recovered = recover(
        h.parsed.content,
        analysis,
        diagnostic,
        [c.value for c in h.settings.intelligence_limits.quality_criteria],
    )
    assert diagnostic == before
    assert recovered["counts"]["complete"] == recovered["counts"]["partial"] == 1
    assert recovered["target_requirement_ids"] == [analysis.requirements[0].requirement_id]
    factory = MagicMock(side_effect=AssertionError("Provider forbidden"))
    provider = GeminiService(h.settings, h.store, client_factory=factory)
    plan = prepare(h.parsed.content, recovered, h.settings, provider)
    assert plan["requests"][0]["requirement_count"] == 1
    assert plan["requests"][1]["requirement_count"] == 2
    factory.assert_not_called()


def test_versioned_cache_and_no_unauthorized_requests(sample):
    h, analysis, mapping = sample
    legacy_evidence = analysis.requirements[0].evidence[0].model_dump(mode="json")
    assert not {"evidence_scope", "relevance_explanation", "normalization_operations"} & set(
        legacy_evidence
    )
    payload = h.context.payload()
    schema = ReferenceIndividual
    generation = {"test": "synthetic"}
    old = cache_identity(
        h.parsed.content,
        "compact_extraction",
        payload,
        "ru",
        schema,
        "gemini-2.5-flash",
        generation,
    )
    ref = cache_identity(
        h.parsed.content,
        "reference_individual",
        payload,
        "ru",
        schema,
        "gemini-2.5-flash",
        generation,
    )
    assert old != ref
    assert old == cache_identity(
        h.parsed.content,
        "compact_extraction",
        payload,
        "ru",
        schema,
        "gemini-2.5-flash",
        generation,
    )
    h.settings.compact_limits.live_enabled = False
    h.factory.reset_mock()
    with pytest.raises(InferenceError, match="disabled"):
        h.gemini.request(
            h.parsed.content,
            "reference_individual",
            payload,
            schema,
            h.request,
            analysis.analysis_id,
            lambda _: True,
        )
    h.factory.assert_not_called()


@pytest.mark.parametrize("partial_first", [False, True])
def test_targeted_execution_mock_only(sample, tmp_path, monkeypatch, partial_first):
    h, analysis, _ = sample
    analysis.assessments = analysis.assessments[:1]
    analysis.coverage.individually_assessed_requirement_ids = [
        analysis.assessments[0].requirement_id
    ]
    analysis.completed_steps = ["extraction"]
    recovery = dict(
        analysis=analysis.model_dump(mode="json"),
        target_requirement_ids=[analysis.requirements[1].requirement_id],
    )
    plan = prepare(h.parsed.content, recovery, h.settings, h.gemini)
    monkeypatch.setattr("app.integration.live_execution.ROOT", tmp_path)
    calls = []
    client = MagicMock()
    client.__enter__.return_value = client

    def generate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            value = dict(
                assessments=[]
                if partial_first
                else [dict(requirement_id="R2", outcomes=["satisfied"] * 10, issue_reasons={})],
                findings=[],
                limitations=[],
            )
        else:
            value = dict(
                findings=[],
                reviewed_section_ids=list(CompactContext(h.parsed.content).sections.values()),
                clarification_questions=[],
                limitations=[],
            )
        return response(value)

    client.models.generate_content.side_effect = generate
    output = tmp_path / "docs/artifacts/stage-13b/recovered"
    store = tmp_path / "data/intelligence/stage13b-workspace/recovered"
    with pytest.raises(ValueError, match="authorization"):
        execute(
            h.parsed.content,
            recovery,
            plan,
            output,
            store,
            h.settings,
            live=False,
            authorize=False,
            budget=2,
        )

    state = execute(
        h.parsed.content,
        recovery,
        plan,
        output,
        store,
        h.settings,
        live=True,
        authorize=True,
        budget=2,
        client_factory=MagicMock(return_value=client),
    )
    assert len(calls) == (1 if partial_first else 2)
    assert state["status"] == ("partial" if partial_first else "semantic_phases_completed")
    assert len(AnalysisResult.model_validate(state["analysis"]).assessments) == (
        1 if partial_first else 2
    )
    assert (output / "reference-execution.json").exists()
    with pytest.raises(ValueError, match="fresh"):
        execute(
            h.parsed.content,
            recovery,
            plan,
            output,
            store,
            h.settings,
            live=True,
            authorize=True,
            budget=2,
        )


def test_successful_individual_is_not_repeated_after_global_failure(sample, tmp_path, monkeypatch):
    h, analysis, _ = sample
    analysis.completed_steps = ["extraction", "individual"]
    recovery = dict(analysis=analysis.model_dump(mode="json"), target_requirement_ids=[])
    plan = prepare(h.parsed.content, recovery, h.settings, h.gemini)
    assert len(plan["requests"]) == 1 and plan["requests"][0]["stage"] == "reference_global"
    monkeypatch.setattr("app.integration.live_execution.ROOT", tmp_path)
    client = MagicMock()
    client.__enter__.return_value = client
    client.models.generate_content.side_effect = RuntimeError("Synthetic provider failure")
    state = execute(
        h.parsed.content,
        recovery,
        plan,
        tmp_path / "docs/artifacts/stage-13b/global-only",
        tmp_path / "data/intelligence/stage13b-workspace/global-only",
        h.settings,
        live=True,
        authorize=True,
        budget=1,
        client_factory=MagicMock(return_value=client),
    )
    assert state["status"] == "partial" and state["actual_live_requests"] == 1
    assert state["analysis"]["status"] == "partial"
    assert len(state["analysis"]["assessments"]) == 2
    client.models.generate_content.assert_called_once()
    assert state["phases"]["reference_global"]["error"]
    from app.integration.reference_resume import main
    from app.storage.documents import DocumentRepository
    from test_compact import TEXT

    source_root = tmp_path / "immutable-source"
    DocumentRepository(source_root).ingest(TEXT.encode(), "synthetic.md")
    snapshot = tmp_path / "failed-reference-execution.json"
    snapshot.write_text(json.dumps(state), encoding="utf8")
    next_plan = tmp_path / "next-plan.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "reference_resume",
            "--recovery",
            str(snapshot),
            "--source-root",
            str(source_root),
            "--plan",
            str(next_plan),
            "--plan-only",
        ],
    )
    assert main() == 0
    resumed = json.loads(next_plan.read_text(encoding="utf8"))
    assert [r["stage"] for r in resumed["requests"]] == ["reference_global"]
    assert resumed["maximum_live_requests"] == 1


def test_cli_rejects_mixed_planning_and_live_before_reading(monkeypatch):
    from app.integration.reference_resume import main

    monkeypatch.setattr(
        "sys.argv",
        [
            "reference_resume",
            "--recovery",
            "nonexistent.json",
            "--source-root",
            "nonexistent",
            "--plan",
            "nonexistent.json",
            "--plan-only",
            "--live",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
