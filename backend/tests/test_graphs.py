"""Deterministic graph regressions, exclusively synthetic and fail-closed offline."""

import json
from types import SimpleNamespace

import networkx as nx
import pytest
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.document_processing.engine import parse_document
from app.knowledge_graph.construction import build_graph
from app.knowledge_graph.engine import GraphEngine, graph_identity
from app.knowledge_graph.fixtures import synthetic_document
from app.main import create_app
from app.schemas.graphs import GraphQuery, KnowledgeGraph
from app.schemas.graphs import NodeType as N
from app.schemas.graphs import RelationshipType as R
from app.schemas.intelligence import IntelligenceSettings
from app.schemas.investigations import InvestigationResult
from app.services.graph_cli import main
from app.storage.graphs import GraphStore
from app.storage.intelligence import IntelligenceStore
from fastapi.testclient import TestClient


@pytest.fixture
def graph():
    parsed = synthetic_document()
    artifact = build_graph(parsed.content, mode="synthetic")
    return parsed, artifact, GraphEngine(artifact, parsed.content)


def ids(engine):
    return {
        n.original_identifier: n.node_id for n in engine.artifact.nodes if n.original_identifier
    }


def reidentify(graph):
    graph.graph_id = graph_identity(graph.metadata, graph.nodes, graph.edges)
    return graph


def test_real_multigraph_and_stable_content(graph):
    parsed, artifact, engine = graph
    assert isinstance(engine.graph, nx.MultiDiGraph)
    assert artifact == build_graph(parsed.content, mode="synthetic")
    assert len(engine.edges([R.depends])) == 7
    assert len(engine.edges([R.references])) == 8
    assert len(engine.edges([R.tested])) == 1
    assert all(e.provenance.method == "synthetic" for e in artifact.edges)
    assert not engine.contradictions()


def test_dependency_direction_paths_and_isolation(graph):
    _, _, engine = graph
    identifiers = ids(engine)
    result = engine.dependencies(identifiers["REQ-3"])
    assert result["direct"] == [identifiers["REQ-2"]]
    assert set(result["upstream"]) == {identifiers["REQ-1"], identifiers["REQ-2"]}
    assert identifiers["REQ-8"] in result["downstream"]
    assert result["paths"][identifiers["REQ-1"]] == [
        identifiers["REQ-3"],
        identifiers["REQ-2"],
        identifiers["REQ-1"],
    ]
    assert result["cycles"] == []


@pytest.mark.parametrize("depth", [1, 2, 4])
def test_impact_depth_and_exclusion(graph, depth):
    _, _, engine = graph
    identifiers = ids(engine)
    result = engine.query(GraphQuery(node_id=identifiers["REQ-3"], depth=depth), impact=True)
    assert identifiers["REQ-2"] not in result.node_ids
    assert identifiers["REQ-1"] not in result.node_ids
    assert identifiers["REQ-4"] in result.node_ids
    assert max(len(p) - 1 for p in result.paths.values()) <= depth
    assert all(result.explanations.values())
    assert result.categories[identifiers["REQ-4"]] == "explicit_dependency"


def test_coverage_and_traceability(graph):
    _, _, engine = graph
    identifiers = ids(engine)
    coverage = engine.coverage()
    assert coverage.denominator == 8
    assert coverage.confirmed == [identifiers["REQ-2"]]
    assert coverage.confirmed_ratio == 1 / 8
    assert coverage.source_linked_ratio == 1
    assert not coverage.orphan_acceptance_criteria
    result = engine.traceability(GraphQuery(node_id=identifiers["REQ-2"], depth=1))
    assert identifiers["AC-1"] in result.node_ids
    assert any(engine.node(n).type == N.evidence for n in result.node_ids)
    assert result.sources
    assert all(len(p) == 2 for p in result.paths.values())


