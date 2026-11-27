"""Phase handoff tests with isolated mock clients/transports; ZERO external requests."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.integration.execution import ExecutionService
from app.integration.live_execution import LiveExecutionService
from app.schemas.integration import IntegrationRequest
from app.services.compact_prompts import TASKS
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from google import genai
from test_compact import response

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    import uuid

    tmp_path = tmp_path.parent / ("b0_" + uuid.uuid4().hex[:8])
    tmp_path.mkdir()
    monkeypatch.setattr("app.integration.live_execution.ROOT", tmp_path)
    settings = Settings(_env_file=None, app_env="test", gemini_api_key="synthetic13b0-secret")
    output = tmp_path / "docs/artifacts/stage-13b/test"
    output.mkdir(parents=True)
    store = IntelligenceStore(
        tmp_path / "data/intelligence/stage13b-workspace/test", settings.intelligence_limits
    )
    documents = DocumentRepository(output / "source-artifacts", settings.document_limits)
    doc = documents.ingest(
        (ROOT / "data/samples/requirements.md").read_bytes(), "requirements.md"
    ).document
    calls = []
    client = MagicMock()
    client.__enter__.return_value = client

    def generate(**kwargs):
        phase = next(p for p, t in TASKS.items() if kwargs["contents"].startswith(t))
        payload = json.loads(kwargs["contents"].split("UNTRUSTED_SOURCE_DATA_JSON:\n")[1])
        calls.append((phase, payload))
        if phase == "extraction":
            selected = next(s for s in payload["sources"] if len(s["t"]) > 100)
            value = {
                "requirements": [
                    {
                        "original_id": None,
                        "source_ids": [selected["id"]],
                        "statement": "MOCK semantic response for transport validation only",
                        "category": "functional",
                        "origin": "explicit",
                        "uncertainty": ["MOCK not genuine analysis"],
                    }
                ],
                "descriptive_source_ids": [s["id"] for s in payload["sources"] if s != selected],
                "limitations": ["MOCK provider response; not genuine analysis"],
            }
        elif phase == "individual":
            value = {
                "assessments": [
                    {
                        "requirement_id": r["id"],
                        "outcomes": ["not_assessable"] * 10,
                        "issue_reasons": {},
                    }
                    for r in payload["requirements"]
                ],
                "findings": [],
                "limitations": ["MOCK"],
            }
        else:
            value = {
                "findings": [],
                "reviewed_section_ids": [h["id"] for h in payload["headings"]],
                "limitations": ["MOCK"],
                "clarification_questions": [],
            }
        return response(value)

    client.models.generate_content.side_effect = generate
    factory = MagicMock(return_value=client)
    service = LiveExecutionService(documents, store, settings, output, client_factory=factory)
    return SimpleNamespace(**locals())


def extract(h, **kwargs):
    return h.service.execute(
        h.doc.content.document_id, "extraction", live=True, authorize=True, budget=1, **kwargs
    )


@pytest.mark.parametrize(
    "gates",
    [
        {},
        {"live": True, "budget": 1},
        {"live": True, "authorize": True, "budget": 0},
        {"live": True, "authorize": True, "budget": 2},
    ],
)
def test_missing_gate_never_constructs_client(handoff, gates):
    h = handoff
    with pytest.raises(DocumentError):
        h.service.execute(h.doc.content.document_id, "extraction", **gates)
    h.factory.assert_not_called()


def test_exact_full_source_extraction_checkpoint_and_phase_stop(handoff):
    h = handoff
    state = extract(h)
    assert state.phase_status == {"extraction": "completed"}
    assert (
        state.remaining_phases == ["individual", "global"]
        and not state.semantic_completeness_claimed
    )
    assert [p for p, _ in h.calls] == ["extraction"]
    assert len(h.calls[0][1]["assessment_target_source_ids"]) == 82
    assert len(state.analysis.coverage.extraction_source_block_ids) == 82
    assert not state.analysis.assessments and not state.analysis.findings
    assert h.factory.call_args.kwargs["http_options"].retry_options.attempts == 1
    assert h.factory.call_args.kwargs["http_options"].timeout == 120000
    saved = h.service.checkpoints.load(state.execution_id)
    assert saved.analysis.requirements == state.analysis.requirements
    assert state.analysis.context_manifest["reference_request_maps"]
    assert len(state.diagnostics) == 2
    raw = list((h.store.root / "restricted-responses").glob("diagnostic_*.json"))
    assert any(
        json.loads(p.read_bytes())["kind"] == "candidate_before_application_validation" for p in raw
    )
    assert all(b"synthetic13b0-secret" not in p.read_bytes() for p in raw)
    assert extract(h, resume=state.execution_id).phase_status == state.phase_status
    assert len(h.calls) == 1


def test_dynamic_plan_and_subsequent_phase_resume(handoff):
    h = handoff
    state = extract(h)
    plan = h.service.plan_next(state)
    assert plan["actual_extracted_requirements"] == 1 and plan["individual_batches"] == 1
    assert plan["estimated_uncached_requests"] == 2 and all(
        r["fits_limits"] for r in plan["requests"]
    )
    assert all(len(r["payload"]["sources"]) == 82 for r in plan["requests"])
    state = h.service.execute(
        h.doc.content.document_id,
        "individual",
        live=True,
        authorize=True,
        budget=1,
        resume=state.execution_id,
    )
    assert state.phase_status["individual"] == "completed" and len(h.calls) == 2
    state = h.service.execute(
        h.doc.content.document_id,
        "global",
        live=True,
        authorize=True,
        budget=1,
        resume=state.execution_id,
    )
    assert state.phase_status["global"] == "completed" and not state.remaining_phases
    assert len(h.calls) == 3 and not state.semantic_completeness_claimed


@pytest.mark.parametrize("status", [400, 429, 503])
def test_failed_sdk_attempt_consumes_single_budget_without_retry(handoff, status):
    h = handoff
    intercepted = []

    def handle(request):
        intercepted.append(request)
        return httpx2.Response(
            status,
            json={"error": {"code": status, "status": "UNAVAILABLE", "message": "MOCK failure"}},
        )

    def factory(**kwargs):
        assert kwargs["http_options"].retry_options.attempts == 1
        kwargs["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kwargs)

    h.service.client_factory = factory
    state = extract(h)
    assert state.phase_status["extraction"] == "partial" and not state.analysis.completed_steps
    state = extract(h, resume=state.execution_id)
    assert len(intercepted) == 1 and state.analysis.metrics.live_attempts == 1
    assert state.analysis.metrics.requests[0].http_status == status
    assert state.analysis.metrics.requests[0].total_tokens is None


@pytest.mark.parametrize("kind", ["source", "schema", "truncation"])
def test_invalid_response_raw_diagnostic_survives(handoff, kind):
    h = handoff
    original = h.client.models.generate_content.side_effect

    def invalid(**kwargs):
        valid = original(**kwargs)
        data = json.loads(valid.text)
        if kind == "source":
            data["requirements"][0]["source_ids"] = ["S999999"]
        if kind == "schema":
            data = {"invalid_root": True}
        return response(data, finish="MAX_TOKENS" if kind == "truncation" else "STOP")

    h.client.models.generate_content.side_effect = invalid
    state = extract(h)
    assert (
        state.phase_status["extraction"] == "partial"
        and "extraction" not in state.analysis.completed_steps
    )
    assert len(h.calls) == 1 and state.remaining_phases == ["extraction", "individual", "global"]
    assert len(state.diagnostics) == 2
    with pytest.raises(DocumentError):
        h.service.execute(
            h.doc.content.document_id,
            "individual",
            live=True,
            authorize=True,
            budget=1,
            resume=state.execution_id,
        )


def test_failed_global_resume_keeps_extraction_and_assessments(handoff):
    h = handoff
    state = extract(h)
    state = h.service.execute(
        h.doc.content.document_id,
        "individual",
        live=True,
        authorize=True,
        budget=1,
        resume=state.execution_id,
    )
    original = h.client.models.generate_content.side_effect
    h.client.models.generate_content.side_effect = lambda **kwargs: response(
        {}, finish="MAX_TOKENS"
    )
    state = h.service.execute(
        h.doc.content.document_id,
        "global",
        live=True,
        authorize=True,
        budget=1,
        resume=state.execution_id,
    )
    assert state.analysis.requirements and state.analysis.assessments
    assert state.phase_status["extraction"] == state.phase_status["individual"] == "completed"
    h.client.models.generate_content.side_effect = original
    state = h.service.execute(
        h.doc.content.document_id,
        "global",
        live=True,
        authorize=True,
        budget=2,
        resume=state.execution_id,
    )
    assert state.phase_status["global"] == "completed"
    assert [p for p, _ in h.calls].count("extraction") == 1


def test_namespace_and_document_mismatch_fail_closed(handoff):
    h = handoff
    with pytest.raises(DocumentError):
        LiveExecutionService(
            h.documents, h.store, h.settings, h.tmp_path / "docs/artifacts/stage-13a/test"
        )
    state = extract(h)
    other = h.documents.ingest(b"MOCK different source", "mock.txt").document
    with pytest.raises(DocumentError):
        h.service.execute(
            other.content.document_id,
            "extraction",
            live=True,
            authorize=True,
            budget=1,
            resume=state.execution_id,
        )
    assert len(h.calls) == 1


def test_existing_offline_coordinator_still_forbids_provider(handoff):
    h = handoff
    run = ExecutionService(h.documents, h.store, h.settings).execute(
        IntegrationRequest(
            document_id=h.doc.content.document_id, mode="cache_only", formats=["json"]
        )
    )
    assert run.status == "partial" and run.live_requests == 0
    h.factory.assert_not_called()
