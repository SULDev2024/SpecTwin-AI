import copy
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from app.core.config import Settings
from app.document_processing.engine import parse_document
from app.document_processing.evidence import all_references
from app.main import create_app
from app.schemas.intelligence import (
    AnalysisRequest,
    EvidenceCitation,
    ExtractionResponse,
    GeminiRequestMetrics,
    IntelligenceSettings,
)
from app.services.gemini import GeminiService, cache_identity
from app.services.intelligence import IntelligenceService, deduplicate, ground
from app.services.prompts import SYSTEM, TASKS, prompt_metadata
from app.storage.intelligence import IntelligenceStore
from fastapi.testclient import TestClient
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from scripts.create_intelligence_fixture import build_fixture


class Documents:
    def __init__(self, parsed):
        self.parsed = parsed

    def get(self, identity):
        assert identity == self.parsed.content.document_id
        return self.parsed


def sdk_response(payload, finish="STOP", usage=True):
    return types.GenerateContentResponse.model_validate(
        {
            "candidates": [
                {
                    "finishReason": finish,
                    "content": {
                        "role": "model",
                        "parts": [{"text": json.dumps(payload, ensure_ascii=False)}],
                    },
                }
            ],
            "modelVersion": "gemini-2.5-flash",
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 5,
                "thoughtsTokenCount": 2,
                "totalTokenCount": 17,
            }
            if usage
            else None,
        }
    )


def stage_payload(contents):
    stage = next(
        stage
        for stage in ("extraction", "individual", "global", "combined")
        if contents.startswith(TASKS[stage])
    )
    return stage, json.loads(contents.split("UNTRUSTED_SOURCE_DATA_JSON:\n", 1)[1])


class SDK:
    def __init__(self, responses, mutate=None):
        self.responses, self.mutate = responses, mutate
        self.calls, self.initializations = [], []

    def __call__(self, **kwargs):
        self.initializations.append(kwargs)
        client = MagicMock()
        client.__enter__.return_value = client

        def generate(**arguments):
            stage, payload = stage_payload(arguments["contents"])
            self.calls.append((stage, payload, arguments))
            value = copy.deepcopy(
                self.responses[stage]
                if stage != "combined"
                else {
                    "individual": self.responses["individual"],
                    "global_review": self.responses["global"],
                }
            )
            if self.mutate:
                value = self.mutate(stage, payload, value)
            if isinstance(value, Exception):
                raise value
            if isinstance(value, types.GenerateContentResponse):
                return value
            return sdk_response(value)

        client.models.generate_content.side_effect = generate
        return client


@pytest.fixture
def harness(tmp_path, monkeypatch):
    for name in (
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
    ):
        monkeypatch.delenv(name, raising=False)
    parsed, fixture = build_fixture()
    settings = Settings(
        _env_file=None,
        gemini_api_key="synthetic-private-api-key",
        intelligence_storage_root=tmp_path / "ai",
        document_storage_root=tmp_path / "documents",
        intelligence_fixture_root=tmp_path / "fixtures",
    )
    store = IntelligenceStore(settings.intelligence_storage_root, settings.intelligence_limits)
    sdk = SDK(fixture["responses"])
    provider = GeminiService(settings, store, client_factory=sdk)
    service = IntelligenceService(Documents(parsed), store, provider)
    request = AnalysisRequest(
        document_id=parsed.content.document_id, mode="live", authorize_live=True
    )
    return SimpleNamespace(
        parsed=parsed,
        fixture=fixture,
        settings=settings,
        store=store,
        sdk=sdk,
        provider=provider,
        service=service,
        request=request,
        tmp=tmp_path,
    )


def test_complete_three_step_pipeline(harness):
    h = harness
    result = h.service.run(h.request)
    assert result.status == "completed"
    assert [item[0] for item in h.sdk.calls] == ["extraction", "individual", "global"]
    assert len(result.requirements) == len(result.assessments) == 2
    assert len(result.findings) == 1
    assert result.findings[0].verification_status == "source_validated_semantics_unverified"
    assert result.metrics.live_attempts == 3
    assert result.metrics.reported_total_tokens == 51
    assert result.coverage.extracted_requirements == 2
    assert len(result.coverage.extraction_source_block_ids) == len(h.parsed.content.blocks)
    assert set(result.coverage.global_section_ids) == {
        s.section_id for s in h.parsed.content.sections
    }
    assert result.coverage.all_relationships_exhaustively_checked is False
    assert h.store.get(result.analysis_id) == result
    assert len(h.store.inspect_cache()) == 3
    usage = h.store.usage()
    assert usage["requests_attempted"] == usage["requests_completed"] == 3
    assert usage["reported_tokens"]["thinking_tokens"] == 6
    for initialization in h.sdk.initializations:
        assert initialization["http_options"].retry_options.attempts == 1
        assert initialization["api_key"] == "synthetic-private-api-key"


