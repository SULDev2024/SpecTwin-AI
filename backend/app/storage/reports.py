"Immutable report generations and bounded checksummed downloads, separate from usage ledgers."

import hashlib
import re
import sqlite3
from pathlib import Path

from app.document_processing.common import DocumentError
from app.schemas.reports import ReportGenerationResult


class ReportStore:
    def __init__(self, root):
        self.root = Path(root).absolute()
        self._safe(self.root)

    def _safe(self, path):
        if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
            raise DocumentError("unsafe_report_path", "Report storage link is unsafe.", 409)
        return path

    def directory(self, report_id, generation_id):
        if not re.fullmatch(r"report_[a-f0-9]{32}", report_id) or not re.fullmatch(
            r"generation_[a-f0-9]{32}", generation_id
        ):
            raise DocumentError("invalid_report_id", "Invalid report identifier.", 422)
        path = self._safe(self.root / report_id / generation_id)
        path.mkdir(parents=True, exist_ok=False)
        return path

    def connection(self):
        self._safe(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._safe(self.root / "report-index.sqlite3"))
        db.execute(
            (
                "CREATE TABLE IF NOT EXISTS reports (generation_id TEXT "
                "PRIMARY KEY, report_id TEXT, body TEXT, checksum TEXT)"
            )
        )
        return db

    def save(self, result):
        body = result.model_dump_json()
        if len(body.encode()) > 100_000_000:
            raise DocumentError("report_export_limit", "Report record exceeds limit.", 413)
        with self.connection() as db:
            db.execute(
                "INSERT INTO reports VALUES (?,?,?,?)",
                (
                    result.manifest.generation_id,
                    result.report.metadata.report_id,
                    body,
                    hashlib.sha256(body.encode()).hexdigest(),
                ),
            )
        return result

    def get(self, report_id):
        if not re.fullmatch(r"report_[a-f0-9]{32}", report_id):
            raise DocumentError("report_not_found", "Report not found.", 404)
        with self.connection() as db:
            row = db.execute(
                "SELECT body,checksum FROM reports WHERE report_id=? ORDER BY rowid DESC LIMIT 1",
                (report_id,),
            ).fetchone()
        if not row:
            raise DocumentError("report_not_found", "Report not found.", 404)
        if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
            raise DocumentError("report_corrupt", "Report checksum differs.", 409)
        return ReportGenerationResult.model_validate_json(row[0])

    def list(self, offset=0, limit=50):
        with self.connection() as db:
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT report_id FROM reports ORDER BY report_id LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            ]
        return [
            dict(
                report_id=i,
                generation_id=self.get(i).manifest.generation_id,
                status=self.get(i).manifest.status,
            )
            for i in ids
        ]

    def download(self, report_id, format):
        result = self.get(report_id)
        artifact = next((x for x in result.manifest.output_files if x.format == format), None)
        if not artifact or artifact.filename != "report." + format:
            raise DocumentError("report_format_unavailable", "Requested format unavailable.", 404)
        path = self._safe(self.root / report_id / result.manifest.generation_id / artifact.filename)
        if (
            not path.is_file()
            or path.stat().st_size != artifact.bytes
            or hashlib.sha256(path.read_bytes()).hexdigest() != artifact.sha256
        ):
            raise DocumentError("report_corrupt", "Report file failed integrity checks.", 409)
        return path
