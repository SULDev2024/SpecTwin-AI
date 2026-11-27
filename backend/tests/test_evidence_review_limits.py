"""Batch budgeting, overlay integrity and isolated cache-only CLI behavior."""

import json

import pytest
from app.document_processing.common import DocumentError, stable_id
from app.evidence_verification.engine import run
from app.knowledge_graph.construction import build_graph
from app.services.analysis_cli import main as cli
from app.storage.graphs import GraphStore
from test_evidence_passports import semantic_setup, storage


def test_partial_review_budget_retains_unreviewed_claims(tmp_path):
    p, q, service, store, _, _, response, key = semantic_setup(tmp_path)
    candidate = q.candidates[0]
    second = candidate.claims[0].model_copy(deep=True)
    second.claim_id = stable_id("claim", "unreviewed second claim")
    candidate.claims.append(second)
    q.batch_size = 1
    store.put_cache(key, response.model_dump(mode="json"))
    result = run(q, p.content, gemini=service)
    assert result.coverage.semantic_reviewed_claims == 1
    assert result.coverage.semantic_not_run_claims == 1
    assert result.passports[0].decision.status == "partially_supported_finding"
    assert next(e for e in result.events if e["node"] == "semantic_review")["status"] == "partial"


def test_overlay_reconstruction_rejects_tampered_body(tmp_path):
    p, q, store, intelligence = storage(tmp_path)
    graph = GraphStore(intelligence, store.documents).save(build_graph(p.content, mode="synthetic"))
    q.graph_id = graph.graph_id
    store.run(q)
    assert store.overlays(graph.graph_id)
    with intelligence.connection() as db:
        db.execute("UPDATE evidence_overlays SET body='{}'")
    with pytest.raises(DocumentError) as exc:
        store.overlays(graph.graph_id)
    assert exc.value.code == "invalid_evidence_overlay"


def test_cache_only_cli_and_actual_live_plan_are_offline(tmp_path, monkeypatch):
    import app.core.config

    p, q, service, intelligence, *_ = semantic_setup(tmp_path)
    monkeypatch.setattr(
        app.core.config,
        "Settings",
        lambda: service.settings.model_copy(
            update={"intelligence_storage_root": intelligence.root}
        ),
    )
    source, request, output = (
        tmp_path / name for name in ("source.json", "request.json", "result.json")
    )
    source.write_text(p.model_dump_json(), encoding="utf-8")
    request.write_text(q.model_dump_json(), encoding="utf-8")
    assert (
        cli(
            [
                "evidence",
                "cache-only",
                str(source),
                "--request",
                str(request),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(output.read_bytes())["metrics"]["actual_live_requests"] == 0
    plan = tmp_path / "plan.json"
    assert (
        cli(
            [
                "evidence",
                "prepare-live",
                str(source),
                "--request",
                str(request),
                "--output",
                str(plan),
            ]
        )
        == 0
    )
    prepared = json.loads(plan.read_bytes())
    assert prepared["batches"][0]["estimated_input_tokens"] > 0
    assert prepared["batches"][0]["provider_requests"] == 0
    assert prepared["prompt_metadata"]["version"] == "8.0.0"
