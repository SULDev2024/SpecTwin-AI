"""Checksummed domain checkpoints with optimistic revisions and exclusive run leases."""

import hashlib
import re
import uuid
from contextlib import contextmanager

from app.document_processing.common import DocumentError
from app.schemas.investigations import InvestigationResult


class InvestigationStore:
    def __init__(self, intelligence):
        self.intelligence = intelligence

    @contextmanager
    def connection(self):
        with self.intelligence.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS investigations (
                  id TEXT PRIMARY KEY, revision INTEGER, updated REAL, body TEXT, checksum TEXT);
                CREATE TABLE IF NOT EXISTS investigation_leases (
                  id TEXT PRIMARY KEY, token TEXT, expires REAL);
            """)
            yield db

    def save(self, state):
        state = InvestigationResult.model_validate(state.model_dump())
        updated = state.model_copy(update={"revision": state.revision + 1})
        body = updated.model_dump_json()
        if len(body.encode()) > 50_000_000:
            raise DocumentError("investigation_size", "Investigation checkpoint is too large.", 413)
        checksum = hashlib.sha256(body.encode()).hexdigest()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT revision FROM investigations WHERE id=?", (state.investigation_id,)
            ).fetchone()
            if (row and row[0] != state.revision) or (not row and state.revision != 0):
                raise DocumentError(
                    "investigation_conflict", "Investigation was updated concurrently.", 409
                )
            db.execute(
                "INSERT OR REPLACE INTO investigations VALUES (?,?,?,?,?)",
                (
                    state.investigation_id,
                    updated.revision,
                    self.intelligence.clock(),
                    body,
                    checksum,
                ),
            )
        return updated

    def get(self, identity):
        if not re.fullmatch(r"investigation_[a-f0-9]{32}", identity):
            raise DocumentError("investigation_not_found", "Investigation not found.", 404)
        with self.connection() as db:
            row = db.execute(
                "SELECT body,checksum FROM investigations WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("investigation_not_found", "Investigation not found.", 404)
        if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise DocumentError(
                "investigation_corrupt",
                "Investigation checkpoint failed integrity validation.",
                500,
            )
        try:
            return InvestigationResult.model_validate_json(row[0])
        except ValueError:
            raise DocumentError(
                "investigation_corrupt", "Investigation checkpoint is invalid.", 500
            )

    def list(self, limit=50):
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM investigations ORDER BY updated DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "investigation_id": row[0],
                "document_id": (s := self.get(row[0])).document_id,
                "status": s.status,
                "provenance": s.execution_provenance,
            }
            for row in rows
        ]

    @contextmanager
    def lease(self, identity):
        token = uuid.uuid4().hex
        clock = self.intelligence.clock
        limits = self.intelligence.limits
        ttl = limits.max_requests_per_analysis * limits.timeout_seconds + 300
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT expires FROM investigation_leases WHERE id=?", (identity,)
            ).fetchone()
            if row and row[0] > clock():
                raise DocumentError(
                    "investigation_running", "Investigation is already running.", 409
                )
            db.execute(
                "INSERT OR REPLACE INTO investigation_leases VALUES (?,?,?)",
                (identity, token, clock() + ttl),
            )
        try:
            yield
        finally:
            with self.connection() as db:
                db.execute(
                    "DELETE FROM investigation_leases WHERE id=? AND token=?", (identity, token)
                )
