"""Stage 3A: synthetic SDK/transport responses only, zero external requests."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from app.core.config import Settings
from app.document_processing.engine import parse_document
from app.document_processing.evidence import validate_reference
from app.schemas.compact import CompactExtraction, CompactLimits
from app.schemas.intelligence import AnalysisRequest, QualityCriterion
from app.services.compact_context import CompactContext, batches, compact_json
from app.services.compact_prompts import TASKS
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.intelligence import IntelligenceService
from app.services.preflight import preflight
from app.storage.intelligence import IntelligenceStore
from google import genai
from google.genai import types
from pydantic import ValidationError

TEXT = (
    "# Rules\n\nREQ-1 Не принимать 100 KZT до 2027-01-01.\n\n## API\n\n"
    "REQ-2 Never accept POST /pay above 150 KZT.\n"
)


def response(value, finish="STOP"):
    return types.GenerateContentResponse.model_validate(
        {
            "modelVersion": "gemini-2.5-flash",
            "candidates": [
                {
                    "finishReason": finish,
                    "content": {"parts": [{"text": json.dumps(value, ensure_ascii=False)}]},
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 12,
                "candidatesTokenCount": 8,
                "thoughtsTokenCount": 2,
                "totalTokenCount": 22,
            },
        }
    )


@pytest.fixture
def compact(tmp_path, monkeypatch):
    for name in (
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
    ):
        monkeypatch.delenv(name, raising=False)
    parsed = parse_document(TEXT.encode(), "synthetic-compact.md")
    settings = Settings(
        _env_file=None,
        gemini_api_key="synthetic-stage3a-secret",
        intelligence_storage_root=tmp_path / "ai",
        compact_limits=CompactLimits(live_enabled=True),
    )
    store = IntelligenceStore(settings.intelligence_storage_root, settings.intelligence_limits)
    context = CompactContext(parsed.content)
    sources = [s for s in context.sources if s["t"].startswith("REQ-")]
    extraction = {
        "requirements": [
            {
                "original_id": "REQ-" + str(i + 1),
                "source_ids": [s["id"]],
                "statement": s["t"],
                "category": "functional",
                "origin": "explicit",
                "uncertainty": [],
            }
            for i, s in enumerate(sources)
        ],
        "descriptive_source_ids": [],
        "limitations": [],
    }
    finding = {
        "category": "ambiguity",
        "criterion": "clarity",
        "requirement_ids": ["R1"],
        "severity": "low",
        "explanation": "Synthetic example only",
        "impact": "Synthetic impact",
        "related_behavior": "Synthetic review",
        "evidence": [{"source_id": sources[0]["id"], "quote": sources[0]["t"], "match": "exact"}],
        "recommendation": {"kind": "clarification", "text": "Synthetic question"},
    }
    values = {
        "extraction": extraction,
        "individual": {
            "assessments": [
                {
                    "requirement_id": "R" + str(i + 1),
                    "outcomes": ["not_assessable"] * 10,
                    "issue_reasons": {},
                }
                for i in range(2)
            ],
            "findings": [],
            "limitations": [],
        },
        "global": {
            "findings": [finding],
            "reviewed_section_ids": list(context.sections.values()),
            "limitations": [],
            "clarification_questions": [],
        },
    }
    calls = []
    client = MagicMock()
    client.__enter__.return_value = client

    def generate(**kw):
        task = next(t for t in values if kw["contents"].startswith(TASKS[t]))
        calls.append((task, kw))
        value = values[task]
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, types.GenerateContentResponse) else response(value)

    client.models.generate_content.side_effect = generate
    factory = MagicMock(return_value=client)
    gemini = GeminiService(settings, store, client_factory=factory)
    documents = SimpleNamespace(get=lambda _: parsed)
    service = IntelligenceService(documents, store, gemini)
    request = AnalysisRequest(
        document_id=parsed.content.document_id,
        transport_profile="compact",
        mode="live",
        authorize_live=True,
    )
    return SimpleNamespace(**locals())


def test_compact_roundtrip_and_local_evidence(compact):
    h = compact
    result = h.service.run(h.request)
    assert result.status == "completed"
    assert len(result.requirements) == len(result.assessments) == 2
    assert len(result.findings) == 1
    assert result.metrics.live_attempts == 3  # Synthetic SDK attempts, not live network traffic.
    for req in result.requirements:
        assert req.original_source_text == req.statement
        assert req.evidence[0].citation_method == "local_source_resolution"
        validate_reference(h.parsed.content, req.evidence[0].reference)
    assert result.findings[0].evidence[0].citation_method == "model_quote"
    assert result.findings[0].verification_status == "source_validated_semantics_unverified"
    assert all(a.reason == "" for r in result.assessments for a in r.criteria)
    assert len(result.batch_checkpoints) == 3


def test_context_lossless_manifest_multilingual(compact):
    c = compact.context
    assert {s["t"] for s in c.sources} == {
        b.original_text for b in compact.parsed.content.blocks if b.original_text.strip()
    }
    assert len(c.manifest["included"]) + len(c.manifest["excluded"]) == len(
        compact.parsed.content.blocks
    )
    assert all(e["reason"] == "whitespace_only" for e in c.manifest["excluded"])
    assert "Не принимать 100 KZT до 2027-01-01" in compact_json(c.payload())
    assert "Never accept POST /pay above 150 KZT" in compact_json(c.payload())
    assert all(set(s) == {"id", "h", "k", "t"} for s in c.sources)
    assert len(c.references) == len(c.sources)
    assert "bounding_box" not in compact_json(c.payload())
    assert "document_id" not in compact_json(c.payload())
    assert "heading_path" not in compact_json(c.payload())


@pytest.mark.parametrize(
    "field,value",
    [("source_ids", []), ("statement", ""), ("origin", "invented"), ("category", "fake")],
)
def test_compact_schema_rejects_invalid(compact, field, value):
    payload = copy.deepcopy(compact.extraction)
    payload["requirements"][0][field] = value
    with pytest.raises(ValidationError):
        CompactExtraction.model_validate_json(json.dumps(payload), strict=True)


@pytest.mark.parametrize("stage", ["extraction", "global"])
def test_invented_sources_rejected_and_not_cached(compact, stage):
    h = compact
    if stage == "extraction":
        h.values[stage]["requirements"][0]["source_ids"] = ["S999"]
    else:
        h.values[stage]["findings"][0]["evidence"][0]["source_id"] = "S999"
    result = h.service.run(h.request)
    assert result.status == "partial"
    assert result.coverage.invalid_evidence_references == 1
    assert any("Unknown" in r.reason for r in result.rejected)
    # Rejecting extraction also makes the mock's stale R2 assessment invalid.
    assert len(h.store.inspect_cache()) == (1 if stage == "extraction" else 2)


def test_bad_quote_and_two_sided_conflict_still_rejected(compact):
    h = compact
    h.settings.intelligence_limits.requests_per_minute = 10
    h.finding["category"] = "contradiction"
    result = h.service.run(h.request)
    assert result.coverage.rejected_findings == 1
    assert "two distinct" in result.rejected[0].reason
    h.finding["category"] = "ambiguity"
    h.finding["evidence"][0]["quote"] = "not in source"
    result = h.service.run(h.request.model_copy(update={"bypass_cache": True}))
    assert not result.findings
    assert "Quotation" in result.rejected[0].reason


def test_batched_blocks_and_atomic_oversize(compact):
    h = compact
    limits = CompactLimits(max_source_blocks=1)
    planned = batches(h.context, "extraction", h.context.sources, limits)
    assert len(planned) == len(h.context.sources)
    assert [s for b in planned for s in b] == h.context.sources
    with pytest.raises(InferenceError, match="intact"):
        batches(h.context, "extraction", [{"t": "x" * 50000}], limits)


def test_output_estimate_splits_assessments(compact):
    inventory = [{"id": str(i), "t": "a"} for i in range(10)]
    planned = batches(
        compact.context, "individual", inventory, CompactLimits(max_expected_output_tokens=512)
    )
    assert all(len(batch) <= 2 for batch in planned)
    assert sum(map(len, planned)) == 10


def test_truncation_partial_persistence_resume_only_unfinished(compact):
    h = compact
    good = h.values["individual"]
    h.values["individual"] = response(good, "MAX_TOKENS")
    first = h.service.run(h.request)
    assert first.status == "partial"
    assert len(first.requirements) == 2
    assert len(first.batch_checkpoints) == 1
    assert len(h.store.get(first.analysis_id).requirements) == 2
    assert len(h.store.inspect_cache()) == 1
    assert first.context_manifest["unfinished_batches"]
    # Remove shared response cache: successful extraction must still resume from the checkpoint.
    with h.store.connection() as db:
        db.execute("DELETE FROM cache")
    h.values["individual"] = good
    h.request = h.request.model_copy(update={"resume_id": first.analysis_id, "max_requests": 4})
    # Trusted budget also must explicitly permit the fourth cumulative synthetic attempt.
    h.settings.intelligence_limits.max_requests_per_analysis = 4
    second = h.service.run(h.request)
    assert second.status == "completed"
    assert [c[0] for c in h.calls] == ["extraction", "individual", "individual", "global"]
    assert "checkpoint_reuse" in second.execution_provenance
    assert not second.context_manifest["unfinished_batches"]


def test_resume_keeps_cumulative_request_budget(compact):
    h = compact
    h.values["individual"] = response({}, "MAX_TOKENS")
    first = h.service.run(h.request)
    second = h.service.run(h.request.model_copy(update={"resume_id": first.analysis_id}))
    assert len(h.calls) == 3
    assert second.metrics.live_attempts == 1
    third = h.service.run(h.request.model_copy(update={"resume_id": first.analysis_id}))
    assert len(h.calls) == 3
    assert third.metrics.requests[-1].error_category == "analysis_request_budget"


def test_valid_cache_only_replay_no_sdk(compact):
    h = compact
    first = h.service.run(h.request)
    h.factory.reset_mock()
    second = h.service.run(
        h.request.model_copy(update={"mode": "cache_only", "authorize_live": False})
    )
    assert second.status == "completed"
    assert second.metrics.cache_hits == 3
    assert second.metrics.live_attempts == 0
    assert second.requirements == first.requirements
    assert second.findings == first.findings
    h.factory.assert_not_called()


def test_fixture_does_not_enter_provider_cache(compact):
    h = compact
    h.gemini.fixtures = lambda stage, _: h.values[stage.removeprefix("compact_")]
    result = h.service.run(
        h.request.model_copy(update={"mode": "fixture", "authorize_live": False})
    )
    assert result.status == "completed"
    assert result.metrics.fixture_replays == 3
    assert not h.store.inspect_cache()
    assert all(r.extraction_method == "fixture_replay" for r in result.requirements)
    h.factory.assert_not_called()


def test_live_gate_blocks_before_sdk(compact):
    h = compact
    h.settings.compact_limits.live_enabled = False
    result = h.service.run(h.request)
    assert result.metrics.live_attempts == 0
    assert result.metrics.requests[0].error_category == "live_validation_gate"
    h.factory.assert_not_called()


def test_preflight_no_client_store_secret_or_live_call(compact):
    h = compact
    p = preflight(h.parsed.content, h.settings)
    assert p["live_requests"] == 0
    assert p["estimated_request_count"] == 3
    assert not p["requirements_known"]
    assert p["requests"][0]["thinking_budget"] == 256
    assert "synthetic-stage3a-secret" not in json.dumps(p)
    assert not h.store.inspect_cache()
    h.factory.assert_not_called()


@pytest.mark.parametrize(
    "kwargs", [{"extraction_thinking": -1}, {"global_thinking": 24577}, {"global_thinking": 8192}]
)
def test_thinking_validation(kwargs):
    with pytest.raises(ValidationError):
        CompactLimits(**kwargs)


def test_task_configuration_and_cache_identity(compact):
    h = compact
    keys = []
    for budget in (256, 512):
        h.settings.compact_limits.extraction_thinking = budget
        system, content, generation, estimate = h.gemini.prepare(
            "compact_extraction", h.context.payload(), CompactExtraction, "ru"
        )
        assert generation["thinking_config"]["thinking_budget"] == budget
        assert estimate > 0
        assert "synthetic-stage3a-secret" not in system + content
        keys.append(
            cache_identity(
                h.parsed.content,
                "compact_extraction",
                h.context.payload(),
                "ru",
                CompactExtraction,
                "gemini-2.5-flash",
                {"api_version": "v1beta", "parameters": generation},
            )
        )
    assert keys[0] != keys[1]
    h.service.run(h.request)
    options = h.factory.call_args.kwargs["http_options"]
    assert options.retry_options.attempts == 1
    assert options.timeout == 120000
    assert options.api_version == "v1beta"


@pytest.mark.parametrize("status", [400, 403, 429, 500])
def test_real_sdk_serialization_single_attempt_offline(compact, status):
    h = compact
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        assert request.url.path.endswith("/models/gemini-2.5-flash:generateContent")
        return httpx2.Response(
            status,
            json={
                "error": {
                    "code": status,
                    "status": "INVALID_ARGUMENT",
                    "message": "synthetic-stage3a-secret invalid synthetic request",
                }
            },
        )

    def factory(**kw):
        kw["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kw)

    h.gemini.client_factory = factory
    result = h.service.run(h.request)
    assert len(bodies) == 1
    # SDK 3.6.1 serializes the nested protobuf field in snake_case; both SDK
    # validation and this assertion use the installed contract, not guessed casing.
    thinking = types.ThinkingConfig.model_validate(bodies[0]["generationConfig"]["thinkingConfig"])
    assert thinking.thinking_budget == 256
    assert bodies[0]["generationConfig"]["responseMimeType"] == "application/json"
    assert "responseJsonSchema" in bodies[0]["generationConfig"]
    assert result.metrics.live_attempts == 1  # One intercepted attempt; zero external traffic.
    assert not result.metrics.token_usage_complete
    assert result.metrics.requests[0].total_tokens is None
    assert "synthetic-stage3a-secret" not in result.model_dump_json()
    assert not h.store.inspect_cache()


def test_criteria_order_preserved(compact):
    compact.settings.intelligence_limits.quality_criteria = list(reversed(list(QualityCriterion)))
    result = compact.service.run(compact.request)
    assert [c.criterion for c in result.assessments[0].criteria] == list(
        reversed(list(QualityCriterion))
    )


@pytest.mark.parametrize("finish", ["SAFETY", "RECITATION", "OTHER"])
def test_nonstop_response_is_not_a_completed_batch(compact, finish):
    h = compact
    h.values["extraction"] = response(h.extraction, finish)
    result = h.service.run(h.request)
    assert result.status == "failed"
    assert not result.requirements
    assert not result.batch_checkpoints
    assert not h.store.inspect_cache()
    assert result.metrics.requests[0].finish_reasons == [finish]


@pytest.mark.parametrize("model", ["gemini-2.5-flash-lite", "gemini-3.5-flash-lite", None])
def test_no_silent_model_switch_or_unverified_identity(compact, model):
    h = compact
    value = response(h.extraction)
    value.model_version = model
    h.values["extraction"] = value
    result = h.service.run(h.request)
    assert result.status == "failed"
    assert result.metrics.requests[0].error_category in {"model_mismatch", "model_identity_missing"}
    assert not result.requirements
    assert not h.store.inspect_cache()


def test_changed_prompt_context_language_invalidate_cache(compact, monkeypatch):
    from app.services import compact_context, compact_prompts

    h = compact
    first = h.service.run(h.request)
    assert first.status == "completed"
    for target, name, value in [
        (compact_context, "VERSION", "changed-context"),
        (compact_prompts, "VERSION", "changed-prompt"),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(target, name, value)
            result = h.service.run(h.request.model_copy(update={"mode": "cache_only"}))
            assert result.metrics.requests[0].error_category == "cache_miss"
    result = h.service.run(
        h.request.model_copy(update={"mode": "cache_only", "output_language": "en"})
    )
    assert result.metrics.requests[0].error_category == "cache_miss"
    assert len(h.calls) == 3


def test_corrupt_checkpoint_requires_cache_or_unfinished_work(compact):
    h = compact
    first = h.service.run(h.request)
    checkpoint = next(iter(first.batch_checkpoints.values()))
    checkpoint["response"]["requirements"][0]["statement"] = "Corrupt"
    h.store.save(first)
    with h.store.connection() as db:
        db.execute("DELETE FROM cache")
    result = h.service.run(
        h.request.model_copy(update={"resume_id": first.analysis_id, "mode": "cache_only"})
    )
    assert result.status == "partial"
    assert result.metrics.requests[0].error_category == "cache_miss"
    assert result.requirements == first.requirements  # Retain previous grounded checkpoint data.
    assert "checkpoint_reuse" in result.execution_provenance
    assert len(h.calls) == 3


def test_preflight_marks_budget_and_oversize_blockers(compact):
    h = compact
    h.settings.compact_limits.max_source_blocks = 1
    result = preflight(h.parsed.content, h.settings)
    assert result["estimated_request_count"] > 3
    assert any("analysis budget" in b for b in result["blockers"])
    h.settings.intelligence_limits.max_input_characters = 2000
    result = preflight(h.parsed.content, h.settings)
    assert any("character" in b for b in result["blockers"])
    h.factory.assert_not_called()


def test_unknown_requirement_and_foreign_source_fail(compact):
    h = compact
    h.finding["requirement_ids"] = ["R999"]
    result = h.service.run(h.request)
    assert result.coverage.rejected_findings == 1
    foreign = parse_document(b"Different document content.", "foreign.txt").content
    with pytest.raises(ValueError):
        h.context.resolve(foreign.blocks[0].source.source_id, set(h.context.references))


def test_cli_preflight_with_actual_inventory_and_cumulative_budget(compact, monkeypatch):
    from app.services import analysis_cli

    h = compact
    result = h.service.run(h.request)
    artifact = h.tmp_path / "parsed.json"
    artifact.write_text(h.parsed.model_dump_json(), encoding="utf-8")
    output = h.tmp_path / "preflight.json"
    monkeypatch.setattr(analysis_cli, "Settings", lambda: h.settings)
    assert (
        analysis_cli.main(
            [
                "preflight",
                str(artifact),
                "--analysis-id",
                result.analysis_id,
                "--output",
                str(output),
            ]
        )
        == 0
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["requirements_known"]
    assert report["prior_attempts"] == 3
    assert report["estimated_remaining_request_count"] == 2
    assert report["remaining_request_budget"] == 0
    assert report["blockers"]
    assert len(h.calls) == 3
