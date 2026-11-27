# ruff: noqa: F811
"""Final coordinator gates and actual existing phase services with mocked transport only."""

from types import SimpleNamespace

import pytest
from app.document_processing.common import DocumentError
from app.submission import execute
from test_integration13b0 import ROOT, handoff  # noqa: F401


def arguments(h, cap=3):
    return SimpleNamespace(
        mode="live",
        authorize_live=True,
        max_live_requests=cap,
        input=ROOT / "data/samples/requirements.md",
        output_dir=h.tmp_path / "docs/artifacts/stage-13b/submission",
    )


def test_coordinator_mock_full_pipeline(handoff, monkeypatch):
    h = handoff
    monkeypatch.setattr("app.submission.ROOT", h.tmp_path)
    receipt = execute(arguments(h), settings=h.settings, client_factory=h.factory)
    assert [p for p, _ in h.calls] == ["extraction", "individual", "global"]
    assert receipt["actual_provider_attempts"] == 3
    assert receipt["artifacts"]["report"]
    assert (arguments(h).output_dir / "submission-manifest.json").exists()


def test_coordinator_budget_exhaustion_still_reports(handoff, monkeypatch):
    h = handoff
    monkeypatch.setattr("app.submission.ROOT", h.tmp_path)
    receipt = execute(arguments(h, 1), settings=h.settings, client_factory=h.factory)
    assert len(h.calls) == 1 and receipt["actual_provider_attempts"] == 1
    assert receipt["status"] == "partial" and receipt["artifacts"]["report"]


def test_coordinator_failure_stops_and_preserves_report(handoff, monkeypatch):
    h = handoff
    monkeypatch.setattr("app.submission.ROOT", h.tmp_path)
    h.client.models.generate_content.side_effect = RuntimeError("Synthetic transport failure")
    receipt = execute(arguments(h), settings=h.settings, client_factory=h.factory)
    assert h.client.models.generate_content.call_count == 1
    assert receipt["actual_provider_attempts"] == 1 and receipt["artifacts"]["report"]


@pytest.mark.parametrize("cap,authorize", [(0, True), (31, True), (3, False)])
def test_coordinator_authorization_precedes_provider(handoff, monkeypatch, cap, authorize):
    h = handoff
    monkeypatch.setattr("app.submission.ROOT", h.tmp_path)
    args = arguments(h, cap)
    args.authorize_live = authorize
    with pytest.raises(DocumentError):
        execute(args, settings=h.settings, client_factory=h.factory)
    h.factory.assert_not_called()