@pytest.mark.parametrize("format", ["json", "node_link", "graphml", "react_flow"])
def test_exports_and_reconstruction(graph, format):
    parsed, artifact, engine = graph
    result = engine.export(format)
    assert result == engine.export(format)
    if format == "json":
        restored = KnowledgeGraph.model_validate(result)
        assert GraphEngine(restored, parsed.content).metrics() == engine.metrics()
    elif format == "node_link":
        restored = nx.node_link_graph(result, edges="edges")
        assert restored.number_of_edges() == len(artifact.edges)
        assert restored.is_multigraph() and restored.is_directed()
    elif format == "graphml":
        restored = nx.parse_graphml(result, force_multigraph=True)
        assert restored.number_of_edges() == len(artifact.edges)
    else:
        assert {e["id"] for e in result["edges"]} == {e.edge_id for e in artifact.edges}
        assert result["nodes"][0]["data"]["sources"] is not None


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "duplicate_node",
        "duplicate_edge",
        "source",
        "document",
        "schema",
        "self",
        "direction",
        "identity",
    ],
)
def test_invalid_graph_rejected(graph, change):
    parsed, artifact, _ = graph
    graph = artifact.model_copy(deep=True)
    if change == "unknown":
        graph.edges[0].target = "unknown"
    elif change == "duplicate_node":
        graph.nodes.append(graph.nodes[0])
    elif change == "duplicate_edge":
        graph.edges.append(graph.edges[0])
    elif change == "source":
        next(n for n in graph.nodes if n.sources).sources[0].quote = "fabricated"
    elif change == "document":
        graph.nodes[0].document_id = "other"
    elif change == "schema":
        graph.metadata.schema_version = "future"
    elif change == "self":
        graph.edges[0].target = graph.edges[0].source
    elif change == "direction":
        e = next(e for e in graph.edges if e.type == R.supported)
        e.source, e.target = e.target, e.source
    else:
        graph.graph_id = "graph_" + "0" * 32
    if change != "identity":
        reidentify(graph)
    with pytest.raises((ValueError, DocumentError)):
        GraphEngine(graph, parsed.content)


def test_cycle_and_limits():
    parsed = parse_document(
        b"REQ-1: shall run; depends on REQ-2.\n\n"
        b"REQ-2: shall run; depends on REQ-1.\n\n"
        b"REQ-3: shall remain independent.",
        "synthetic.md",
    )
    engine = GraphEngine(build_graph(parsed.content), parsed.content)
    identifiers = ids(engine)
    assert len(engine.dependencies(identifiers["REQ-1"])["cycles"]) == 1
    assert engine.metrics().isolated_requirements == 1
    result = engine.query(GraphQuery(node_id=identifiers["REQ-1"], depth=20, limit=1), impact=True)
    assert len(result.node_ids) == 1 and result.truncated


def test_duplicate_original_ids_and_no_section_dependency():
    parsed = parse_document(
        b"# Requirements\n\nREQ-1: shall run.\n\nREQ-1: shall wait.\n\nREQ-2: depends on REQ-1.",
        "synthetic.md",
    )
    artifact = build_graph(parsed.content)
    assert len({n.node_id for n in artifact.nodes if n.original_identifier == "REQ-1"}) == 2
    assert {v.code for v in artifact.validation} == {
        "duplicate_original_identifier",
        "ambiguous_reference",
    }
    assert not GraphEngine(artifact, parsed.content).edges([R.depends])


@pytest.mark.parametrize("mode", ["validated_analysis", "investigation"])
def test_missing_semantics(graph, mode):
    with pytest.raises(ValueError):
        build_graph(graph[0].content, mode=mode)


def synthetic_investigation():
    from pathlib import Path

    folder = Path("docs/artifacts/stage-04")
    parsed = __import__("app.schemas.documents", fromlist=["ParsedDocument"]).ParsedDocument
    document = parsed.model_validate_json((folder / "synthetic-limits.parsed.json").read_bytes())
    investigation = InvestigationResult.model_validate(
        json.loads((folder / "limits.json").read_bytes())["investigation"]
    )
    return document, investigation