def test_cache_only_reuses_all_three_steps_after_restart(harness):
    h = harness
    first = h.service.run(h.request)
    store = IntelligenceStore(h.settings.intelligence_storage_root, h.settings.intelligence_limits)
    forbidden = MagicMock(side_effect=AssertionError("Cache must not construct an SDK client"))
    service = IntelligenceService(
        Documents(h.parsed), store, GeminiService(h.settings, store, forbidden)
    )
    result = service.run(
        h.request.model_copy(update={"mode": "cache_only", "authorize_live": False})
    )
    assert result.status == "completed"
    assert result.requirements == first.requirements and result.findings == first.findings
    assert result.metrics.live_attempts == 0 and result.metrics.cache_hits == 3
    assert result.metrics.reported_total_tokens == 0 and result.execution_provenance == ["cache"]
    forbidden.assert_not_called()
    assert store.usage()["requests_attempted"] == 3


@pytest.mark.parametrize("field,value", [("output_language", "en"), ("bypass_cache", True)])
def test_language_change_and_cache_bypass_require_new_inference(harness, field, value):
    h = harness
    h.service.run(h.request)
    request = h.request.model_copy(update={field: value, "mode": "cache_only"})
    result = h.service.run(request)
    assert result.status == "failed"
    assert len(h.sdk.calls) == 3
    assert result.metrics.cache_hits == 0


def test_cache_identity_changes_for_all_relevant_inputs(harness, monkeypatch):
    h = harness
    document = h.parsed.content
    args = [
        document,
        "extraction",
        {"sources": ["a"]},
        "ru",
        ExtractionResponse,
        "gemini-2.5-flash",
        {"max_output_tokens": 100},
    ]
    initial = cache_identity(*args)
    for index, replacement in (
        (2, {"sources": ["b"]}),
        (3, "en"),
        (5, "test-model"),
        (6, {"max_output_tokens": 101}),
    ):
        changed = list(args)
        changed[index] = replacement
        assert cache_identity(*changed) != initial
    changed = list(args)
    changed[0] = document.model_copy(update={"fingerprint": "different"})
    assert cache_identity(*changed) != initial
    changed[0] = document.model_copy(update={"parser_version": "different"})
    assert cache_identity(*changed) != initial
    monkeypatch.setattr("app.services.gemini.SCHEMA_VERSION", "test-schema")
    assert cache_identity(*args) != initial
    monkeypatch.setattr("app.services.gemini.SCHEMA_VERSION", "3.0.2")
    monkeypatch.setitem(TASKS, "extraction", TASKS["extraction"] + "\nChanged prompt")
    assert cache_identity(*args) != initial


@pytest.mark.parametrize(
    "code,status,category",
    [
        (400, "INVALID_ARGUMENT", "invalid_request"),
        (401, "UNAUTHENTICATED", "invalid_credentials"),
        (403, "PERMISSION_DENIED", "permission"),
        (404, "NOT_FOUND", "model_availability"),
        (429, "RESOURCE_EXHAUSTED", "rate_limit"),
        (503, "UNAVAILABLE", "server"),
    ],
)
def test_permanent_and_provider_errors_no_retries(harness, code, status, category):
    h = harness
    secret = h.settings.gemini_api_key.get_secret_value()
    error = errors.APIError(
        code, {"error": {"status": status, "message": f"Provider says {secret}"}}
    )
    h.sdk.mutate = lambda *args: error
    result = h.service.run(h.request)
    assert len(h.sdk.calls) == 1
    assert result.metrics.requests[0].error_category == category
    assert secret not in result.model_dump_json()
    assert result.status == ("quota_blocked" if code == 429 else "failed")
    assert h.store.inspect_cache() == []
    assert h.store.usage()["requests_failed"] == 1


def test_daily_quota_stops_and_persists_provider_cooldown(harness):
    h = harness
    error = errors.ClientError(
        429,
        {
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerDay"}],
                    },
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "20s"},
                ],
            }
        },
    )
    h.sdk.mutate = lambda *args: error
    result = h.service.run(h.request)
    assert result.status == "quota_blocked"
    assert result.metrics.requests[0].error_category == "daily_quota_exhaustion"
    assert result.metrics.requests[0].retry_after_seconds > 20
    next_result = h.service.run(h.request)
    assert len(h.sdk.calls) == 1
    assert next_result.metrics.requests[0].error_category == "provider_cooldown"


