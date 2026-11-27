"""Actual API mounting, Stage 5 impact and centralized Gemini cache/fixture isolation."""

import pytest
from app.core.config import Settings
from app.corrections.fixtures import fixture, impact_fixture
from app.corrections.generation import generate
from app.document_processing.common import DocumentError
from app.services.gemini import GeminiService
from fastapi.testclient import TestClient


def test_direction_aware_impact_includes_tests_api_and_rule_not_unrelated(tmp_path):
    _, _, w, graph = impact_fixture(tmp_path)
    assert "synthetic-1" in w.impact.affected_requirement_ids
    assert "synthetic-2" in w.impact.affected_requirement_ids
    assert "synthetic-3" in w.impact.affected_requirement_ids
    assert "synthetic-4" in w.impact.affected_requirement_ids
    assert "synthetic-5" not in w.impact.affected_requirement_ids
    assert len(w.impact.queries) == 1
    result = w.impact.queries[0]
    assert result.paths and result.edge_paths and result.categories
    assert "AcceptanceCriterion" in result.nodes_by_type
    assert "APIContract" in result.nodes_by_type
    edges = {e.edge_id: e for e in graph.edges}
    assert all(key in edges for path in result.edge_paths.values() for key in path)


def test_actual_api_crud_review_apply_and_gets_never_infer(tmp_path, monkeypatch):
    import app.main as module

    parsed, service, original, _ = fixture(tmp_path)
    monkeypatch.setattr(module, "DocumentRepository", lambda *a: service.documents)
    settings = Settings(
        _env_file=None,
        app_env="test",
        intelligence_storage_root=tmp_path,
        document_storage_root=tmp_path / "documents",
    )

    def forbidden(**kwargs):
        pytest.fail("Stage 9 must not initialize a provider")

    client = TestClient(module.create_app(settings, ai_client_factory=forbidden))
    response = client.post("/api/v1/corrections", json=original.request.model_dump(mode="json"))
    assert response.status_code == 201
    w = response.json()
    path = "/api/v1/corrections/" + w["correction_id"]
    for suffix in (
        "",
        "/alternatives",
        "/clarifications",
        "/diff",
        "/impact",
        "/comparison",
        "/history",
        "/export",
    ):
        assert client.get(path + suffix).status_code == 200
    assert client.get("/api/v1/corrections").status_code == 200
    assert (
        client.post(path + "/apply", json={"expected_sequence": w["sequence"]}).status_code == 409
    )
    question = w["questions"][0]["question_id"]
    response = client.post(
        path + "/clarifications",
        json=dict(
            expected_sequence=w["sequence"],
            question_id=question,
            disposition="unresolved",
            reviewer="synthetic-reviewer",
            provenance="synthetic_fixture",
        ),
    )
    assert response.status_code == 200
    w = response.json()
    response = client.post(
        path + "/review",
        json=dict(
            expected_sequence=w["sequence"],
            action="defer",
            reviewer="synthetic-reviewer",
            rationale="Insufficient policy input",
            provenance="synthetic_fixture",
        ),
    )
    assert response.status_code == 200 and response.json()["status"] == "deferred"
    assert client.get(f"/api/v1/documents/{parsed.content.document_id}/versions").status_code == 200
    assert client.get("/api/v1/corrections/../../.env").status_code in {404, 422}
    assert client.post(path + "/review", json={"action": "approve"}).status_code == 422


@pytest.mark.parametrize("mode", ["live", "cache_only"])
def test_generation_cannot_call_live_or_mix_synthetic_with_genuine_cache(tmp_path, mode):
    _, service, w, _ = fixture(tmp_path)
    settings = Settings(_env_file=None)
    provider = GeminiService(
        settings,
        service.intelligence,
        client_factory=lambda **kw: pytest.fail("No provider permitted"),
    )
    with pytest.raises(DocumentError):
        generate(service, [w.correction_id], provider, mode=mode)
    assert not service.intelligence.inspect_cache()


def test_fixture_generation_is_grounded_and_never_populates_genuine_cache(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    source = w.proposal.sources[0]
    target = w.proposal.requirement_ids[0]
    payload = dict(
        items=[
            dict(
                proposal_id=w.proposal.proposal_id,
                questions=["Which explicitly supplied business scope applies?"],
                alternatives=[
                    dict(
                        wording={target: "SYNTHETIC proposed clearer wording, not approved."},
                        intended_behavior="Explicit synthetic alternative",
                        assumptions=[],
                        advantages=[],
                        disadvantages=[],
                        required_clarification=["Confirm business interpretation"],
                        evidence=[
                            dict(source_id=source.source_id, quote=source.quote, match="exact")
                        ],
                    )
                ],
            )
        ],
        limitations=["Fixture only"],
    )
    provider = GeminiService(
        Settings(_env_file=None),
        service.intelligence,
        fixtures=lambda *a: payload,
        client_factory=lambda **kw: pytest.fail("No provider permitted"),
    )
    result = generate(service, [w.correction_id], provider, mode="fixture")
    assert result["metrics"].provenance == "fixture_replay"
    assert len(result["workspaces"][0].proposal.alternatives) == 1
    assert any(
        q.text == "Which explicitly supplied business scope applies?"
        for q in result["workspaces"][0].questions
    )
    assert not result["workspaces"][0].approval
    assert not service.intelligence.inspect_cache()


def test_incompatible_passport_and_correction_provenance_rejected(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    request = w.request.model_copy(update={"finding_id": "finding_" + "0" * 32})
    with pytest.raises(DocumentError):
        service.create(request)
    with pytest.raises(DocumentError):
        service.create(w.request.model_copy(update={"provenance": "existing_analysis"}))


def test_batch_duplicate_proposals_and_future_live_gate_refused_before_client(tmp_path):
    _, service, w, _ = fixture(tmp_path)
    other = service.create(w.request)
    provider = GeminiService(
        Settings(_env_file=None),
        service.intelligence,
        client_factory=lambda **kw: pytest.fail("No provider permitted"),
    )
    with pytest.raises(DocumentError) as exc:
        generate(service, [w.correction_id, other.correction_id], provider, mode="fixture")
    assert exc.value.code == "duplicate_proposal_batch"
    with pytest.raises(DocumentError):
        generate(
            service,
            [w.correction_id],
            provider,
            mode="live",
            authorize_live=True,
            max_requests=1,
            live_enabled=False,
        )
    assert service.intelligence.usage()["requests_attempted"] == 0
