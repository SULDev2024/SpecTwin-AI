import pytest
from app.api.studios import investigation_demo, numerical_demo, studio_router
from app.api.workbench import archived
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path):
    settings = Settings(_env_file=None)
    app = FastAPI()

    @app.exception_handler(DocumentError)
    async def error(request, exc):
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code})

    app.include_router(
        studio_router(
            DocumentRepository(tmp_path / "docs", settings.document_limits),
            IntelligenceStore(tmp_path / "ai", settings.intelligence_limits),
        )
    )
    return TestClient(app)


def test_persisted_graph_counts_and_exports(client):
    graphs = client.get("/api/v1/studios/pilot/graphs").json()
    assert {(len(g["nodes"]), len(g["edges"])) for g in graphs} == {(189, 337), (167, 298)}
    for graph in graphs:
        exported = client.get(f"/api/v1/studios/pilot/graphs/{graph['graph_id']}/export").json()
        assert {n["id"] for n in exported["nodes"]} == {n["node_id"] for n in graph["nodes"]}
        assert [(e["id"], e["source"], e["target"]) for e in exported["edges"]] == [
            (e["edge_id"], e["source"], e["target"]) for e in graph["edges"]
        ]


def test_impact_is_actual_bounded_backend_query(client):
    graph = client.get("/api/v1/studios/pilot/graphs").json()[0]
    node = next(n for n in graph["nodes"] if n["type"] == "FunctionalRequirement")
    path = f"/api/v1/studios/pilot/graphs/{graph['graph_id']}/nodes/{node['node_id']}/impact"
    result = client.get(path, params={"depth": 2, "limit": 2}).json()
    assert len(result["node_ids"]) <= 2
    edges = {e["edge_id"] for e in graph["edges"]}
    assert all(e in edges for path in result["edge_paths"].values() for e in path)
    assert client.get(path, params={"depth": 21}).status_code == 422


def test_graphs_cannot_cross_workspace_or_document(client):
    graph = client.get("/api/v1/studios/pilot/graphs").json()[0]
    assert (
        client.get(f"/api/v1/studios/synthetic/graphs/{graph['graph_id']}/export").status_code
        == 404
    )
    assert client.get("/api/v1/studios/local/graphs").status_code == 404
    assert (
        client.get("/api/v1/studios/pilot/graphs", params={"document_id": "../../.env"}).status_code
        == 422
    )


def test_synthetic_cases_are_separate_and_read_only(client):
    investigation = client.get("/api/v1/studios/demonstrations/investigation").json()
    numerical = client.get("/api/v1/studios/demonstrations/numerical").json()
    banking = archived("synthetic")
    assert (
        len(
            {
                investigation["document"]["content"]["fingerprint"],
                numerical["document"]["content"]["fingerprint"],
                banking.document.content.fingerprint,
            }
        )
        == 3
    )
    for case in [investigation, numerical]:
        assert case["workspace"] == {
            "key": "synthetic",
            "read_only": True,
            "provenance": "synthetic_fixture",
        }
        assert not case["live_execution_enabled"]
        assert (
            case["graph"]["metadata"]["document_fingerprint"]
            == case["document"]["content"]["fingerprint"]
        )
    assert investigation["investigations"][0]["configuration"]["mode"] == "fixture"
    assert numerical["verifications"][0]["solver_status"] == "unsat"
    assert numerical_demo().verifications[0].core
    assert investigation_demo().investigations[0].events


def test_workflow_is_real_compiled_definition_not_execution(client):
    result = client.get("/api/v1/studios/workflow").json()
    assert not result["executed"]
    assert len(result["nodes"]) == 17
    assert {"source": "prepare", "target": "blocked_dependents", "conditional": True} in result[
        "edges"
    ]
    assert "persist" in result["nodes"]


def test_publication_graph_is_scoped_to_one_selected_run():
    """Historical discovery must not load every publication or leak another run's graph."""
    from types import SimpleNamespace

    bundle = archived("synthetic")
    from app.knowledge_graph.construction import build_graph

    bundle = bundle.model_copy(
        update={"graph": build_graph(bundle.document.content, mode="synthetic")}
    )
    run_id = "report_" + "a" * 32
    selected = object()
    entries = [selected, object(), object()]
    calls = []

    def select(document_id, requested, *, entries):
        assert len(entries) == 3
        return (
            selected
            if document_id == bundle.document.content.document_id and requested == run_id
            else None
        )

    def load(entry, *, entries):
        assert entry is selected
        calls.append(entry)
        return bundle

    catalog = SimpleNamespace(entries=lambda: entries, select=select, bundle=load)
    app = FastAPI()

    @app.exception_handler(DocumentError)
    async def error(request, exc):
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code})

    app.include_router(studio_router(None, None, catalog=catalog))
    client = TestClient(app)
    params = dict(document_id=bundle.document.content.document_id, run_id=run_id)
    result = client.get("/api/v1/studios/local/graphs", params=params)
    assert result.status_code == 200
    assert len(result.json()) == len(calls) == 1
    wrong_graph = "graph_" + "f" * 32
    assert (
        client.get(f"/api/v1/studios/local/graphs/{wrong_graph}/export", params=params).status_code
        == 404
    )
    params["run_id"] = "report_" + "b" * 32
    assert client.get("/api/v1/studios/local/graphs", params=params).status_code == 404
    assert len(calls) == 2


def test_stage12_provider_guard_and_genuine_mutation_boundary():
    from app.workbench_stage12 import app

    with TestClient(app) as client:
        for endpoint in ["analyses", "investigations", "evidence-verifications"]:
            response = client.post(
                "/api/v1/" + endpoint, json={"mode": "live", "authorize_live": True}
            )
            assert response.status_code == 403
            assert response.json()["code"] == "stage12_live_disabled"
        pilot = archived("pilot")
        identity = pilot.corrections[0].correction_id
        assert (
            client.post(
                f"/api/v1/corrections/{identity}/apply", json={"expected_sequence": 1}
            ).status_code
            == 404
        )
        assert all(w.approval is None and w.revision is None for w in pilot.corrections)