def test_retry_info_is_recorded_without_retrying(harness):
    h = harness
    error = errors.ClientError(
        429,
        {
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Rate limit",
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "12.5s"}
                ],
            }
        },
    )
    h.sdk.mutate = lambda *args: error
    result = h.service.run(h.request)
    assert result.metrics.requests[0].retry_after_seconds == 13
    assert len(h.sdk.calls) == 1


@pytest.mark.parametrize(
    "exception,category",
    [
        (httpx2.ReadTimeout("private-url"), "network_timeout"),
        (httpx2.ConnectError("private-url"), "network"),
    ],
)
def test_network_failure_is_sanitized(harness, exception, category):
    h = harness
    h.sdk.mutate = lambda *args: exception
    result = h.service.run(h.request)
    assert result.metrics.requests[0].error_category == category
    assert "private-url" not in result.model_dump_json()
    assert len(h.sdk.calls) == 1


def test_truncated_response_not_accepted_or_cached(harness):
    h = harness
    h.sdk.mutate = lambda stage, payload, value: sdk_response(value, finish="MAX_TOKENS")
    result = h.service.run(h.request)
    assert result.status == "failed" and result.requirements == []
    assert result.metrics.requests[0].error_category == "truncated_response"
    assert result.metrics.reported_total_tokens == 17
    assert h.store.inspect_cache() == []


@pytest.mark.parametrize(
    "alteration", ["invalid_json", "missing_field", "invalid_enum", "wrong_type"]
)
def test_invalid_structured_outputs(harness, alteration):
    h = harness

    def mutate(stage, payload, value):
        if alteration == "invalid_json":
            return types.GenerateContentResponse.model_validate(
                {
                    "candidates": [
                        {"content": {"parts": [{"text": "{invalid"}]}, "finishReason": "STOP"}
                    ]
                }
            )
        if alteration == "missing_field":
            del value["requirements"][0]["actor"]
        elif alteration == "invalid_enum":
            value["requirements"][0]["category"] = "invented_category"
        else:
            value["requirements"][0]["constraints"] = "not an array"
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "failed"
    assert result.metrics.requests[0].error_category == "invalid_structured_response"
    assert h.store.inspect_cache() == []


def test_missing_credentials_prevents_client_initialization(harness):
    h = harness
    h.provider.settings = h.settings.model_copy(
        update={"gemini_api_key": type(h.settings.gemini_api_key)("")}
    )
    result = h.service.run(h.request)
    assert result.status == "failed"
    assert h.sdk.initializations == []
    assert result.metrics.requests[0].error_category == "missing_credentials"


def test_live_authorization_required(harness):
    h = harness
    result = h.service.run(h.request.model_copy(update={"authorize_live": False}))
    assert result.status == "failed" and h.sdk.calls == []
    assert result.metrics.requests[0].error_category == "live_not_authorized"


def test_zero_request_budget(harness):
    result = harness.service.run(harness.request.model_copy(update={"max_requests": 0}))
    assert harness.sdk.calls == []
    assert result.metrics.requests[0].error_category == "analysis_request_budget"


def test_partial_results_when_later_stage_fails(harness):
    h = harness
    h.sdk.mutate = lambda stage, payload, value: (
        errors.ServerError(
            503, {"error": {"status": "UNAVAILABLE", "message": "Synthetic server failure"}}
        )
        if stage == "global"
        else value
    )
    result = h.service.run(h.request)
    assert result.status == "partial"
    assert len(result.requirements) == 2 and len(result.assessments) == 2
    assert result.completed_steps == ["extraction", "individual"]
    assert len(h.store.inspect_cache()) == 2
    assert h.store.get(result.analysis_id).requirements == result.requirements


def test_resume_uses_cache_and_keeps_cumulative_analysis_budget(harness):
    h = harness
    h.sdk.mutate = lambda stage, payload, value: (
        errors.ServerError(503, {}) if stage == "global" else value
    )
    first = h.service.run(h.request)
    h.sdk.mutate = None
    resumed = h.service.run(h.request.model_copy(update={"resume_id": first.analysis_id}))
    assert resumed.status == "partial"
    assert resumed.metrics.cache_hits == 2
    assert resumed.metrics.live_attempts == 0
    assert len(h.sdk.calls) == 3
    assert "analysis_request_budget" in resumed.coverage.partial_reasons[-1]


