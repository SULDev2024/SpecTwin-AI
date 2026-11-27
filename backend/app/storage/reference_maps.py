"""Append-only exact request maps, independent of mutable analysis checkpoints."""

import hashlib
import json

from app.document_processing.common import DocumentError
from app.schemas.references import ReferenceMap


class ReferenceMapStore:
    def __init__(self, intelligence):
        self.intelligence = intelligence

    @staticmethod
    def tables(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS reference_maps (id TEXT PRIMARY KEY,body TEXT,checksum TEXT);
            CREATE TABLE IF NOT EXISTS reference_map_operations (
                tracking_id TEXT PRIMARY KEY,map_id TEXT,body TEXT,checksum TEXT);
        """)

    def save(self, mapping):
        value = mapping.model_copy(deep=True)
        value.tracking = []
        value.provenance = "request_bound_mapping_snapshot"
        body = value.model_dump_json()
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self.intelligence.connection() as db:
            self.tables(db)
            existing = db.execute(
                "SELECT checksum FROM reference_maps WHERE id=?", (value.mapping_id,)
            ).fetchone()
            if existing and existing[0] != digest:
                raise DocumentError(
                    "immutable_reference_map", "Stored mapping cannot be overwritten.", 409
                )
            if not existing:
                db.execute(
                    "INSERT INTO reference_maps VALUES (?,?,?)", (value.mapping_id, body, digest)
                )
        return value.mapping_id

    def track(self, mapping, metric):
        body = json.dumps(
            dict(
                request_id=metric.request_id,
                provenance=metric.provenance,
                status=metric.status,
                cache_key=metric.cache_key,
            ),
            sort_keys=True,
        )
        with self.intelligence.connection() as db:
            self.tables(db)
            db.execute(
                "INSERT OR IGNORE INTO reference_map_operations VALUES (?,?,?,?)",
                (
                    metric.request_id,
                    mapping.mapping_id,
                    body,
                    hashlib.sha256(body.encode()).hexdigest(),
                ),
            )

    def get(self, identity):
        import re

        if not re.fullmatch(r"reference_map_[a-f0-9]{32}", identity):
            raise DocumentError("reference_map_not_found", "Mapping not found.", 404)
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT body,checksum FROM reference_maps WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("reference_map_not_found", "Mapping not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            return ReferenceMap.model_validate_json(row[0])
        except ValueError:
            raise DocumentError(
                "invalid_reference_map", "Stored mapping failed integrity checks.", 409
            ) from None
