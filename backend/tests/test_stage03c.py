"""Synthetic/intercepted Stage 3C regression only; ZERO external provider requests."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx2
import pytest
from app.core.config import Settings
from app.document_processing.engine import parse_document
from app.document_processing.evidence import validate_reference
from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.schemas.intelligence import AnalysisRequest
from app.schemas.investigations import InvestigationRequest
from app.services.gemini import cache_identity
from app.services.pilot_integration import PilotInvestigationReuse
from app.services.pilot_intelligence import (
    PHASES,
    PilotContext,
    PilotGeminiService,
    PilotIntelligenceService,
    PilotStore,
    phase_valid,
    pilot_preflight,
)
from google import genai

from scripts.validate_stage03c import usage

TEXT = (
    b"# SYNTHETIC pilot\n\n## Requirements\n\nREQ-1: The amount shall stay below 10.\n\n"
    b"REQ-2: The amount shall stay below 20.\n\n## Other\n\nUnselected context.\n"
)


def harness(tmp_path):
    parsed = parse_document(TEXT, "synthetic-pilot.md")
    documents = SimpleNamespace(get=lambda identity: parsed)
    settings = Settings(
        _env_file=None,
        app_env="test",
        gemini_api_key="synthetic-stage03c-not-a-key",
        intelligence_storage_root=tmp_path / "isolated",
    )
    settings.compact_limits.live_enabled = True
    store = PilotStore(settings.intelligence_storage_root, settings.intelligence_limits)
    return parsed, documents, settings, store


def fixture_response(stage, payload):
    if stage == "compact_extraction":
        sources = [s for s in payload["sources"] if s["k"] == "paragraph"]
        return dict(
            requirements=[
                dict(
                    original_id=f"REQ-{i + 1}",
                    source_ids=[s["id"]],
                    statement=s["t"],
                    category="functional",
                    origin="explicit",
                    uncertainty=[],
                )
                for i, s in enumerate(sources)
            ],
            descriptive_source_ids=[],
            limitations=["SYNTHETIC response"],
        )
    if stage == "compact_individual":
        return dict(
            assessments=[
                dict(
                    requirement_id=r["id"],
                    outcomes=["satisfied"] * len(payload["criteria"]),
                    issue_reasons={},
                )
                for r in payload["requirements"]
            ],
            findings=[],
            limitations=[],
        )
    return dict(
        findings=[],
        reviewed_section_ids=[h["id"] for h in payload["headings"]],
        limitations=[],
        clarification_questions=[],
    )


def seed_isolated_cache(document, provider, stage, payload, schema):
    _, _, generation, _ = provider.prepare("compact_" + stage, payload, schema, "ru")
    key = cache_identity(
        document,
        "compact_" + stage,
        payload,
        "ru",
        schema,
        provider.settings.gemini_model,
        {"api_version": "v1beta", "parameters": generation},
    )
    provider.store.put_cache(key, fixture_response("compact_" + stage, payload))


def seed_all(parsed, settings, store):
    context = PilotContext(parsed.content)

    def forbidden(**kwargs):
        raise AssertionError("Cache-only never initializes SDK")

    provider = PilotGeminiService(settings, store, client_factory=forbidden)
    seed_isolated_cache(
        parsed.content, provider, "extraction", context.payload(), CompactExtraction
    )
    documents = SimpleNamespace(get=lambda identity: parsed)
    request = AnalysisRequest(
        document_id=parsed.content.document_id, mode="cache_only", transport_profile="compact"
    )
    first = PilotIntelligenceService(documents, store, provider, phase="extraction").run(request)
    adapter = PilotIntelligenceService(documents, store, provider)
    adapter.context = context
    inventory = adapter._inventory(first)
    selected = {a for r in inventory for a in r["s"]}
    payload = context.payload([s for s in context.sources if s["id"] in selected], inventory)
    payload["criteria"] = [c.value for c in settings.intelligence_limits.quality_criteria]
    seed_isolated_cache(parsed.content, provider, "individual", payload, CompactIndividual)
    seed_isolated_cache(
        parsed.content, provider, "global", context.payload(requirements=inventory), CompactGlobal
    )
    return provider, request


def test_selection_intact_original_sources_and_explicit_exclusions(tmp_path):
    parsed, _, _, _ = harness(tmp_path)
    context = PilotContext(parsed.content)
    assert len(context.sources) == 4
    assert context.manifest["scope"] == "partial_document"
    assert context.manifest["included_block_count"] + context.manifest[
        "excluded_block_count"
    ] == len(parsed.content.blocks)
    assert "Unselected" not in json.dumps(context.payload())
    for s in context.sources:
        assert s["t"] == validate_reference(parsed.content, context.references[s["id"]])
    with pytest.raises(ValueError):
        context.resolve("S999", set(context.references))


def test_official_selection_by_structure_preserves_eight_blocks():
    from pathlib import Path

    from app.schemas.documents import ParsedDocument

    parsed = ParsedDocument.model_validate_json(
        Path("docs/artifacts/official-sample.parsed.json").read_bytes()
    )
    context = PilotContext(parsed.content)
    assert context.manifest["included_block_count"] == 8
    assert context.manifest["excluded_block_count"] == 116
    assert len(context.sources) == len(context.references)
    assert sum(s["k"] != "heading" for s in context.sources) == 4
    assert all(
        context.resolve(s["id"], set(context.references)).quote == s["t"] for s in context.sources
    )


def test_preflight_planning_is_not_extracted_inventory(tmp_path):
    parsed, _, settings, _ = harness(tmp_path)
    report = pilot_preflight(parsed.content, settings)
    assert not report["blockers"] and report["planned_request_count"] == 3
    assert report["review_inventory"] == "planning_placeholder_only"
    assert report["provider_quota_remaining"] == "unknown"
    assert report["automatic_retries"] == 0
    report = pilot_preflight(parsed.content, settings, completed=["extraction"], prior_attempts=2)
    assert report["blockers"] and report["available_local_request_budget"] == 1


def test_actual_inventory_cannot_be_truncated_to_fit_budget(tmp_path):
    parsed, _, settings, _ = harness(tmp_path)
    context = PilotContext(parsed.content)
    inventory = [
        dict(
            id=f"R{i}",
            original_id=None,
            t="valid",
            c="functional",
            origin="explicit",
            s=[context.sources[-1]["id"]],
        )
        for i in range(65)
    ]
    report = pilot_preflight(
        parsed.content, settings, inventory, completed=["extraction"], prior_attempts=1
    )
    assert report["blockers"] and report["review_inventory"] == "actual_validated"


@pytest.mark.parametrize("code", [400, 429, 503])
def test_installed_sdk_error_has_one_intercepted_post_no_retry(tmp_path, code):
    parsed, documents, settings, store = harness(tmp_path)
    calls = []

    def handle(request):
        calls.append(request)
        return httpx2.Response(
            code,
            json={
                "error": {"code": code, "status": "UNAVAILABLE", "message": "SYNTHETIC SDK failure"}
            },
        )

    def client_factory(**kwargs):
        assert kwargs["http_options"].api_version == "v1beta"
        assert kwargs["http_options"].retry_options.attempts == 1
        kwargs["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kwargs)

    provider = PilotGeminiService(settings, store, client_factory=client_factory)
    result = PilotIntelligenceService(documents, store, provider, phase="extraction").run(
        AnalysisRequest(
            document_id=parsed.content.document_id,
            transport_profile="compact",
            mode="live",
            authorize_live=True,
            max_requests=1,
        )
    )
    assert len(calls) == 1 and calls[0].method == "POST"
    assert "/v1beta/" in str(calls[0].url)
    assert not phase_valid(result, "extraction") and not result.requirements
    assert not store.inspect_cache()
    assert len(result.metrics.requests) == 1 and result.metrics.requests[0].http_status == code


def test_lifetime_budget_includes_failed_attempts_across_analysis_ids(tmp_path):
    _, _, _, store = harness(tmp_path)
    with store.connection() as db:
        for i in range(3):
            db.execute(
                "INSERT INTO usage VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(i),
                    "old" + str(i),
                    datetime.now(UTC).timestamp(),
                    "live",
                    "compact_extraction",
                    "failed",
                    0,
                    None,
                ),
            )
    assert (
        store.reserve("new", "different-analysis", "compact_global", 1, 30)
        == "stage03c_lifetime_attempt_budget"
    )


def test_valid_cached_replay_stable_ids_and_partial_document_status(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider, request = seed_all(parsed, settings, store)
    result = PilotIntelligenceService(documents, store, provider).run(request)
    replay = PilotIntelligenceService(documents, store, provider).run(request)
    assert all(phase_valid(result, phase) for phase in PHASES)
    assert result.status == replay.status == "partial"
    assert result.metrics.cache_hits == replay.metrics.cache_hits == 3
    assert result.requirements == replay.requirements and result.findings == replay.findings
    assert result.coverage.total_source_blocks > len(result.context_manifest["included"])
    assert result.context_manifest["scope"] == "partial_document"
    assert store.usage()["requests_attempted"] == 0


def test_successful_partial_checkpoint_survives_missing_dependent_cache(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider, request = seed_all(parsed, settings, store)
    first = PilotIntelligenceService(documents, store, provider, phase="extraction").run(request)
    with store.connection() as db:
        db.execute("DELETE FROM cache")
    resumed = PilotIntelligenceService(documents, store, provider).run(
        request.model_copy(update={"resume_id": first.analysis_id})
    )
    assert resumed.requirements == first.requirements and phase_valid(resumed, "extraction")
    assert not phase_valid(resumed, "individual") and "global" not in resumed.completed_steps
    assert "checkpoint_reuse" in resumed.execution_provenance


def test_native_langgraph_import_has_actual_events_no_provider_calls(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider, request = seed_all(parsed, settings, store)
    source = PilotIntelligenceService(documents, store, provider).run(request)
    investigation = PilotInvestigationReuse(documents, store, provider, source).run(
        InvestigationRequest(
            document_id=parsed.content.document_id, mode="cache_only", max_requests=0
        )
    )
    assert investigation.analysis.requirements == source.requirements
    assert investigation.status == "partial" and investigation.usage.live_attempts == 0
    assert any(e.node == "challenger" for e in investigation.events)
    assert any(e.kind == "persisted_phase_reused" for e in investigation.events)
    assert all(
        c.input_provenance == ("persisted_pilot_phase_reuse",) for c in investigation.contributions
    )
    assert investigation.coverage.independent_model_opinions == 0


def test_synthetic_fixture_never_populates_live_cache(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider = PilotGeminiService(settings, store, fixtures=fixture_response)
    result = PilotIntelligenceService(documents, store, provider).run(
        AnalysisRequest(
            document_id=parsed.content.document_id, transport_profile="compact", mode="fixture"
        )
    )
    assert result.requirements and not store.inspect_cache()
    assert all(r.extraction_method == "fixture_replay" for r in result.requirements)


def test_empty_extraction_is_not_cached_or_allowed_downstream(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider = PilotGeminiService(
        settings,
        store,
        fixtures=lambda stage, payload: dict(
            requirements=[], descriptive_source_ids=[], limitations=[]
        ),
    )
    result = PilotIntelligenceService(documents, store, provider, phase="extraction").run(
        AnalysisRequest(
            document_id=parsed.content.document_id, transport_profile="compact", mode="fixture"
        )
    )
    assert not phase_valid(result, "extraction") and not result.batch_checkpoints
    assert not store.inspect_cache()


def test_unknown_usage_is_nullable_and_not_zero(tmp_path, monkeypatch):
    import scripts.validate_stage03c as runner

    _, _, _, store = harness(tmp_path)
    monkeypatch.setattr(runner, "LEDGER", tmp_path)
    with store.connection() as db:
        db.execute(
            "INSERT INTO usage VALUES (?,?,?,?,?,?,?,?)",
            ("failed", "test", 0, "live", "compact_extraction", "failed", 0, None),
        )
    snapshot = usage(store)
    assert snapshot["reported_token_subtotals"]["total_tokens"] is None
    assert not snapshot["token_usage_complete"]