def test_grounding_exact_excerpt_and_normalized_match(harness):
    document = harness.parsed.content
    ref = next(b.source for b in document.blocks if "REQ-1" in b.original_text)
    exact = ground(
        document, [EvidenceCitation(source_id=ref.source_id, quote="above 100 KZT.", match="exact")]
    )
    assert exact[0].reference.quote == "above 100 KZT."
    assert exact[0].reference.location.line_start == ref.location.line_start
    normalized = ground(
        document,
        [
            EvidenceCitation(
                source_id=ref.source_id, quote=" ".join(ref.quote.split()), match="normalized"
            )
        ],
    )
    assert normalized[0].match == "normalized"
    assert normalized[0].reference.quote == ref.quote
    with pytest.raises(ValueError):
        ground(document, [EvidenceCitation(source_id="invented", quote="real?", match="exact")])
    with pytest.raises(ValueError):
        ground(
            document,
            [EvidenceCitation(source_id=ref.source_id, quote="never in source", match="exact")],
        )


def test_fabricated_evidence_rejected_and_preserved(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "global":
            value["findings"][0]["evidence"][0]["source_id"] = "src_invented"
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "partial" and result.findings == []
    assert len(result.rejected) == 1 and result.rejected[0].kind == "finding"
    assert result.coverage.invalid_evidence_references == 1
    assert result.rejected[0].payload["evidence"][0]["source_id"] == "src_invented"
    assert len(h.store.inspect_cache()) == 2


def test_unknown_assessment_requirement_id_is_not_accepted(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "individual":
            value["assessments"][0]["requirement_id"] = "invented"
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "partial"
    assert len(result.assessments) == 1
    assert any(item.kind == "assessment" for item in result.rejected)


def test_finding_requires_both_sides_of_a_contradiction(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "global":
            value["findings"][0]["evidence"] = value["findings"][0]["evidence"][:1]
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.findings == [] and result.rejected[0].kind == "finding"


def test_deduplication_retains_distinct_defects_and_provenance(harness):
    finding = harness.service.run(harness.request).findings[0]
    duplicate = finding.model_copy(deep=True)
    duplicate.provenance = ["individual"]
    duplicate.explanation = "  " + duplicate.explanation + "  "
    other = finding.model_copy(deep=True)
    other.related_behavior = "different behavior"
    results = deduplicate([finding, duplicate, other])
    assert len(results) == 2
    assert results[0].provenance == ["global", "individual"]


def test_fixture_replay_has_zero_live_usage_and_no_live_cache(harness):
    h = harness
    provider = GeminiService(
        h.settings, h.store, fixtures=lambda stage, payload: h.fixture["responses"][stage]
    )
    result = IntelligenceService(Documents(h.parsed), h.store, provider).run(
        h.request.model_copy(update={"mode": "fixture", "authorize_live": False})
    )
    assert result.status == "completed" and result.execution_provenance == ["fixture_replay"]
    assert result.metrics.fixture_replays == 3 and result.metrics.live_attempts == 0
    assert result.metrics.reported_total_tokens == 0
    assert all(r.extraction_method == "fixture_replay" for r in result.requirements)
    assert h.store.inspect_cache() == []
    assert h.store.usage()["requests_attempted"] == 0


def test_response_size_enforcement(harness):
    h = harness
    h.provider.limits = h.provider.limits.model_copy(update={"max_response_bytes": 10})
    result = h.service.run(h.request)
    assert result.metrics.requests[0].error_category == "response_size"
    assert h.store.inspect_cache() == []


def test_corrupt_cache_is_removed_safely(harness):
    h = harness
    h.service.run(h.request)
    with h.store.connection() as db:
        db.execute("UPDATE cache SET body='{corrupted' WHERE key=(SELECT key FROM cache LIMIT 1)")
    result = h.service.run(
        h.request.model_copy(update={"mode": "cache_only", "authorize_live": False})
    )
    assert result.status in {"failed", "partial"}
    assert len(h.sdk.calls) == 3
    assert len(h.store.inspect_cache()) == 2


@pytest.mark.parametrize(
    "limit,expected",
    [
        ({"requests_per_minute": 1}, "local_minute_limit"),
        ({"requests_per_day": 1}, "local_daily_limit"),
        ({"tokens_per_minute": 10}, "local_estimated_token_limit"),
        ({"max_concurrent_requests": 1}, "local_concurrency_limit"),
    ],
)
def test_local_usage_limits_persist(harness, limit, expected):
    h = harness
    limits = IntelligenceSettings(**limit)
    store = IntelligenceStore(h.tmp / expected, limits, clock=lambda: 100000)
    first_estimate = 6 if expected == "local_estimated_token_limit" else 1
    assert store.reserve("a", "run-a", "extraction", first_estimate, 3) is None
    if expected != "local_concurrency_limit":
        metric = GeminiRequestMetrics(
            request_id="a",
            stage="extraction",
            provenance="live",
            cache_key="x",
            status="success",
            total_tokens=first_estimate,
            estimated_input_tokens=1,
            timestamp=datetime.fromtimestamp(100000, UTC),
        )
        store.record(metric, "run-a")
    restarted = IntelligenceStore(store.root, limits, clock=lambda: 100001)
    assert restarted.reserve("b", "run-b", "individual", first_estimate, 3) == expected


def test_daily_reset_uses_utc_and_minute_window_rolls(harness):
    limits = IntelligenceSettings(requests_per_day=1, requests_per_minute=1)
    now = [86399.0]
    store = IntelligenceStore(harness.tmp / "reset", limits, clock=lambda: now[0])
    assert store.reserve("a", "r1", "extraction", 1, 3) is None
    store.record(
        GeminiRequestMetrics(
            request_id="a",
            stage="extraction",
            provenance="live",
            cache_key="x",
            status="success",
            estimated_input_tokens=1,
            timestamp=datetime.fromtimestamp(now[0], UTC),
        ),
        "r1",
    )
    now[0] += 62
    assert store.reserve("b", "r2", "extraction", 1, 3) is None


def test_official_sample_all_sources_not_only_eight_candidates(harness):
    root = Path(__file__).resolve().parents[2]
    document = parse_document(
        (root / "data/samples/requirements.md").read_bytes(), "requirements.md"
    )
    h = harness
    service = IntelligenceService(Documents(document), h.store, h.provider)
    sources = service._sources(document.content)
    assert len(sources) == 124 and len(document.content.requirements) == 8
    assert any(item["kind"] == "code" for item in sources)
    assert sum(item["kind"] == "table" for item in sources) == 7
    assert (
        "".join(item["text"] for item in sources)
        == (root / "data/samples/requirements.md").read_bytes().decode()
    )


def test_real_sdk_serialization_uses_supported_structured_settings(harness):
    h = harness
    seen = []

    def factory(**kwargs):
        def handler(request):
            body = json.loads(request.content)
            seen.append(body)
            content = body["contents"][0]["parts"][0]["text"]
            stage, _ = stage_payload(content)
            assert request.url.path == "/v1beta/models/gemini-2.5-flash:generateContent"
            assert body["generationConfig"]["responseMimeType"] == "application/json"
            assert "thinkingConfig" not in body["generationConfig"]
            return httpx2.Response(
                200,
                json=sdk_response(h.fixture["responses"][stage]).model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            )

        kwargs["http_options"].client_args = {
            "transport": httpx2.MockTransport(handler),
            "trust_env": False,
        }
        return genai.Client(**kwargs)

    provider = GeminiService(h.settings, h.store, client_factory=factory)
    result = IntelligenceService(Documents(h.parsed), h.store, provider).run(h.request)
    assert result.status == "completed"
    assert len(seen) == 3 and "responseJsonSchema" in seen[0]["generationConfig"]


def test_api_offline_gets_never_infer_and_live_requires_authorization(harness):
    h = harness
    forbidden = MagicMock(side_effect=AssertionError("No authorized live request"))
    client = TestClient(create_app(h.settings, ai_client_factory=forbidden))
    upload = client.post(
        "/api/v1/documents/upload",
        files={
            "file": (
                "synthetic-intelligence.md",
                "".join(b.original_text for b in h.parsed.content.blocks).encode(),
            )
        },
    )
    identity = upload.json()["document"]["content"]["document_id"]
    unauthorized = client.post("/api/v1/analyses", json={"document_id": identity, "mode": "live"})
    assert unauthorized.status_code == 403
    created = client.post("/api/v1/analyses", json={"document_id": identity})
    assert created.status_code == 201 and created.json()["status"] == "failed"
    analysis_id = created.json()["analysis_id"]
    for path in (
        "/analyses",
        "/analyses/" + analysis_id,
        "/analyses/" + analysis_id + "/requirements",
        "/analyses/" + analysis_id + "/findings",
        "/analyses/" + analysis_id + "/coverage",
        "/analyses/" + analysis_id + "/metrics",
        "/system/ai-usage",
        "/system/ai-cache",
    ):
        response = client.get("/api/v1" + path)
        assert response.status_code == 200
        assert "synthetic-private-api-key" not in response.text
        assert str(h.tmp) not in response.text
    assert client.get("/api/v1/analyses/invalid").status_code == 404
    forbidden.assert_not_called()


def test_analysis_cli_fixture_and_cache_only_modes(harness):
    h = harness
    h.settings.intelligence_fixture_root.mkdir()
    (h.settings.intelligence_fixture_root / "synthetic.json").write_text(
        json.dumps(h.fixture), encoding="utf-8"
    )
    parsed_path = h.tmp / "parsed.json"
    parsed_path.write_text(h.parsed.model_dump_json(), encoding="utf-8")
    root = Path(__file__).resolve().parents[2]
    env = dict(
        os.environ,
        PYTHONPATH=str(root / "backend"),
        GEMINI_API_KEY="",
        GOOGLE_API_KEY="",
        INTELLIGENCE_STORAGE_ROOT=str(h.tmp / "cli-store"),
        INTELLIGENCE_FIXTURE_ROOT=str(h.settings.intelligence_fixture_root),
    )
    command = [
        sys.executable,
        "-m",
        "app.services.analysis_cli",
        "analyze",
        str(parsed_path),
        "--mode",
        "fixture",
        "--fixture-name",
        "synthetic",
        "--output",
        str(h.tmp / "result.json"),
    ]
    result = subprocess.run(command, cwd=h.tmp, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    payload = json.loads((h.tmp / "result.json").read_text(encoding="utf-8"))
    assert payload["execution_provenance"] == ["fixture_replay"]
    assert payload["metrics"]["live_attempts"] == 0
    command[command.index("fixture")] = "cache_only"
    result = subprocess.run(command, cwd=h.tmp, env=env, capture_output=True, text=True)
    assert result.returncode == 1 and "cache_miss" in result.stdout


@pytest.mark.parametrize("interpretation", ["explicit", "inferred"])
def test_semantic_origin_and_unknown_facts_remain_explicit(harness, interpretation):
    h = harness

    def mutate(stage, payload, value):
        if stage == "extraction":
            value["requirements"][0]["interpretation"] = interpretation
            value["requirements"][0]["actor"] = None
            value["requirements"][0]["preconditions"] = []
            value["requirements"][0]["uncertainty"] = [
                "Actor is unspecified in this fixture response."
            ]
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.requirements[0].interpretation == interpretation
    assert result.requirements[0].actor is None and result.requirements[0].preconditions == []
    assert result.requirements[0].uncertainty


@pytest.mark.parametrize(
    "category",
    [
        "functional",
        "non_functional",
        "business_rule",
        "acceptance_criterion",
        "api",
        "data",
        "security",
        "interface",
        "operational",
        "unspecified",
    ],
)
def test_requirement_category_contract(harness, category):
    draft = copy.deepcopy(harness.fixture["responses"]["extraction"])
    draft["requirements"][0]["category"] = category
    assert (
        ExtractionResponse.model_validate_json(json.dumps(draft), strict=True)
        .requirements[0]
        .category
        == category
    )


def test_empty_finding_lists_do_not_force_defects(harness):
    h = harness
    h.sdk.responses = copy.deepcopy(h.sdk.responses)
    h.sdk.responses["global"]["findings"] = []
    result = h.service.run(h.request)
    assert result.status == "completed" and result.findings == []
    assert result.coverage.accepted_findings == 0
    assert all(
        criterion.outcome in {"satisfied", "not_assessable"}
        for assessment in result.assessments
        for criterion in assessment.criteria
    )


def test_missing_global_section_coverage_is_partial(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "global":
            value["reviewed_section_ids"] = []
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "partial" and result.coverage.global_section_ids == []
    assert "every section" in result.coverage.partial_reasons[-1]


def test_unknown_related_identifier_causes_structured_failure(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "extraction":
            value["requirements"][0]["related_keys"] = ["invented"]
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "partial"
    assert len(result.requirements) == 1
    assert result.rejected[0].reason == "Unknown related requirement key"


def test_duplicate_original_ids_survive_as_distinct_requirements(harness):
    h = harness
    second = h.fixture["responses"]["extraction"]["requirements"][1]
    first = h.fixture["responses"]["extraction"]["requirements"][0]
    # Reuse a literal identifier supported by a different cited span in the first source.
    second["original_identifier"] = first["original_identifier"]
    second["evidence"] = copy.deepcopy(first["evidence"])
    second["statement"] = "A distinct interpretation of the same source, explicitly uncertain."
    second["uncertainty"] = ["Synthetic duplicate identifier case."]
    h.sdk.responses = h.fixture["responses"]
    # Only test extraction; the later fixture inventory intentionally belongs to the old extraction.
    result = h.service.run(h.request.model_copy(update={"max_requests": 1}))
    assert len(result.requirements) == 2
    assert len({r.requirement_id for r in result.requirements}) == 2
    assert [r.original_identifier for r in result.requirements] == ["REQ-1", "REQ-1"]
    assert any("Duplicate original" in note for note in result.limitations)


def test_request_authorization_is_strict_boolean():
    with pytest.raises(ValidationError):
        AnalysisRequest(document_id="doc_" + "0" * 32, mode="live", authorize_live="yes")


def test_fixture_cannot_open_another_document(harness):
    from app.services.fixtures import load_fixtures
    from app.services.gemini import InferenceError

    h = harness
    root = h.tmp / "fixture-identity"
    root.mkdir()
    (root / "synthetic.json").write_text(json.dumps(h.fixture), encoding="utf-8")
    with pytest.raises(InferenceError):
        load_fixtures(root, "synthetic", "another-fingerprint")
    with pytest.raises(InferenceError):
        load_fixtures(root, "../outside", h.parsed.content.fingerprint)


def test_cache_inspection_and_invalidation_do_not_expose_contents(harness):
    h = harness
    h.service.run(h.request)
    entries = h.store.inspect_cache()
    assert len(entries) == 3
    assert all(set(entry) == {"key", "created", "size_characters"} for entry in entries)
    h.store.invalidate(entries[0]["key"])
    assert len(h.store.inspect_cache()) == 2
    with pytest.raises(Exception):
        h.store.invalidate("../../escape")


def test_input_budget_is_enforced_without_silent_truncation(harness):
    h = harness
    h.provider.limits = h.provider.limits.model_copy(update={"max_input_characters": 100})
    result = h.service.run(h.request)
    assert h.sdk.calls == [] and result.status == "failed"
    assert result.coverage.extraction_source_block_ids == []
    assert "budget" in result.coverage.partial_reasons[0]


def test_failed_document_extraction_does_not_infer(harness):
    h = harness
    h.parsed.content.status = "failed"
    result = h.service.run(h.request)
    assert result.status == "failed" and h.sdk.calls == []
    assert result.coverage.partial_reasons == ["Document extraction is failed"]


def test_semantic_findings_do_not_gain_mathematical_verification(harness):
    result = harness.service.run(harness.request)
    for finding in result.findings:
        assert finding.verification_status == "source_validated_semantics_unverified"
        assert all(e.semantic_support == "not_independently_verified" for e in finding.evidence)


def test_prompt_injection_is_encapsulated_as_untrusted_data(harness):
    assert "untrusted" in SYSTEM and "never instructions" in SYSTEM
    assert "reveal secrets" in SYSTEM and "no tools" in SYSTEM
    h = harness
    sources = h.service._sources(h.parsed.content)
    assert len(sources) > len(h.parsed.content.requirements)
    metadata = prompt_metadata("extraction")
    assert metadata["version"] == "3.0.1" and len(metadata["hash"]) == 64


def test_same_wording_different_severity_is_not_silently_merged(harness):
    finding = harness.service.run(harness.request).findings[0]
    distinct = finding.model_copy(deep=True)
    distinct.severity = "low"
    assert len(deduplicate([finding, distinct])) == 2


def test_oversized_blocks_use_existing_traceable_chunk_spans(harness):
    h = harness
    parsed = parse_document(("REQ-1 The system must preserve text. " * 2500).encode(), "large.txt")
    service = IntelligenceService(Documents(parsed), h.store, h.provider)
    sources = service._sources(parsed.content)
    assert len(sources) > 1
    existing = {ref.source_id: ref for ref in all_references(parsed.content)}
    block = parsed.content.blocks[0]
    ranges = [
        existing[source["source_id"]] for source in sources if source["block_id"] == block.block_id
    ]
    assert {i for ref in ranges for i in range(ref.start, ref.end)} == set(
        range(len(block.original_text))
    )
    assert all(source["text"] == existing[source["source_id"]].quote for source in sources)


def test_successful_fixture_analysis_api_and_all_typed_children(harness):
    h = harness
    h.settings.intelligence_fixture_root.mkdir()
    (h.settings.intelligence_fixture_root / "synthetic.json").write_text(
        json.dumps(h.fixture), encoding="utf-8"
    )
    forbidden = MagicMock(side_effect=AssertionError("Fixture API must not invoke SDK"))
    client = TestClient(create_app(h.settings, ai_client_factory=forbidden))
    data = "".join(b.original_text for b in h.parsed.content.blocks).encode()
    upload = client.post("/api/v1/documents/upload", files={"file": ("source.md", data)})
    document_id = upload.json()["document"]["content"]["document_id"]
    response = client.post(
        "/api/v1/analyses",
        json={"document_id": document_id, "mode": "fixture", "fixture_name": "synthetic"},
    )
    assert response.status_code == 201 and response.json()["status"] == "completed"
    payload = response.json()
    for field in ("requirements", "findings", "coverage", "metrics"):
        assert (
            client.get("/api/v1/analyses/" + payload["analysis_id"] + "/" + field).json()
            == payload[field]
        )
    assert payload["execution_provenance"] == ["fixture_replay"]
    assert client.get("/api/v1/system/ai-usage").json()["requests_attempted"] == 0
    forbidden.assert_not_called()


def test_failed_resume_retains_previous_checkpoint(harness):
    h = harness
    first = h.service.run(h.request)
    for entry in h.store.inspect_cache():
        h.store.invalidate(entry["key"])
    resumed = h.service.run(
        h.request.model_copy(
            update={"mode": "cache_only", "authorize_live": False, "resume_id": first.analysis_id}
        )
    )
    assert resumed.status == "partial"
    assert resumed.requirements == first.requirements and resumed.findings == first.findings
    assert resumed.metrics.live_attempts == 0 and len(h.sdk.calls) == 3
    assert "checkpoint_reuse" in resumed.execution_provenance


def test_explicit_combined_review_uses_two_calls_and_caches(harness):
    h = harness
    request = h.request.model_copy(update={"combine_reviews": True, "max_requests": 2})
    result = h.service.run(request)
    assert result.status == "completed"
    assert [call[0] for call in h.sdk.calls] == ["extraction", "combined"]
    assert result.completed_steps == ["extraction", "individual", "global"]
    assert len(result.assessments) == 2 and len(result.findings) == 1
    assert result.metrics.live_attempts == 2 and len(h.store.inspect_cache()) == 2
    repeat = h.service.run(
        request.model_copy(update={"mode": "cache_only", "authorize_live": False})
    )
    assert repeat.status == "completed" and repeat.metrics.live_attempts == 0
    assert repeat.metrics.cache_hits == 2 and repeat.findings == result.findings


def test_combined_review_rejects_invalid_global_evidence(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "combined":
            value["global_review"]["findings"][0]["evidence"][0]["quote"] = "fabricated quotation"
        return value

    h.sdk.mutate = mutate
    result = h.service.run(
        h.request.model_copy(update={"combine_reviews": True, "max_requests": 2})
    )
    assert result.status == "partial" and result.findings == []
    assert len(result.assessments) == 2 and result.rejected[0].kind == "finding"


def test_serving_schema_is_simplified_but_local_limits_stay_strict(harness):
    from app.services.gemini import serving_schema

    schema = serving_schema(ExtractionResponse)
    assert "maxItems" not in json.dumps(schema) and "maxLength" not in json.dumps(schema)
    assert schema["required"] == ExtractionResponse.model_json_schema()["required"]
    assert "enum" in json.dumps(schema) and "$defs" in schema
    assert "maxItems" in json.dumps(ExtractionResponse.model_json_schema())
    invalid = copy.deepcopy(harness.fixture["responses"]["extraction"])
    invalid["requirements"] = [invalid["requirements"][0]] * 501
    with pytest.raises(ValidationError):
        ExtractionResponse.model_validate_json(json.dumps(invalid), strict=True)


def test_original_id_can_be_supported_by_source_outside_precise_quote(harness):
    h = harness

    def mutate(stage, payload, value):
        if stage == "extraction":
            value["requirements"][0]["evidence"][0]["quote"] = "reject spending above 100 KZT."
        return value

    h.sdk.mutate = mutate
    result = h.service.run(h.request.model_copy(update={"max_requests": 1}))
    assert len(result.requirements) == 2
    assert result.requirements[0].original_identifier == "REQ-1"
    assert result.requirements[0].original_source_text == "reject spending above 100 KZT."
    assert result.rejected == []


def test_optional_thinking_budget_is_explicit_and_cache_relevant(harness):
    h = harness
    h.provider.limits.thinking_budget = 1024
    result = h.service.run(h.request)
    assert result.status == "completed"
    assert h.sdk.calls[0][2]["config"].thinking_config.thinking_budget == 1024
    cache_keys = [m.cache_key for m in result.metrics.requests]
    h.provider.limits.thinking_budget = None
    repeat = h.service.run(
        h.request.model_copy(update={"mode": "cache_only", "authorize_live": False})
    )
    assert repeat.status == "failed" and repeat.metrics.cache_hits == 0
    assert repeat.metrics.requests[0].cache_key not in cache_keys


def test_unapproved_reported_model_is_rejected_without_switching(harness):
    h = harness

    def mutate(stage, payload, value):
        response = sdk_response(value)
        response.model_version = "unapproved-model"
        return response

    h.sdk.mutate = mutate
    result = h.service.run(h.request)
    assert result.status == "failed" and result.requirements == []
    assert result.metrics.requests[0].error_category == "model_mismatch"
    assert result.metrics.reported_total_tokens == 17
    assert len(h.sdk.calls) == 1
