"""Real LangGraph execution with synthetic documents and isolated fixtures/mocked SDK only."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.main import create_app
from app.schemas.compact import CompactLimits
from app.schemas.intelligence import CriterionAssessment
from app.schemas.investigations import AgentStatus, InvestigationRequest, InvestigationState, Role
from app.services.compact_prompts import TASKS
from app.services.gemini import GeminiService
from app.services.investigation_challenger import challenge, consolidate, disagreements
from app.services.investigation_fixtures import CASES, build, load
from app.services.investigations import InvestigationService
from app.storage.intelligence import IntelligenceStore
from fastapi.testclient import TestClient
from google.genai import errors, types
from pydantic import ValidationError


def sdk_response(payload, finish="STOP"):
    return types.GenerateContentResponse.model_validate(
        {
            "modelVersion": "gemini-2.5-flash",
            "candidates": [
                {"finishReason": finish, "content": {"parts": [{"text": json.dumps(payload)}]}}
            ],
            "usageMetadata": {
                "promptTokenCount": 11,
                "candidatesTokenCount": 9,
                "thoughtsTokenCount": 2,
                "totalTokenCount": 22,
            },
        }
    )


def harness(tmp_path, name="limits"):
    parsed, fixture = build(name)
    settings = Settings(
        _env_file=None,
        app_env="test",
        gemini_api_key="synthetic-graph-secret",
        intelligence_storage_root=tmp_path / "ai",
        document_storage_root=tmp_path / "documents",
        compact_limits=CompactLimits(live_enabled=True),
    )
    store = IntelligenceStore(settings.intelligence_storage_root, settings.intelligence_limits)
    documents = SimpleNamespace(get=lambda _: parsed)
    calls, failures = [], {}
    client = MagicMock()
    client.__enter__.return_value = client

    def generate(**kw):
        task = next(
            t for t in ("extraction", "individual", "global") if kw["contents"].startswith(TASKS[t])
        )
        calls.append(task)
        if task in failures:
            value = failures[task]
            if isinstance(value, Exception):
                raise value
            return value
        return sdk_response(fixture["responses"]["compact_" + task])

    client.models.generate_content.side_effect = generate
    factory = MagicMock(return_value=client)
    gemini = GeminiService(
        settings, store, client_factory=factory, fixtures=load(name, parsed.content)
    )
    service = InvestigationService(documents, store, gemini)
    request = InvestigationRequest(
        document_id=parsed.content.document_id, mode="fixture", fixture_name=name
    )
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("name", list(CASES))
def test_real_graph_fixture_execution(tmp_path, name):
    h = harness(tmp_path, name)
    assert "extraction" in h.service.graph.get_graph().nodes
    result = h.service.run(h.request)
    assert result.status == ("partial" if name == "invalid_evidence" else "completed")
    assert len(result.analysis.requirements) == 2
    assert result.coverage.executed_nodes[:4] == [
        "initialize",
        "prepare",
        "extraction",
        "individual",
    ]
    assert result.coverage.executed_nodes[-4:] == [
        "challenger",
        "coordinator",
        "finalize",
        "persist",
    ]
    assert result.usage.live_attempts == 0
    assert result.usage.fixture_replays == (2 if name == "invalid_evidence" else 3)
    assert not h.store.inspect_cache()
    assert result.execution_provenance == ["fixture_replay"]
    assert h.service.snapshots.get(result.investigation_id) == result
    assert all(
        e.duration_seconds >= 0 and e.completed_at >= e.started_at for e in result.executions
    )
    assert [e.sequence for e in result.events] == list(range(1, len(result.events) + 1))
    assert result.execution_duration_seconds > 0
    h.factory.assert_not_called()
    if name == "invalid_evidence":
        assert not result.accepted_findings
        assert result.rejected_findings
        assert "global" not in result.coverage.executed_nodes
        assert any(e.kind == "evidence_rejected" for e in result.events)
    elif name != "consistent":
        assert len(result.accepted_findings) == 1
        assert result.accepted_findings[0].source_validation == "valid"
        assert Role.standards in result.accepted_findings[0].originating_roles


def test_specialists_share_request_identity_and_do_not_invent_token_splits(tmp_path):
    h = harness(tmp_path)
    result = h.service.run(h.request.model_copy(update={"mode": "live", "authorize_live": True}))
    assert result.status == "completed"
    assert h.calls == ["extraction", "individual", "global"]
    assert result.usage.live_attempts == 3
    assert result.usage.reported_total_tokens == 66
    assert len(result.contributions) == 8
    specialists = [
        c
        for c in result.contributions
        if c.role not in {Role.extraction, Role.challenger, Role.coordinator}
    ]
    assert all(c.execution_method == "shared_response_projection" for c in specialists)
    assert all(c.shared_inference_ids == specialists[0].shared_inference_ids for c in specialists)
    assert all("tokens" not in c.model_dump() for c in specialists)
    assert result.coverage.independent_model_opinions == 0
    assert h.factory.call_args.kwargs["http_options"].retry_options.attempts == 1
    assert len(h.store.inspect_cache()) == 3
    finding = result.accepted_findings[0]
    assert len(finding.shared_inference_ids) == 1
    related = [m for m in result.usage.requests if m.cache_key in finding.shared_inference_ids]
    assert [m.stage for m in related] == ["compact_individual"]


@pytest.mark.parametrize(
    "code,expected", [(400, "failed"), (429, "quota_blocked"), (503, "failed")]
)
def test_extraction_provider_failure_blocks_all_dependents(tmp_path, code, expected):
    h = harness(tmp_path)
    error = errors.ClientError if code < 500 else errors.ServerError
    h.failures["extraction"] = error(
        code,
        {
            "error": {
                "code": code,
                "status": "UNAVAILABLE" if code == 503 else "INVALID_ARGUMENT",
                "message": "synthetic-graph-secret provider failure",
            }
        },
    )
    result = h.service.run(h.request.model_copy(update={"mode": "live", "authorize_live": True}))
    assert result.status == expected
    assert h.calls == ["extraction"]
    assert "individual" not in result.coverage.executed_nodes
    assert "global" not in result.coverage.executed_nodes
    assert len(result.coverage.blocked_roles) == 5
    assert not result.accepted_findings
    assert result.usage.live_attempts == 1
    assert not result.usage.token_usage_complete
    assert result.usage.requests[0].total_tokens is None
    assert "synthetic-graph-secret" not in result.model_dump_json()
    assert any(e.kind == "agent_skipped" for e in result.events)
    assert any(e.kind == "provider_unavailable" for e in result.events) if code == 503 else True


def test_failed_individual_preserves_extraction_and_safe_resume(tmp_path):
    h = harness(tmp_path)
    request = h.request.model_copy(update={"mode": "live", "authorize_live": True})
    h.failures["individual"] = errors.ServerError(
        503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "Synthetic outage"}}
    )
    first = h.service.run(request)
    assert first.status == "partial"
    assert len(first.analysis.requirements) == 2
    assert h.calls == ["extraction", "individual"]
    assert "global" not in first.coverage.executed_nodes
    assert len(first.coverage.blocked_roles) == 5
    # Failed attempts still consume the same budget; no extra fourth attempt is permitted.
    h.failures.clear()
    second = h.service.run(request.model_copy(update={"resume_id": first.investigation_id}))
    assert h.calls == ["extraction", "individual", "individual"]
    assert second.status == "quota_blocked"
    assert second.analysis.analysis_id == first.analysis.analysis_id
    assert second.usage.live_attempts == 3
    assert any(e.kind == "checkpoint_reused" for e in second.events)
    assert "global" in second.pending_nodes


def test_resume_success_after_isolated_fixture_stage_failure(tmp_path):
    h = harness(tmp_path)
    original = h.gemini.fixtures

    def broken(stage, payload):
        if stage == "compact_individual":
            return {}
        return original(stage, payload)

    h.gemini.fixtures = broken
    first = h.service.run(h.request)
    assert first.status == "partial"
    h.gemini.fixtures = original
    second = h.service.run(h.request.model_copy(update={"resume_id": first.investigation_id}))
    assert second.status == "completed"
    assert second.usage.fixture_replays == 4  # 3 successes plus one malformed synthetic phase.
    assert second.usage.live_attempts == 0
    assert not h.store.inspect_cache()
    assert len(second.contributions) == 8
    h.factory.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["truncated", "invalid_json", "empty", "network", "credentials"]
)
def test_request_failures_do_not_run_dependents(tmp_path, failure):
    h = harness(tmp_path)
    if failure == "truncated":
        h.failures["extraction"] = sdk_response({}, "MAX_TOKENS")
    elif failure == "invalid_json":
        value = sdk_response({})
        value.candidates[0].content.parts[0].text = "{"
        h.failures["extraction"] = value
    elif failure == "empty":
        h.failures["extraction"] = sdk_response(
            {"requirements": [], "descriptive_source_ids": [], "limitations": []}
        )
    elif failure == "network":
        h.failures["extraction"] = TimeoutError("synthetic-graph-secret")
    else:
        h.settings.gemini_api_key = ""
        # Preserve the Settings SecretStr type, including with assignment validation disabled.
        from pydantic import SecretStr

        h.settings.gemini_api_key = SecretStr("")
    result = h.service.run(h.request.model_copy(update={"mode": "live", "authorize_live": True}))
    assert result.status == "failed"
    assert "individual" not in result.coverage.executed_nodes
    assert not result.accepted_findings
    assert "synthetic-graph-secret" not in result.model_dump_json()


def test_cache_only_zero_sdk_and_valid_cache_replay(tmp_path):
    h = harness(tmp_path)
    live = h.service.run(h.request.model_copy(update={"mode": "live", "authorize_live": True}))
    h.factory.reset_mock()
    cached = h.service.run(h.request.model_copy(update={"mode": "cache_only"}))
    assert cached.status == "completed"
    assert cached.usage.cache_hits == 3 and cached.usage.live_attempts == 0
    assert [c.finding for c in cached.accepted_findings] == [
        c.finding for c in live.accepted_findings
    ]
    assert [c.shared_inference_ids for c in cached.accepted_findings] == [
        c.shared_inference_ids for c in live.accepted_findings
    ]
    assert cached.accepted_findings[0].request_ids != live.accepted_findings[0].request_ids
    assert cached.analysis.requirements == live.analysis.requirements
    h.factory.assert_not_called()


def test_cache_miss_is_explicit_and_failed(tmp_path):
    h = harness(tmp_path)
    result = h.service.run(h.request.model_copy(update={"mode": "cache_only"}))
    assert result.status == "failed" and result.errors["extraction"].startswith("cache_miss")
    h.factory.assert_not_called()


@pytest.mark.parametrize(
    "change", ["language", "budget", "mode", "prompt", "schema", "fingerprint"]
)
def test_resume_compatibility_guard(tmp_path, monkeypatch, change):
    from app.services import investigations

    h = harness(tmp_path)
    first = h.service.run(h.request)
    request = h.request.model_copy(update={"resume_id": first.investigation_id})
    if change == "language":
        request = request.model_copy(update={"output_language": "en"})
    elif change == "budget":
        request = request.model_copy(update={"max_requests": 4})
    elif change == "mode":
        request = request.model_copy(update={"mode": "cache_only"})
    elif change == "prompt":
        monkeypatch.setattr(investigations, "metadata", lambda _: {"version": "changed"})
    elif change == "schema":
        monkeypatch.setattr(investigations, "VERSION", "changed")
    else:
        h.parsed.content.fingerprint = "a" * 64
    with pytest.raises(DocumentError, match="differ"):
        h.service.run(request)


def test_state_validation_immutability_and_checkpoint_integrity(tmp_path):
    h = harness(tmp_path)
    result = h.service.run(h.request)
    with pytest.raises(ValidationError):
        result.status = "failed"
    with pytest.raises(ValidationError):
        InvestigationState.model_validate({**result.model_dump(), "api_key": "not allowed"})
    with pytest.raises(ValidationError):
        InvestigationState.model_validate(
            {**result.model_dump(), "pending_nodes": result.completed_nodes}
        )
    with pytest.raises(DocumentError):
        h.service.snapshots.save(result.model_copy(update={"revision": 0}))
    with h.store.connection() as db:
        db.execute("UPDATE investigations SET body='{}' WHERE id=?", (result.investigation_id,))
    with pytest.raises(DocumentError, match="integrity"):
        h.service.snapshots.get(result.investigation_id)


def test_exclusive_run_lease(tmp_path):
    h = harness(tmp_path)
    with h.service.snapshots.lease("investigation_" + "a" * 32):
        with pytest.raises(DocumentError, match="already running"):
            with h.service.snapshots.lease("investigation_" + "a" * 32):
                pass


@pytest.mark.parametrize(
    "mutation",
    ["unknown_req", "unknown_source", "missing_evidence", "quote", "severity", "incomplete"],
)
def test_challenger_rejects_invalid_candidates(tmp_path, mutation):
    h = harness(tmp_path)
    result = h.service.run(h.request)
    candidate = result.accepted_findings[0].model_copy(deep=True)
    finding = candidate.finding
    if mutation == "unknown_req":
        finding.requirement_ids = ["invented"]
    elif mutation == "unknown_source":
        finding.evidence[0].cited_source_id = "invented"
    elif mutation == "missing_evidence":
        finding.evidence = []
    elif mutation == "quote":
        finding.evidence[0].cited_quote = "invented quotation"
    elif mutation == "severity":
        finding.severity = "urgent"
    else:
        finding.explanation = ""
    checked = challenge(
        h.parsed.content, candidate, {r.requirement_id for r in result.analysis.requirements}
    )
    assert not checked.valid


def test_consolidation_and_disagreements_preserve_evidence(tmp_path):
    h = harness(tmp_path)
    result = h.service.run(h.request)
    original = result.accepted_findings[0]
    unique, count = consolidate([original, original.model_copy(deep=True)])
    assert len(unique) == 1 and count == 1
    left, right = result.contributions[1:3]
    if not left.assessments or not right.assessments:
        pytest.fail("Synthetic role views must retain assessments")
    # Explicit synthetic conflicting assessment; no claim this came from Gemini.
    a = left.assessments[0].model_copy(
        update={
            "criteria": [CriterionAssessment(criterion="clarity", outcome="satisfied", reason="")]
        }
    )
    b = a.model_copy(
        update={
            "criteria": [
                CriterionAssessment(
                    criterion="clarity", outcome="potential_issue", reason="Synthetic alternative"
                )
            ]
        }
    )
    left_view = left.model_copy(update={"assessments": (a,)})
    right_view = right.model_copy(update={"assessments": (b,)})
    conflict = disagreements([left_view, right_view], [])
    assert conflict and conflict[0].unresolved and not conflict[0].independent_opinions
    assert a.criteria[0].outcome == "satisfied"


def test_api_and_readonly_children(tmp_path):
    h = harness(tmp_path)
    client = TestClient(create_app(h.settings, ai_client_factory=h.factory))
    raw = "".join(b.original_text for b in h.parsed.content.blocks).encode()
    upload = client.post("/api/v1/documents/upload", files={"file": ("synthetic.md", raw)})
    identity = upload.json()["document"]["content"]["document_id"]
    response = client.post(
        "/api/v1/investigations",
        json={"document_id": identity, "mode": "fixture", "fixture_name": "limits"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "completed"
    inv = response.json()["investigation_id"]
    for suffix in ("", "/agents", "/contributions", "/events", "/findings", "/coverage"):
        assert client.get("/api/v1/investigations/" + inv + suffix).status_code == 200
    assert client.get("/api/v1/investigations").status_code == 200
    assert client.get("/api/v1/investigations/bad-id").status_code == 404
    assert (
        client.post(
            "/api/v1/investigations", json={"document_id": identity, "mode": "live"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/investigations",
            json={"document_id": identity, "mode": "live", "authorize_live": "true"},
        ).status_code
        == 422
    )
    h.factory.assert_not_called()


def test_fixture_cli_run_and_inspection(tmp_path, monkeypatch):
    from app.services import investigation_cli
    from app.services.analysis_cli import main

    h = harness(tmp_path)
    artifact = tmp_path / "synthetic.json"
    artifact.write_text(h.parsed.model_dump_json(), encoding="utf-8")
    output = tmp_path / "investigation.json"
    monkeypatch.setattr(investigation_cli, "Settings", lambda: h.settings)
    assert (
        main(
            [
                "investigate",
                "run",
                str(artifact),
                "--mode",
                "fixture",
                "--fixture-name",
                "limits",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    inv = json.loads(output.read_text(encoding="utf-8"))["investigation_id"]
    for field in ("status", "agents", "contributions", "events", "findings", "coverage", "usage"):
        assert main(["investigate", field, inv]) == 0
    assert (
        main(["investigate", "run", str(artifact), "--mode", "live", "--output", str(output)]) == 1
    )


def test_default_live_gate_blocks_before_provider_initialization(tmp_path):
    h = harness(tmp_path)
    h.settings.compact_limits.live_enabled = False
    result = h.service.run(h.request.model_copy(update={"mode": "live", "authorize_live": True}))
    assert result.status == "failed"
    assert result.errors["extraction"].startswith("live_validation_gate")
    assert result.usage.live_attempts == 0
    h.factory.assert_not_called()


def test_production_fixture_mode_is_disabled(tmp_path):
    h = harness(tmp_path)
    h.settings.app_env = "production"
    with pytest.raises(DocumentError, match="development-only"):
        h.service.run(h.request)
    h.factory.assert_not_called()


def test_zero_request_budget_is_enforced_without_sdk(tmp_path):
    h = harness(tmp_path)
    result = h.service.run(
        h.request.model_copy(update={"mode": "live", "authorize_live": True, "max_requests": 0})
    )
    assert result.status == "quota_blocked" and result.usage.live_attempts == 0
    h.factory.assert_not_called()


def test_incomplete_document_routes_to_deterministic_nodes(tmp_path):
    h = harness(tmp_path)
    h.parsed.content.status = "partial"
    result = h.service.run(h.request)
    assert result.status == "failed"
    assert "extraction" not in result.coverage.executed_nodes
    assert "challenger" in result.coverage.executed_nodes
    assert "coordinator" in result.coverage.executed_nodes
    h.factory.assert_not_called()


def test_resume_recovers_batches_saved_before_graph_checkpoint(tmp_path):
    h = harness(tmp_path)
    first = h.service.run(h.request)
    # Simulate an older graph checkpoint while the existing intelligence service has
    # already persisted successful batches. Remove shared cache to exercise recovery.
    older_analysis = first.analysis.model_copy(deep=True)
    older_analysis.batch_checkpoints = {}
    older = first.model_copy(
        update={
            "analysis": older_analysis,
            "phase_status": {"extraction": AgentStatus.partial},
            "completed_nodes": [],
            "pending_nodes": [],
        }
    )
    h.service.snapshots.save(older)
    with h.store.connection() as db:
        db.execute("DELETE FROM cache")
    h.gemini.fixtures = lambda *_: pytest.fail("Completed domain batches must not be replayed")
    resumed = h.service.run(h.request.model_copy(update={"resume_id": first.investigation_id}))
    assert resumed.status == "completed"
    assert resumed.usage.fixture_replays == 3
    assert len(resumed.analysis.batch_checkpoints) == 3
    h.factory.assert_not_called()