def test_investigation_provenance_and_hyperedge():
    parsed, investigation = synthetic_investigation()
    graph = build_graph(parsed.content, mode="synthetic", investigation=investigation)
    engine = GraphEngine(graph, parsed.content)
    assert len(engine.contradictions()) == 1
    assert len(engine.edges([R.finding])) == 2
    assert not engine.edges([R.contradicts])
    finding = engine.contradictions()[0]
    assert finding.payload["severity"] == investigation.accepted_findings[0].finding.severity
    assert graph.metadata.input_provenance["investigation"]["contributions"]
    with pytest.raises(ValueError):
        build_graph(parsed.content, mode="investigation", investigation=investigation)
    with pytest.raises(ValueError):
        build_graph(synthetic_document().content, mode="synthetic", investigation=investigation)


def test_analysis_unknown_ids_and_invalid_evidence():
    parsed, investigation = synthetic_investigation()
    analysis = investigation.analysis.model_copy(deep=True)
    analysis.requirements[0].related_requirement_ids = ["unknown"]
    with pytest.raises(ValueError):
        build_graph(parsed.content, mode="synthetic", analysis=analysis)
    analysis.requirements[0].related_requirement_ids = []
    analysis.requirements[0].evidence[0].reference.quote = "invalid"
    with pytest.raises(DocumentError):
        build_graph(parsed.content, mode="synthetic", analysis=analysis)


def test_storage_integrity_and_version(graph, tmp_path):
    parsed, artifact, _ = graph
    store = GraphStore(
        IntelligenceStore(tmp_path, IntelligenceSettings()), SimpleNamespace(get=lambda _: parsed)
    )
    store.save(artifact)
    assert store.get(artifact.graph_id) == artifact
    assert len(store.list()) == 1
    with store.intelligence.connection() as db:
        db.execute("UPDATE knowledge_graphs SET body='{}'")
    with pytest.raises(DocumentError):
        store.get(artifact.graph_id)
    changed = synthetic_document(9)
    assert build_graph(changed.content).graph_id != artifact.graph_id


def test_api_no_provider_calls(tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("Provider initialization forbidden")

    settings = Settings(
        _env_file=None,
        gemini_api_key="",
        app_env="test",
        document_storage_root=tmp_path / "docs",
        intelligence_storage_root=tmp_path / "ai",
    )
    client = TestClient(create_app(settings, ai_client_factory=forbidden))
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("synthetic.md", b"REQ-1: shall run.\n\nREQ-2: depends on REQ-1.")},
    )
    document = response.json()["document"]["content"]["document_id"]
    result = client.post("/api/v1/graphs", json={"document_id": document})
    assert result.status_code == 201
    graph = result.json()
    root = "/api/v1/graphs/" + graph["graph_id"]
    assert client.get("/api/v1/graphs").status_code == 200
    for suffix in [
        "",
        "/nodes",
        "/edges",
        "/metrics",
        "/coverage",
        "/contradictions",
        "/export?format=react_flow",
        "/export?format=graphml",
    ]:
        assert client.get(root + suffix).status_code == 200
    node = next(n["node_id"] for n in graph["nodes"] if n["original_identifier"] == "REQ-1")
    for suffix in ["", "/impact", "/traceability", "/neighbors", "/dependencies"]:
        assert client.get(root + "/nodes/" + node + suffix).status_code == 200
    assert client.get(root + "/nodes/" + node + "/impact?depth=0").status_code == 422
    assert client.get("/api/v1/graphs/invalid").status_code == 404
    assert client.get(root + "/nodes/unknown").status_code == 404
    assert (
        client.post(
            "/api/v1/graphs", json={"document_id": document, "mode": "validated_analysis"}
        ).status_code
        == 409
    )


