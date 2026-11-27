"""Graph endpoints consume stored inputs only; no inference service is initialized."""

from typing import Literal

from app.document_processing.common import DocumentError
from app.knowledge_graph.construction import build_graph
from app.knowledge_graph.engine import GraphEngine
from app.schemas.formal import VerificationOverlay
from app.schemas.graphs import (
    GraphBuildRequest,
    GraphCoverage,
    GraphEdge,
    GraphMetrics,
    GraphNode,
    GraphQuery,
    GraphQueryResult,
    ImpactAnalysisResult,
    KnowledgeGraph,
    NodeType,
    RelationshipType,
    TraceabilityResult,
)
from app.storage.graphs import GraphStore
from app.storage.investigations import InvestigationStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore
from fastapi import APIRouter, Query


def graph_router(documents, intelligence):
    router = APIRouter(prefix="/api/v1/graphs", tags=["graphs"])
    store = GraphStore(intelligence, documents)

    def engine(identity):
        graph = store.get(identity)
        return GraphEngine(graph, documents.get(graph.metadata.document_id).content)

    @router.post("", response_model=KnowledgeGraph, status_code=201)
    def create(request: GraphBuildRequest):
        if request.analysis_id and request.investigation_id:
            raise DocumentError("incompatible_graph_input", "Select one semantic input.", 409)
        analysis = intelligence.get(request.analysis_id) if request.analysis_id else None
        investigation = (
            InvestigationStore(intelligence).get(request.investigation_id)
            if request.investigation_id
            else None
        )
        if (request.mode == "document_only" and (analysis or investigation)) or (
            request.mode == "validated_analysis" and investigation
        ):
            raise DocumentError("incompatible_graph_input", "Inputs do not match graph mode.", 409)
        try:
            return store.save(
                build_graph(
                    documents.get(request.document_id).content,
                    mode=request.mode,
                    analysis=analysis,
                    investigation=investigation,
                )
            )
        except ValueError as exc:
            raise DocumentError(
                "incompatible_graph_input", "Missing, invalid or incompatible graph inputs.", 409
            ) from exc

    @router.get("")
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return store.list(offset, limit)

    @router.get("/{graph_id}", response_model=KnowledgeGraph)
    def get(graph_id: str):
        return store.get(graph_id)

    @router.get("/{graph_id}/nodes", response_model=list[GraphNode])
    def nodes(
        graph_id: str,
        type: NodeType | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return [n for n in store.get(graph_id).nodes if type is None or n.type == type][
            offset : offset + limit
        ]

    @router.get("/{graph_id}/edges", response_model=list[GraphEdge])
    def edges(
        graph_id: str,
        type: RelationshipType | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return engine(graph_id).edges([type] if type else [])[offset : offset + limit]

    @router.get("/{graph_id}/metrics", response_model=GraphMetrics)
    def metrics(graph_id: str):
        return engine(graph_id).metrics()

    @router.get("/{graph_id}/verifications", response_model=list[VerificationOverlay])
    def verifications(
        graph_id: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)
    ):
        return VerificationStore(intelligence, documents).for_graph(graph_id, offset, limit)

    @router.get("/{graph_id}/simulations")
    def simulations(
        graph_id: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)
    ):
        return SimulationStore(intelligence, documents).for_graph(graph_id, offset, limit)

    @router.get("/{graph_id}/coverage", response_model=GraphCoverage)
    def coverage(graph_id: str):
        return engine(graph_id).coverage()

    @router.get("/{graph_id}/contradictions", response_model=list[GraphNode])
    def contradictions(graph_id: str, limit: int = Query(100, ge=1, le=1000)):
        return engine(graph_id).contradictions()[:limit]

    @router.get("/{graph_id}/nodes/{node_id}", response_model=GraphNode)
    def node(graph_id: str, node_id: str):
        return engine(graph_id).node(node_id)

    @router.get("/{graph_id}/nodes/{node_id}/dependencies")
    def dependencies(graph_id: str, node_id: str):
        return engine(graph_id).dependencies(node_id)

    @router.get("/{graph_id}/nodes/{node_id}/neighbors", response_model=GraphQueryResult)
    def neighbors(
        graph_id: str,
        node_id: str,
        direction: Literal["incoming", "outgoing", "both"] = "both",
        type: RelationshipType | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ):
        return engine(graph_id).query(
            GraphQuery(
                node_id=node_id,
                depth=1,
                direction=direction,
                relationship_types=[type] if type else [],
                limit=limit,
            )
        )

    @router.get("/{graph_id}/nodes/{node_id}/traceability", response_model=TraceabilityResult)
    def traceability(
        graph_id: str,
        node_id: str,
        depth: int = Query(2, ge=1, le=20),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return engine(graph_id).traceability(GraphQuery(node_id=node_id, depth=depth, limit=limit))

    @router.get("/{graph_id}/nodes/{node_id}/impact", response_model=ImpactAnalysisResult)
    def impact(
        graph_id: str,
        node_id: str,
        depth: int = Query(2, ge=1, le=20),
        limit: int = Query(100, ge=1, le=1000),
    ):
        return engine(graph_id).query(
            GraphQuery(node_id=node_id, depth=depth, limit=limit), impact=True
        )

    @router.get("/{graph_id}/export")
    def export(
        graph_id: str, format: Literal["json", "node_link", "graphml", "react_flow"] = "json"
    ):
        return engine(graph_id).export(format)

    return router
