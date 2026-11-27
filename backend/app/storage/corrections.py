"""Atomic optimistic workspaces, append-only history and compare-and-swap document heads."""

import hashlib
import json
import re

from app.document_processing.common import DocumentError
from app.schemas.corrections import CorrectionWorkspace


class CorrectionStore:
    def __init__(self, intelligence):
        self.intelligence = intelligence

    @staticmethod
    def tables(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS correction_workspaces
              (id TEXT PRIMARY KEY,seq INTEGER,body TEXT,checksum TEXT);
            CREATE TABLE IF NOT EXISTS correction_history
              (id TEXT,seq INTEGER,body TEXT,checksum TEXT,PRIMARY KEY(id,seq));
            CREATE TABLE IF NOT EXISTS correction_heads
              (document_id TEXT PRIMARY KEY,fingerprint TEXT,version TEXT,requirements TEXT);
            CREATE TABLE IF NOT EXISTS correction_revisions
              (id TEXT PRIMARY KEY,document_id TEXT,body TEXT,checksum TEXT);
        """)

    def head(self, document_id, fingerprint, requirements):
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT fingerprint,version,requirements FROM correction_heads WHERE document_id=?",
                (document_id,),
            ).fetchone()
        if not row:
            return fingerprint, dict(requirements)
        if row[0] != fingerprint:
            raise DocumentError("stale_document", "Original document fingerprint changed.", 409)
        return row[1], json.loads(row[2])

    def save(self, workspace, expected=None, *, apply=False):
        CorrectionWorkspace.model_validate_json(workspace.model_dump_json())
        body = workspace.model_dump_json()
        if len(body.encode()) > 10_000_000:
            raise DocumentError("correction_size", "Correction export exceeds limit.", 413)
        checksum = hashlib.sha256(body.encode()).hexdigest()
        with self.intelligence.connection() as db:
            self.tables(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT seq FROM correction_workspaces WHERE id=?", (workspace.correction_id,)
            ).fetchone()
            if (expected is None and row) or (
                expected is not None and (not row or row[0] != expected)
            ):
                raise DocumentError("stale_correction", "Correction sequence changed.", 409)
            if apply:
                revision = workspace.revision
                current = db.execute(
                    "SELECT version FROM correction_heads WHERE document_id=?",
                    (workspace.request.document_id,),
                ).fetchone()
                actual = current[0] if current else workspace.request.document_fingerprint
                if actual != revision.parent_version:
                    raise DocumentError(
                        "conflicting_revision", "Document head changed; re-review required.", 409
                    )
                db.execute(
                    "INSERT OR REPLACE INTO correction_heads VALUES (?,?,?,?)",
                    (
                        revision.document_id,
                        revision.original_fingerprint,
                        revision.fingerprint,
                        json.dumps(revision.requirements, ensure_ascii=False),
                    ),
                )
                revision_body = revision.model_dump_json()
                db.execute(
                    "INSERT INTO correction_revisions VALUES (?,?,?,?)",
                    (
                        revision.revision_id,
                        revision.document_id,
                        revision_body,
                        hashlib.sha256(revision_body.encode()).hexdigest(),
                    ),
                )
            db.execute(
                "INSERT OR REPLACE INTO correction_workspaces VALUES (?,?,?,?)",
                (workspace.correction_id, workspace.sequence, body, checksum),
            )
            db.execute(
                "INSERT INTO correction_history VALUES (?,?,?,?)",
                (workspace.correction_id, workspace.sequence, body, checksum),
            )
        return workspace

    def get(self, identity):
        if not re.fullmatch(r"correction_[a-f0-9]{32}", identity):
            raise DocumentError("correction_not_found", "Correction not found.", 404)
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT body,checksum FROM correction_workspaces WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("correction_not_found", "Correction not found.", 404)
        if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise DocumentError("invalid_correction", "Correction checksum differs.", 409)
        return CorrectionWorkspace.model_validate_json(row[0])

    def list(self, offset=0, limit=50):
        with self.intelligence.connection() as db:
            self.tables(db)
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM correction_workspaces ORDER BY id LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            ]
        return [
            dict(
                correction_id=w.correction_id,
                status=w.status,
                finding_id=w.finding.finding_id,
                document_id=w.request.document_id,
                sequence=w.sequence,
            )
            for w in map(self.get, ids)
        ]

    def history(self, identity):
        self.get(identity)
        with self.intelligence.connection() as db:
            self.tables(db)
            rows = db.execute(
                "SELECT body,checksum FROM correction_history WHERE id=? ORDER BY seq", (identity,)
            ).fetchall()
        values = []
        for body, checksum in rows:
            if hashlib.sha256(body.encode()).hexdigest() != checksum:
                raise DocumentError("invalid_history", "History checksum differs.", 409)
            values.append(CorrectionWorkspace.model_validate_json(body))
        return values

    def versions(self, document_id):
        with self.intelligence.connection() as db:
            self.tables(db)
            rows = db.execute(
                "SELECT body,checksum FROM correction_revisions WHERE document_id=? ORDER BY rowid",
                (document_id,),
            ).fetchall()
        result = []
        for body, checksum in rows:
            if hashlib.sha256(body.encode()).hexdigest() != checksum:
                raise DocumentError("invalid_revision", "Revision checksum differs.", 409)
            result.append(json.loads(body))
        return result