@pytest.mark.parametrize(
    "command",
    ["metrics", "coverage", "contradictions", "dependencies", "traceability", "impact", "export"],
)
def test_cli_offline(graph, tmp_path, command):
    parsed, artifact, engine = graph
    document_path, graph_path, output = [
        tmp_path / n for n in ["doc.json", "graph.json", "out.json"]
    ]
    document_path.write_text(parsed.model_dump_json(), encoding="utf-8")
    graph_path.write_text(artifact.model_dump_json(), encoding="utf-8")
    assert (
        main(
            [
                command,
                str(document_path),
                "--graph",
                str(graph_path),
                "--node",
                ids(engine)["REQ-1"],
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert json.loads(output.read_bytes()) is not None


def test_semantic_business_test_api_impact():
    from app.knowledge_graph.fixtures import semantic_fixture

    parsed, analysis = semantic_fixture()
    artifact = build_graph(parsed.content, mode="synthetic", analysis=analysis)
    engine = GraphEngine(artifact, parsed.content)
    identifiers = ids(engine)
    result = engine.query(GraphQuery(node_id=identifiers["REQ-1"], depth=3), impact=True)
    assert {N.business_rule, N.acceptance, N.api} <= {engine.node(n).type for n in result.node_ids}
    assert identifiers["REQ-4"] not in result.node_ids
    assert len(engine.edges([R.implemented])) == 1
    assert len(engine.edges([R.constrains])) == 1
    assert engine.coverage().denominator == 4


def test_symmetric_candidate_semantic_mapping():
    from app.knowledge_graph.fixtures import semantic_fixture

    parsed, analysis = semantic_fixture(explicit_test=False)
    analysis.requirements[2].related_requirement_ids = [analysis.requirements[1].requirement_id]
    analysis.requirements[1].related_requirement_ids = [analysis.requirements[2].requirement_id]
    engine = GraphEngine(
        build_graph(parsed.content, mode="synthetic", analysis=analysis), parsed.content
    )
    related = engine.edges([R.related])
    assert len(related) == 1 and related[0].source < related[0].target
    assert engine.coverage().candidate == [ids(engine)["REQ-2"]]
    assert engine.coverage().confirmed == []
    for start in [related[0].source, related[0].target]:
        result = engine.query(
            GraphQuery(node_id=start, depth=1, direction="outgoing", relationship_types=[R.related])
        )
        assert len(result.node_ids) == 1


@pytest.mark.parametrize("kind", ["actor", "constraints", "multi_party", "rejected", "unknown"])
def test_semantic_extensions_and_conflict_validation(kind):
    parsed, investigation = synthetic_investigation()
    analysis = investigation.analysis.model_copy(deep=True)
    if kind == "actor":
        analysis.requirements[0].actor = "Synthetic operator"
    elif kind == "constraints":
        analysis.requirements[0].constraints = ["Retain records for review"]
    elif kind == "multi_party":
        third = analysis.requirements[0].model_copy(deep=True)
        third.requirement_id = "synthetic-third"
        third.original_identifier = "SYN-THIRD"
        analysis.requirements.append(third)
        analysis.findings[0].requirement_ids.append(third.requirement_id)
    elif kind == "rejected":
        from app.schemas.intelligence import VerificationStatus

        analysis.findings[0].verification_status = VerificationStatus.rejected
    else:
        analysis.findings[0].requirement_ids.append("unknown")
    if kind in {"rejected", "unknown"}:
        with pytest.raises(ValueError):
            build_graph(parsed.content, mode="synthetic", analysis=analysis)
        return
    engine = GraphEngine(
        build_graph(parsed.content, mode="synthetic", analysis=analysis), parsed.content
    )
    if kind == "actor":
        assert any(n.type == N.actor for n in engine.artifact.nodes)
    elif kind == "constraints":
        assert len(engine.edges([R.constrains])) == 1
    else:
        assert len(engine.contradictions()[0].payload["requirement_ids"]) == 3
        assert len(engine.edges([R.finding])) == 3
        assert not engine.edges([R.contradicts])
        assert len(engine.integration_context()["candidate_conflict_sets"]) == 1


@pytest.mark.parametrize("mode", ["validated_analysis", "investigation"])
def test_compatible_production_contract_with_synthetic_content(mode):
    # Exercise saved-provider schema branch on generic synthetic content. No provider is invoked.
    parsed, investigation = synthetic_investigation()
    analysis = investigation.analysis.model_copy(deep=True)
    analysis.request.mode = "cache_only"
    for requirement in analysis.requirements:
        requirement.extraction_method = "gemini"
    investigation = investigation.model_copy(update={"analysis": analysis})
    graph = build_graph(
        parsed.content,
        mode=mode,
        analysis=analysis,
        investigation=investigation if mode == "investigation" else None,
    )
    assert graph.metadata.mode == mode
    assert graph.metadata.analysis_id == analysis.analysis_id
    assert GraphEngine(graph, parsed.content).metrics().total_nodes > 0


def test_unresolved_reference_and_disconnected_empty_document():
    parsed = parse_document(b"REQ-1: shall run; depends on REQ-999.", "synthetic.md")
    engine = GraphEngine(build_graph(parsed.content), parsed.content)
    assert [v.code for v in engine.artifact.validation] == ["unresolved_reference"]
    assert not engine.edges([R.depends])
    plain = parse_document(b"Descriptive content only.", "synthetic.txt")
    engine = GraphEngine(build_graph(plain.content), plain.content)
    assert engine.coverage().denominator == 0
    assert engine.coverage().confirmed_ratio is None
    assert len(engine.components()) == 1


def test_creation_and_reconstruction_stay_consistent(graph):
    parsed, artifact, engine = graph
    candidate = next(n for n in artifact.nodes if n.original_identifier)
    added = candidate.model_copy(update={"node_id": "node_" + "a" * 32}, deep=True)
    engine.add_node(added)
    assert engine.node(added.node_id) == added
    assert engine.metrics().total_nodes == len(artifact.nodes)
    assert (
        GraphEngine(
            KnowledgeGraph.model_validate_json(artifact.model_dump_json()), parsed.content
        ).node(added.node_id)
        == added
    )
    assert engine.edge(artifact.edges[0].edge_id) == artifact.edges[0]


def test_cli_build_and_demo(graph, tmp_path):
    parsed = graph[0]
    path, output = tmp_path / "doc.json", tmp_path / "graph.json"
    path.write_text(parsed.model_dump_json(), encoding="utf-8")
    assert main(["build", str(path), "--output", str(output)]) == 0
    assert KnowledgeGraph.model_validate_json(output.read_bytes()).metadata.mode == "document_only"
    assert main(["demo", str(path), "--output", str(output)]) == 0
    assert KnowledgeGraph.model_validate_json(output.read_bytes()).metadata.mode == "synthetic"
    assert (
        main(["metrics", str(path), "--graph", str(output), "--output", str(tmp_path / ".env")])
        == 1
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_candidate_link_orientation(reverse):
    from app.knowledge_graph.fixtures import semantic_fixture

    parsed, analysis = semantic_fixture(explicit_test=False)
    a, b = (1, 2) if reverse else (2, 1)
    analysis.requirements[a].related_requirement_ids = [analysis.requirements[b].requirement_id]
    engine = GraphEngine(
        build_graph(parsed.content, mode="synthetic", analysis=analysis), parsed.content
    )
    assert engine.coverage().candidate == [ids(engine)["REQ-2"]]


def test_semantic_paraphrase_cannot_create_explicit_dependency():
    from app.knowledge_graph.fixtures import semantic_fixture

    parsed, analysis = semantic_fixture()
    analysis.requirements[-1].statement += " depends on REQ-1."
    engine = GraphEngine(
        build_graph(parsed.content, mode="synthetic", analysis=analysis), parsed.content
    )
    independent = ids(engine)["REQ-4"]
    assert not any(e.source == independent for e in engine.edges([R.depends, R.references]))


def test_traceability_does_not_flood_sibling_requirements():
    parsed = parse_document(b"# Section\n\nREQ-1: shall run.\n\nREQ-2: shall wait.", "synthetic.md")
    engine = GraphEngine(build_graph(parsed.content), parsed.content)
    identifiers = ids(engine)
    result = engine.traceability(GraphQuery(node_id=identifiers["REQ-1"], depth=5))
    assert identifiers["REQ-2"] not in result.node_ids
    assert any(engine.node(n).type == N.section for n in result.node_ids)
