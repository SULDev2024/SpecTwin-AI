"""Exact complete-JSON capture and partial validation, separate from success caches."""

import hashlib
import json
from datetime import UTC, datetime

from app.document_processing.common import DocumentError, stable_id
from app.schemas.references import ReferenceMap


class ConsistencyStore:
    def __init__(self, intelligence, secrets=()):
        self.intelligence, self.secrets = intelligence, tuple(s for s in secrets if s)

    @staticmethod
    def tables(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS consistency_captures
              (id TEXT PRIMARY KEY,body TEXT,checksum TEXT);
            CREATE TABLE IF NOT EXISTS consistency_validations
              (id TEXT PRIMARY KEY,body TEXT,checksum TEXT);
        """)

    def _save(self, table, identity, value):
        if table not in {"consistency_captures", "consistency_validations"}:
            raise ValueError("Unsupported consistency table")
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(body.encode()) > 5_000_000 or any(s in body for s in self.secrets):
            raise DocumentError(
                "consistency_capture_withheld", "Capture size/security constraint failed.", 413
            )
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self.intelligence.connection() as db:
            self.tables(db)
            existing = db.execute(
                f"SELECT checksum FROM {table} WHERE id=?", (identity,)
            ).fetchone()
            if existing and existing[0] != digest:
                raise DocumentError(
                    "immutable_consistency_record",
                    "Prior consistency record cannot be overwritten.",
                    409,
                )
            if not existing:
                db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (identity, body, digest))
        return identity

    def capture(self, stage, raw, metric, mapping):
        if stage != "compact_global":
            return None
        if len(raw.encode()) > 2_000_000:
            raise DocumentError("consistency_capture_size", "Response exceeds capture size.", 413)
        identity = stable_id(
            "consistency_capture",
            mapping.mapping_id,
            metric.request_id,
            hashlib.sha256(raw.encode()).hexdigest(),
        )
        value = dict(
            capture_id=identity,
            version="3d.1",
            stage=stage,
            raw_text=raw,
            raw_sha256=hashlib.sha256(raw.encode()).hexdigest(),
            mapping=mapping.model_dump(mode="json"),
            provenance=metric.provenance,
            application_request_id=metric.request_id,
            http_status=metric.http_status,
            returned_model=metric.returned_model,
            finish_reasons=metric.finish_reasons,
            captured_at=datetime.now(UTC).isoformat(),
            qualification=(
                "Complete JSON audit capture before finding validation; "
                "not a successful inference cache entry."
            ),
        )
        self._save("consistency_captures", identity, value)
        return identity

    def save_validation(self, identity, report, provenance):
        value = dict(
            version="3d.1",
            capture_id=identity,
            report=report.model_dump(mode="json"),
            provenance=provenance,
            genuine_success_cache_entry=False,
        )
        key = stable_id("consistency_validation", value)
        return self._save("consistency_validations", key, value)

    def get_capture(self, identity):
        import re

        if not re.fullmatch(r"consistency_capture_[a-f0-9]{32}", identity):
            raise DocumentError("capture_not_found", "Capture not found.", 404)
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT body,checksum FROM consistency_captures WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("capture_not_found", "Capture not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            value = json.loads(row[0])
            mapping = ReferenceMap.model_validate(value["mapping"])
            if identity != stable_id(
                "consistency_capture",
                mapping.mapping_id,
                value["application_request_id"],
                value["raw_sha256"],
            ):
                raise ValueError("Capture identity mismatch")
            if (
                value["version"] != "3d.1"
                or value["capture_id"] != identity
                or (hashlib.sha256(value["raw_text"].encode()).hexdigest() != value["raw_sha256"])
            ):
                raise ValueError("Capture identity/content differs")
            return value
        except (ValueError, TypeError, KeyError):
            raise DocumentError(
                "invalid_capture", "Capture failed integrity/version checks.", 409
            ) from None
