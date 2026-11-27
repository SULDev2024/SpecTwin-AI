"""Checksummed integration/formalization snapshots in the existing SQLite namespace."""

import hashlib
import json
import re

from app.document_processing.common import DocumentError
from app.schemas.integration import FormalizationRun, IntegrationRun


class IntegrationStore:
    def __init__(self, intelligence):
        self.intelligence = intelligence

    def save(self, value):
        model = IntegrationRun if isinstance(value, IntegrationRun) else FormalizationRun
        value = model.model_validate(value.model_dump(mode="json"))
        identity = getattr(value, "execution_id", None) or value.formalization_id
        kind = "execution" if isinstance(value, IntegrationRun) else "formalization"
        body = value.model_dump_json()
        if len(body.encode()) > 10_000_000:
            raise DocumentError("integration_size", "Artifact exceeds bound.", 413)
        with self.intelligence.connection() as db:
            db.execute(
                (
                    "CREATE TABLE IF NOT EXISTS integration_artifacts(id TEXT PRIMARY "
                    "KEY,kind TEXT,body TEXT,checksum TEXT)"
                )
            )
            db.execute(
                "INSERT OR REPLACE INTO integration_artifacts VALUES (?,?,?,?)",
                (identity, kind, body, hashlib.sha256(body.encode()).hexdigest()),
            )
        return value

    def get(self, identity, kind="execution"):
        if not re.fullmatch(
            ("execution" if kind == "execution" else "formalization") + r"_[a-f0-9]{32}", identity
        ):
            raise DocumentError("integration_not_found", "Artifact unavailable.", 404)
        with self.intelligence.connection() as db:
            db.execute(
                (
                    "CREATE TABLE IF NOT EXISTS integration_artifacts(id TEXT PRIMARY "
                    "KEY,kind TEXT,body TEXT,checksum TEXT)"
                )
            )
            row = db.execute(
                "SELECT body,checksum FROM integration_artifacts WHERE id=? AND kind=?",
                (identity, kind),
            ).fetchone()
        if not row:
            raise DocumentError("integration_not_found", "Artifact unavailable.", 404)
        if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise DocumentError("integration_corrupt", "Artifact integrity differs.", 409)
        try:
            return (IntegrationRun if kind == "execution" else FormalizationRun).model_validate(
                json.loads(row[0])
            )
        except ValueError as exc:
            raise DocumentError("integration_corrupt", "Artifact structure differs.", 409) from exc

    def list(self, kind="execution", limit=100):
        with self.intelligence.connection() as db:
            db.execute(
                (
                    "CREATE TABLE IF NOT EXISTS integration_artifacts(id TEXT PRIMARY "
                    "KEY,kind TEXT,body TEXT,checksum TEXT)"
                )
            )
            rows = db.execute(
                "SELECT id FROM integration_artifacts WHERE kind=? ORDER BY rowid DESC LIMIT ?",
                (kind, min(max(limit, 1), 100)),
            ).fetchall()
        return [self.get(row[0], kind) for row in rows]
