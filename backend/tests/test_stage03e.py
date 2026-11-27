"""Isolated mocked SDK Stage 3E tests: no external network or real credentials."""

import json
import os
from types import SimpleNamespace

import httpx2
import pytest
from app.document_processing.common import DocumentError
from app.services.gemini import GeminiService
from app.services.live_consistency import LivePilotConsistency, SingleAttemptClient
from app.storage.provider_diagnostics import DiagnosticLimits, ProviderDiagnostics
from google import genai
from google.genai import types
from test_reference_reliability import draft, setup


def diagnostic_response(text, finish="STOP", thought="PRIVATE SYNTHETIC THOUGHT"):
    return types.GenerateContentResponse(
        response_id="synthetic-provider-id",
        model_version="gemini-2.5-flash",
        candidates=[
            types.Candidate(
                finish_reason=finish,
                content=types.Content(
                    parts=[
                        types.Part(text=thought, thought=True),
                        types.Part(text=text, thought=False),
                    ]
                ),
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=100,
            candidates_token_count=20,
            thoughts_token_count=10,
            total_token_count=130,
        ),
    )


def harness(tmp_path, payload, status=200, finish="STOP"):
    p, source, old, prepared, store = setup(tmp_path)
    before = source.model_dump_json()
    calls = []

    def handle(request):
        calls.append(request)
        if status != 200:
            return httpx2.Response(
                status,
                json={
                    "error": {
                        "code": status,
                        "message": "Synthetic error",
                        "status": "UNAVAILABLE",
                    }
                },
            )
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return httpx2.Response(
            200,
            json=json.loads(
                diagnostic_response(text, finish).model_dump_json(
                    by_alias=True,
                    exclude_none=True,
                )
            ),
        )

    def factory(**kwargs):
        assert kwargs["http_options"].retry_options.attempts == 1
        assert kwargs["http_options"].api_version == "v1beta"
        kwargs["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kwargs)

    diagnostics = ProviderDiagnostics(tmp_path / "restricted-responses")
    provider = GeminiService(
        old.gemini.settings, store, client_factory=SingleAttemptClient(tmp_path / "ledger", factory)
    )
    service = LivePilotConsistency(
        old.documents, store, provider, authorize_single_attempt=True, diagnostics=diagnostics
    )
    return p, source, service, prepared, store, calls, diagnostics, before


def payload(prepared, findings=()):
    return dict(
        findings=list(findings),
        reviewed_section_ids=[s.alias for s in prepared["mapping"].sections],
        limitations=[],
        clarification_questions=[],
    )


@pytest.mark.parametrize("with_finding", [False, True])
def test_complete_consistency_single_attempt_and_cache_only_replay(tmp_path, with_finding):
    _, _, _, prepared, _ = setup(tmp_path / "plan")
    records = [draft(prepared["mapping"])] if with_finding else []
    p, source, service, prepared, store, calls, diag, before = harness(
        tmp_path / "run", payload(prepared, records)
    )
    service._extract = service._individual = lambda *a: pytest.fail("Upstream repeated")
    result = service.resume_failed_phase(source)
    assert len(calls) == 1 and result.metrics.live_attempts == 1
    assert "global" in result.completed_steps and service.validation_report.status == "complete"
    assert len(service.validation_report.findings) == len(records)
    assert store.get_cache(prepared["mapping"].request_key) is not None
    assert source.model_dump_json() == before
    raw = (diag.root / (diag.last_capture + ".json")).read_text()
    assert "PRIVATE SYNTHETIC THOUGHT" not in raw
    assert "synthetic-provider-id" in raw
    service.authorize_single_attempt = False
    replay = service.resume_failed_phase(source)
    assert len(calls) == 1 and replay.metrics.cache_hits == 1 and replay.metrics.live_attempts == 0
    assert result.findings == replay.findings and result.requirements == replay.requirements
    assert (tmp_path / "run/ledger/attempt-1.claim").exists()


@pytest.mark.parametrize("status", [400, 429, 503])
def test_failed_http_attempt_is_spent_without_retry(tmp_path, status):
    _, source, service, _, _, calls, diag, before = harness(tmp_path, {}, status=status)
    result = service.resume_failed_phase(source)
    assert len(calls) == 1 and result.metrics.live_attempts == 1
    assert "global" not in result.completed_steps and result.requirements == source.requirements
    assert source.model_dump_json() == before and diag.last_capture is None
    service.resume_failed_phase(source)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "text,finish,category",
    [
        ('{"findings":[', "MAX_TOKENS", "truncated_response"),
        ('{"findings":[', "STOP", "invalid_structured_response"),
    ],
)
def test_malformed_or_truncated_answer_preserved_but_never_recovered(
    tmp_path, text, finish, category
):
    _, source, service, prepared, store, calls, diag, _ = harness(tmp_path, text, finish=finish)
    result = service.resume_failed_phase(source)
    assert len(calls) == 1 and result.metrics.requests[0].error_category == category
    assert "global" not in result.completed_steps and service.validation_report is None
    saved = json.loads((diag.root / (diag.last_capture + ".json")).read_bytes())
    assert saved["candidates"][0]["text"] == text
    assert store.get_cache(prepared["mapping"].request_key) is None


def test_mixed_records_preserve_rejection_and_partial_status(tmp_path):
    _, _, _, prepared, _ = setup(tmp_path / "plan")
    good = draft(prepared["mapping"])
    bad = json.loads(json.dumps(good))
    bad["evidence"].append(
        dict(source_id="R1", quote="Synthetic invalid essential source", match="exact")
    )
    _, source, service, prepared, store, calls, diag, _ = harness(
        tmp_path / "run", payload(prepared, [good, bad])
    )
    result = service.resume_failed_phase(source)
    assert len(calls) == 1 and service.validation_report.status == "partial"
    assert len(service.validation_report.findings) == 1 and len(result.rejected) == 1
    assert result.rejected[0].payload == bad and "global" not in result.completed_steps
    assert store.get_cache(prepared["mapping"].request_key) is None
    assert json.loads((diag.root / (diag.last_capture + ".json")).read_bytes())["candidates"]
    service.authorize_single_attempt = False
    replay = service.replay_saved_partial(result)
    assert replay.findings == result.findings and replay.rejected == result.rejected
    assert replay.metrics.live_attempts == 0 and replay.metrics.cache_hits == 0
    assert "global" not in replay.completed_steps and len(calls) == 1
    assert replay.context_manifest["partial_response_reuse"]["method"] == (
        "persisted_actual_partial_records_not_success_cache"
    )


@pytest.mark.parametrize(
    "sensitive",
    [
        "synthetic-secret-value",
        "Authorization: Bearer synthetic-token",
        "x-goog-api-key: synthetic-token",
    ],
)
def test_sensitive_answer_is_withheld_and_secrets_redacted(tmp_path, sensitive):
    _, _, _, prepared, _ = setup(tmp_path)
    diag = ProviderDiagnostics(
        tmp_path / "restricted-responses", secrets=("synthetic-secret-value",)
    )
    diag.preflight()
    metric = SimpleNamespace(request_id="synthetic", provenance="live")
    identity = diag.capture(
        "compact_global", diagnostic_response(sensitive), metric, prepared["mapping"]
    )
    raw = (diag.root / (identity + ".json")).read_text()
    assert sensitive not in raw and "PRIVATE SYNTHETIC THOUGHT" not in raw
    assert json.loads(raw)["candidates"][0]["text_qualification"] == "withheld_sensitive_content"


def test_diagnostic_size_capacity_retention_and_safe_path(tmp_path):
    _, _, _, prepared, _ = setup(tmp_path)
    limits = DiagnosticLimits(max_response_bytes=256, max_records=2, retention_seconds=60)
    diag = ProviderDiagnostics(tmp_path / "restricted-responses", limits=limits)
    diag.preflight()
    identity = diag.capture(
        "compact_global",
        diagnostic_response("x" * 257),
        SimpleNamespace(request_id="test", provenance="live"),
        prepared["mapping"],
    )
    path = diag.root / (identity + ".json")
    assert (
        json.loads(path.read_bytes())["candidates"][0]["text_qualification"]
        == "withheld_size_limit"
    )
    with pytest.raises(DocumentError):
        diag.preflight()
    os.utime(path, (0, 0))
    diag.purge_expired()
    assert not path.exists()
    with pytest.raises(DocumentError):
        ProviderDiagnostics(tmp_path / "../unsafe")


def test_duplicate_attempt_guard_survives_new_client_instance(tmp_path):
    calls = []

    class Client:
        models = SimpleNamespace(generate_content=lambda **kw: calls.append(kw))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    options = types.HttpOptions(
        api_version="v1beta", retry_options=types.HttpRetryOptions(attempts=1)
    )
    for expected in (True, False):
        wrapper = SingleAttemptClient(tmp_path, lambda **kw: Client())
        if expected:
            with wrapper(http_options=options) as client:
                client.models.generate_content(model="gemini-2.5-flash")
        else:
            with pytest.raises(FileExistsError), wrapper(http_options=options) as client:
                client.models.generate_content(model="gemini-2.5-flash")
    assert len(calls) == 1


def test_retry_options_above_one_are_refused_before_client_creation(tmp_path):
    wrapper = SingleAttemptClient(tmp_path, lambda **kw: pytest.fail("Client must not initialize"))
    options = types.HttpOptions(
        api_version="v1beta", retry_options=types.HttpRetryOptions(attempts=2)
    )
    with pytest.raises(DocumentError), wrapper(http_options=options):
        pass
