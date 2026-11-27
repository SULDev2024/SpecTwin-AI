"""Whole-JSON audit capture, partial validation and offline resume interface."""

import json

import httpx2
import pytest
from app.document_processing.common import DocumentError
from app.schemas.intelligence import AnalysisRequest
from app.services.analysis_cli import main as cli
from app.services.gemini import GeminiService, InferenceError
from app.storage.consistency import ConsistencyStore
from google import genai
from test_reference_reliability import draft, setup


def test_partial_fixture_captured_exactly_and_never_success_cached(tmp_path):
    p, source, service, prepared, store = setup(tmp_path)
    good = draft(prepared["mapping"])
    bad = dict(
        good, evidence=[dict(source_id="R1", quote=good["evidence"][0]["quote"], match="exact")]
    )
    payload = dict(
        findings=[good, bad],
        reviewed_section_ids=[s.alias for s in prepared["mapping"].sections],
        limitations=["Isolated synthetic response."],
        clarification_questions=[],
    )
    service.gemini.fixtures = lambda stage, data: payload
    source.request.mode = "fixture"
    service._global(p.content, source)
    assert service.validation_report.status == "partial"
    assert len(service.validation_report.findings) == 1 and len(source.rejected) == 1
    capture = service.audit.get_capture(service.last_capture)
    assert capture["raw_text"] == json.dumps(payload, ensure_ascii=False)
    assert capture["provenance"] == "fixture_replay"
    assert store.get_cache(prepared["mapping"].request_key) is None
    assert "global" in source.context_manifest["unfinished_stages"]
    reprocessed = service.reprocess_capture(service.last_capture, source)
    assert reprocessed.findings == service.validation_report.findings
    assert reprocessed.records[1].original_record["evidence"][0]["source_id"] == "R1"
    assert store.usage()["requests_attempted"] == 0


def test_capture_corruption_rejected_and_secret_capture_withheld(tmp_path):
    p, source, service, prepared, store = setup(tmp_path)
    payload = dict(
        findings=[],
        reviewed_section_ids=[s.alias for s in prepared["mapping"].sections],
        limitations=[],
        clarification_questions=[],
    )
    service.gemini.fixtures = lambda stage, data: payload
    source.request.mode = "fixture"
    service._global(p.content, source)
    identity = service.last_capture
    with store.connection() as db:
        db.execute("UPDATE consistency_captures SET body='{}' WHERE id=?", (identity,))
    with pytest.raises(DocumentError):
        service.audit.get_capture(identity)
    protected = ConsistencyStore(store, secrets=("synthetic-sensitive-token",))
    with pytest.raises(DocumentError):
        protected._save("consistency_validations", "test", {"secret": "synthetic-sensitive-token"})


def test_max_tokens_response_never_reaches_record_recovery_sink(tmp_path):
    p, source, service, prepared, store = setup(tmp_path)
    captures, calls = [], []

    def handle(request):
        calls.append(request)
        return httpx2.Response(
            200,
            json=dict(
                modelVersion="gemini-2.5-flash",
                candidates=[
                    dict(
                        finishReason="MAX_TOKENS", content=dict(parts=[dict(text='{"findings":[')])
                    )
                ],
            ),
        )

    def factory(**kwargs):
        assert kwargs["http_options"].retry_options.attempts == 1
        kwargs["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kwargs)

    provider = GeminiService(
        service.gemini.settings,
        store,
        client_factory=factory,
        response_sink=lambda *args: captures.append(args),
    )
    with pytest.raises(InferenceError) as exc:
        provider.request(
            p.content,
            "compact_global",
            prepared["payload"],
            prepared["schema"],
            AnalysisRequest(document_id=p.content.document_id, mode="live", authorize_live=True),
            "isolated-sdk-max-tokens",
            lambda response: True,
        )
    assert exc.value.category == "truncated_response" and len(calls) == 1
    assert not captures


def test_malformed_complete_response_is_not_recovered(tmp_path):
    p, source, service, prepared, store = setup(tmp_path)
    service.gemini.fixtures = lambda *args: {"missing": "required envelope fields"}
    source.request.mode = "fixture"
    with pytest.raises(InferenceError):
        service._global(p.content, source)
    assert service.last_capture is None


def test_cli_prepares_one_proposed_attempt_but_no_live_flag(tmp_path):
    p, source, _, _, _ = setup(tmp_path)
    parsed, analysis, output = (
        tmp_path / name for name in ("parsed.json", "analysis.json", "plan.json")
    )
    parsed.write_text(p.model_dump_json(), encoding="utf-8")
    analysis.write_text(source.model_dump_json(), encoding="utf-8")
    arguments = [
        "consistency",
        "prepare-resume",
        str(parsed),
        "--analysis",
        str(analysis),
        "--store",
        str(tmp_path / "new-offline"),
        "--output",
        str(output),
    ]
    assert cli(arguments) == 0
    plan = json.loads(output.read_bytes())
    assert plan["maximum_proposed_provider_attempts"] == 1 and not plan["authorization_granted"]
    assert plan["executed_provider_attempts"] == 0
    assert cli(arguments) == 2
    arguments[-1] = str(tmp_path / "another-plan.json")
    arguments[arguments.index("--store") + 1] = str(tmp_path / "stage03c-validation")
    assert cli(arguments) == 2


def test_live_mode_is_explicitly_forbidden_in_stage03d(tmp_path):
    p, source, service, _, _ = setup(tmp_path)
    with pytest.raises(DocumentError) as exc:
        service.run(
            AnalysisRequest(document_id=p.content.document_id, mode="live", authorize_live=True)
        )
    assert exc.value.code == "stage03d_live_forbidden"
