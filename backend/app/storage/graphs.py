"""Checksummed graph snapshots in the existing SQLite storage namespace."""

import hashlib
import json
import re

from app.document_processing.common import DocumentError
from app.knowledge_graph.engine import GraphEngine
from app.schemas.graphs import KnowledgeGraph


class GraphStore:
    def __init__(self, intelligence, documents):
        self.intelligence, self.documents = intelligence, documents

    def save(self, graph):
        engine = GraphEngine(graph, self.documents.get(graph.metadata.document_id).content)
        body = graph.model_dump_json()
        if len(body.encode()) > 50_000_000:
            raise DocumentError("graph_size", "Graph exceeds storage size limit.", 413)
        with self.intelligence.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS knowledge_graphs "
                "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT, metrics TEXT, coverage TEXT)"
            )
            db.execute(
                "INSERT OR REPLACE INTO knowledge_graphs VALUES (?,?,?,?,?)",
                (
                    graph.graph_id,
                    body,
                    hashlib.sha256(body.encode()).hexdigest(),
                    engine.metrics().model_dump_json(),
                    engine.coverage().model_dump_json(),
                ),
            )
        return graph

    def get(self, identity):
        if not re.fullmatch(r"graph_[a-f0-9]{32}", identity):
            raise DocumentError("graph_not_found", "Graph not found.", 404)
        with self.intelligence.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS knowledge_graphs "
                "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT, metrics TEXT, coverage TEXT)"
            )
            row = db.execute(
                "SELECT body,checksum FROM knowledge_graphs WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("graph_not_found", "Graph not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            graph = KnowledgeGraph.model_validate_json(row[0])
            if graph.graph_id != identity:
                raise ValueError("Stored identity mismatch")
            GraphEngine(graph, self.documents.get(graph.metadata.document_id).content)
            return graph
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, DocumentError) as exc:
            raise DocumentError(
                "invalid_graph", "Stored graph failed integrity validation.", 409
            ) from exc

    def list(self, offset=0, limit=50):
        with self.intelligence.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS knowledge_graphs "
                "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT, metrics TEXT, coverage TEXT)"
            )
            rows = db.execute(
                "SELECT id FROM knowledge_graphs ORDER BY id LIMIT ? OFFSET ?", (limit, offset)
            ).fetchall()
        return [
            {"graph_id": row[0], "metadata": self.get(row[0]).metadata.model_dump(mode="json")}
            for row in rows
        ]
