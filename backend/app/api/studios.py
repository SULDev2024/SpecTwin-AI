"""Scoped read-only adapters for the six Stage 12 studios; no inference or engine redesign."""

import json
from functools import lru_cache
from typing import Literal

from app.api.workbench import ROOT, WorkbenchData, WorkspaceKey, archived, summary
from app.document_processing.common import DocumentError
from app.knowledge_graph.construction import build_graph
from app.knowledge_graph.engine import GraphEngine
from app.schemas.documents import ParsedDocument
from app.schemas.formal import VerificationResult
from app.schemas.graphs import GraphQuery, ImpactAnalysisResult, KnowledgeGraph
from app.schemas.investigations import InvestigationResult
from app.services.investigations import InvestigationService
from app.storage.graphs import GraphStore
from fastapi import APIRouter, Query


@lru_cache(maxsize=1)
def investigation_demo():
    document = ParsedDocument.model_validate_json(
        (ROOT / "docs/artifacts/stage-04/synthetic-limits.parsed.json").read_bytes()
    )
    investigation = InvestigationResult.model_validate(
        json.loads((ROOT / "docs/artifacts/stage-04/limits.json").read_bytes())["investigation"]
    )
    if investigation.document_fingerprint != document.content.fingerprint:
        raise DocumentError("archive_mismatch", "Demonstration source differs.", 409)
    graph = build_graph(document.content, mode="synthetic", investigation=investigation)
    return WorkbenchData(
        workspace={"key": "synthetic", "read_only": True, "provenance": "synthetic_fixture"},
        document=document,
        documents=[summary(document)],
        analysis=investigation.analysis,
        investigations=[investigation],
        graph=graph,
        limitations=[
            "Separate archived synthetic investigation case; not the banking simulation source."
        ],
    )


@lru_cache(maxsize=1)
def numerical_demo():
    document = ParsedDocument.model_validate_json(
        (ROOT / "docs/artifacts/stage-06/synthetic-numeric_conflict.parsed.json").read_bytes()
    )
    result = VerificationResult.model_validate_json(
        (ROOT / "docs/artifacts/stage-06/synthetic-numeric_conflict.json").read_bytes()
    )
    if result.document_fingerprint != document.content.fingerprint:
        raise DocumentError("archive_mismatch", "Formal source differs.", 409)
    return WorkbenchData(
        workspace={"key": "synthetic", "read_only": True, "provenance": "synthetic_fixture"},
        document=document,
        documents=[summary(document)],
        graph=build_graph(document.content, mode="synthetic"),
        verifications=[result],
        limitations=["Separate archived numerical formal-model case."],
    )


def studio_router(documents, intelligence, *, catalog=None):
    router = APIRouter(prefix="/api/v1/studios", tags=["studios"])

    @router.get("/demonstrations/investigation", response_model=WorkbenchData)
    def demonstration():
        return investigation_demo().model_copy(deep=True)

    @router.get("/demonstrations/numerical", response_model=WorkbenchData)
    def numerical():
        return numerical_demo().model_copy(deep=True)

    def context(key, document_id, demo_case, run_id=None, graph_id=None):
        if catalog and key in {"local", "latest"}:
            entries = catalog.entries()
            entry = (
                catalog.official(entries=entries)
                if key == "latest"
                else catalog.select(document_id, run_id, entries=entries)
            )
            if entry:
                # Validate only the selected publication, not every historical analysis.
                bundle = catalog.bundle(entry, entries=entries)
                if graph_id and (not bundle.graph or bundle.graph.graph_id != graph_id):
                    raise DocumentError("graph_not_found", "Graph is outside selected run.", 404)
                return bundle.document, [bundle.graph] if bundle.graph else []
            if run_id:
                raise DocumentError("run_not_found", "Run is outside selected document.", 404)
        if key == "synthetic" and demo_case == "numerical":
            bundle = numerical_demo()
            return bundle.document, [bundle.graph]
        if key == "synthetic" and demo_case == "investigation":
            bundle = investigation_demo()
            return bundle.document, [bundle.graph]
        if key != "local":
            bundle = archived(key)
            if key == "latest":
                return bundle.document, [bundle.graph]
            if key == "pilot":
                original = KnowledgeGraph.model_validate_json(
                    (
                        ROOT / "docs/artifacts/stage-05/official-document-only.graph.json"
                    ).read_bytes()
                )
                return bundle.document, [bundle.graph, original]
            graph = build_graph(bundle.document.content, mode="synthetic")
            return bundle.document, [graph]
        if not document_id:
            raise DocumentError("source_required", "Select a document.", 404)
        document = documents.get(document_id)
        store = GraphStore(intelligence, documents)
        graphs = [
            store.get(x["graph_id"])
            for x in store.list(0, 100)
            if x["metadata"]["document_id"] == document_id
            and x["metadata"]["document_fingerprint"] == document.content.fingerprint
        ]
        return document, graphs

    @router.get("/workflow")
    def workflow():
        # Inspect the real compiled StateGraph; never invoke any node or provider.
        graph = InvestigationService(None, None, None).graph.get_graph()
        return {
            "nodes": list(graph.nodes),
            "edges": [
                {"source": e.source, "target": e.target, "conditional": e.conditional}
                for e in graph.edges
            ],
            "executed": False,
        }

    @router.get("/{key}/graphs", response_model=list[KnowledgeGraph])
    def graphs(
        key: WorkspaceKey,
        document_id: str | None = Query(None, pattern=r"^doc_[a-f0-9]{32}$"),
        demo_case: Literal["simulation", "investigation", "numerical"] = "simulation",
        run_id: str | None = Query(None, pattern=r"^report_[a-f0-9]{32}$"),
    ):
        return context(key, document_id, demo_case, run_id)[1]

    def engine(key, graph_id, document_id, demo_case, run_id=None):
        document, graphs = context(key, document_id, demo_case, run_id, graph_id)
        graph = next((g for g in graphs if g.graph_id == graph_id), None)
        if not graph:
            raise DocumentError("graph_not_found", "Graph is outside selected source context.", 404)
        return GraphEngine(graph, document.content)

    @router.get("/{key}/graphs/{graph_id}/export")
    def export(
        key: WorkspaceKey,
        graph_id: str,
        document_id: str | None = Query(None, pattern=r"^doc_[a-f0-9]{32}$"),
        demo_case: Literal["simulation", "investigation", "numerical"] = "simulation",
        run_id: str | None = Query(None, pattern=r"^report_[a-f0-9]{32}$"),
    ):
        return engine(key, graph_id, document_id, demo_case, run_id).export("react_flow")

    @router.get(
        "/{key}/graphs/{graph_id}/nodes/{node_id}/impact", response_model=ImpactAnalysisResult
    )
    def impact(
        key: WorkspaceKey,
        graph_id: str,
        node_id: str,
        depth: int = Query(2, ge=1, le=20),
        limit: int = Query(100, ge=1, le=1000),
        document_id: str | None = Query(None, pattern=r"^doc_[a-f0-9]{32}$"),
        demo_case: Literal["simulation", "investigation", "numerical"] = "simulation",
        run_id: str | None = Query(None, pattern=r"^report_[a-f0-9]{32}$"),
    ):
        return engine(key, graph_id, document_id, demo_case, run_id).query(
            GraphQuery(node_id=node_id, depth=depth, limit=limit), impact=True
        )

    return router
