"""Offline guards for controlled validation; no SDK client is initialized."""

from types import SimpleNamespace

from app.core.config import Settings
from app.document_processing.engine import parse_document
from app.services.preflight import preflight

from scripts.validate_stage03b import stage_valid, usage_snapshot


def test_stage_gate_rejects_empty_invalid_and_incomplete_assessments():
    result = SimpleNamespace(
        completed_steps=["extraction"],
        rejected=[],
        requirements=[],
        assessments=[],
        status="partial",
    )
    assert not stage_valid(result, "extraction")
    result.requirements = [SimpleNamespace(requirement_id="R1")]
    assert stage_valid(result, "extraction")
    result.rejected = ["unsupported item"]
    assert not stage_valid(result, "extraction")
    result.rejected = []
    result.completed_steps.append("individual")
    assert not stage_valid(result, "individual")
    result.assessments = [SimpleNamespace(requirement_id="R1")]
    assert stage_valid(result, "individual")
    result.completed_steps.append("global")
    assert not stage_valid(result, "global")
    result.status = "completed"
    assert stage_valid(result, "global")


def test_preflight_counts_only_unfinished_stages_against_remaining_budget():
    document = parse_document(b"# Rules\n\nREQ-1 Must return OK.\n", "synthetic.md").content
    settings = Settings(_env_file=None)
    plan = preflight(
        document,
        settings,
        requirements=[],
        prior_attempts=2,
        completed_stages=["extraction", "individual"],
    )
    assert plan["estimated_remaining_request_count"] == 1
    assert plan["remaining_request_budget"] == 1
    assert not plan["blockers"]
    exhausted = preflight(
        document,
        settings,
        requirements=[],
        prior_attempts=3,
        completed_stages=["extraction", "individual"],
    )
    assert exhausted["blockers"]


def test_unknown_provider_usage_is_not_reported_as_zero(monkeypatch):
    from scripts import validate_stage03b

    monkeypatch.setattr(
        validate_stage03b,
        "live_metrics",
        lambda _: [{"status": "failed", "http_status": 503, "total_tokens": None}],
    )
    result = usage_snapshot(SimpleNamespace(usage=lambda: {"reported_tokens": {"total_tokens": 0}}))
    assert result["reported_token_subtotals"] == {
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "total_tokens": None,
    }
    assert not result["token_usage_complete"]
    assert result["actual_live_attempts"] == 1
