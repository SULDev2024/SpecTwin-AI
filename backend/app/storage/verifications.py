"""Transactional versioned results; GET never reruns a solver or changes a graph."""

import hashlib
import re

import z3
from app.document_processing.common import DocumentError
from app.schemas.formal import FORMALIZATION_VERSION, LANGUAGE_VERSION, VerificationResult
from app.storage.graphs import GraphStore
from app.storage.investigations import InvestigationStore
from app.verification.integration import overlay
from app.verification.solver import verification_identity, verify

TABLE = "CREATE TABLE IF NOT EXISTS verifications (id TEXT PRIMARY KEY, body TEXT, checksum TEXT)"
OVERLAYS = (
    "CREATE TABLE IF NOT EXISTS verification_overlays "
    "(id TEXT PRIMARY KEY, graph_id TEXT, verification_id TEXT, body TEXT)"
)


class VerificationStore:
    def __init__(self, intelligence, documents):
        self.intelligence, self.documents = intelligence, documents

    def context(self, request):
        document = self.documents.get(request.document_id).content
        if request.document_fingerprint != document.fingerprint:
            raise DocumentError("incompatible_verification", "Document fingerprint mismatch.", 409)
        graph = (
            GraphStore(self.intelligence, self.documents).get(request.graph_id)
            if (request.graph_id)
            else None
        )
        investigation = (
            InvestigationStore(self.intelligence).get(request.investigation_id)
            if (request.investigation_id)
            else None
        )
        analysis = self.intelligence.get(request.analysis_id) if request.analysis_id else None
        if investigation:
            if analysis and analysis != investigation.analysis:
                raise DocumentError(
                    "incompatible_verification", "Conflicting analysis inputs.", 409
                )
            analysis = investigation.analysis
        return document, graph, analysis, investigation

    def run(self, request):
        document, graph, analysis, investigation = self.context(request)
        result = verify(
            request, document, graph=graph, analysis=analysis, investigation=investigation
        )
        if graph:
            result.overlay = overlay(result, graph)
        return self.save(result)

    def save(self, result):
        VerificationResult.model_validate(result.model_dump(mode="json"))
        body = result.model_dump_json()
        if len(body.encode()) > 10_000_000:
            raise DocumentError("verification_size", "Verification exceeds storage limit.", 413)
        with self.intelligence.connection() as db:
            db.execute(TABLE)
            db.execute(OVERLAYS)
            db.execute(
                "INSERT OR REPLACE INTO verifications VALUES (?,?,?)",
                (result.verification_id, body, hashlib.sha256(body.encode()).hexdigest()),
            )
            if result.overlay:
                value = result.overlay
                db.execute(
                    "INSERT OR REPLACE INTO verification_overlays VALUES (?,?,?,?)",
                    (
                        value.overlay_id,
                        value.graph_id,
                        result.verification_id,
                        value.model_dump_json(),
                    ),
                )
        return result

    def get(self, identity):
        if not re.fullmatch(r"verification_[a-f0-9]{32}", identity):
            raise DocumentError("verification_not_found", "Verification not found.", 404)
        with self.intelligence.connection() as db:
            db.execute(TABLE)
            row = db.execute(
                "SELECT body,checksum FROM verifications WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("verification_not_found", "Verification not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            result = VerificationResult.model_validate_json(row[0])
            document, graph, analysis, investigation = self.context(result.request)
            version = {
                "analysis": analysis.model_dump(mode="json") if analysis else None,
                "investigation": investigation.model_dump(mode="json") if investigation else None,
                "graph": graph.graph_id if graph else None,
            }
            if (
                result.verification_id != identity
                or result.document_fingerprint != document.fingerprint
                or result.parser_version != document.parser_version
                or result.solver_version != z3.get_version_string()
                or result.request.language_version != LANGUAGE_VERSION
                or result.request.formalization_version != FORMALIZATION_VERSION
                or result.input_identity != verification_identity(result.request, document, version)
            ):
                raise ValueError("Incompatible stored verification")
            return result
        except (ValueError, TypeError, DocumentError) as exc:
            raise DocumentError(
                "invalid_verification", "Stored verification failed integrity checks.", 409
            ) from exc

    def list(self, offset=0, limit=50):
        with self.intelligence.connection() as db:
            db.execute(TABLE)
            rows = db.execute(
                "SELECT id FROM verifications ORDER BY id LIMIT ? OFFSET ?", (limit, offset)
            ).fetchall()
        result = []
        for row in rows:
            value = self.get(row[0])
            result.append(
                {
                    "verification_id": row[0],
                    "input_identity": value.input_identity,
                    "document_id": value.request.document_id,
                    "graph_id": value.request.graph_id,
                    "solver_status": value.solver_status,
                    "formal_status": value.formal_status,
                }
            )
        return result

    def for_graph(self, graph_id, offset=0, limit=50):
        GraphStore(self.intelligence, self.documents).get(graph_id)
        with self.intelligence.connection() as db:
            db.execute(TABLE)
            db.execute(OVERLAYS)
            rows = db.execute(
                "SELECT verification_id FROM verification_overlays WHERE graph_id=? "
                "ORDER BY verification_id LIMIT ? OFFSET ?",
                (graph_id, limit, offset),
            ).fetchall()
        values = [self.get(row[0]).overlay for row in rows]
        if any(value is None or value.graph_id != graph_id for value in values):
            raise DocumentError("invalid_verification", "Overlay ownership mismatch.", 409)
        return values
