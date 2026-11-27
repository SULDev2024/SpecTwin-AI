"""Content-addressed local repository with atomic directory publication."""

import os
import re
import shutil
import threading
import uuid
from pathlib import Path

from app.document_processing.common import DocumentError, cache_identity, validate_input
from app.document_processing.engine import parse_document
from app.document_processing.evidence import all_references, retrieve_evidence
from app.schemas.documents import DocumentSummary, ParsedDocument, ParsingSettings, UploadResult
from pydantic import ValidationError

DOCUMENT_ID = re.compile(r"doc_[a-f0-9]{32}\Z")
SOURCE_ID = re.compile(r"src_[a-f0-9]{32}\Z")


class DocumentRepository:
    def __init__(self, root: Path, settings: ParsingSettings | None = None):
        self.root = Path(root).resolve()
        self.settings = settings or ParsingSettings()
        self._lock = threading.RLock()

    def _path(self, name):
        target = self.root / name
        if target.is_symlink() or target.resolve().parent != self.root:
            raise DocumentError(
                "unsafe_storage", "Storage path failed containment validation.", 500
            )
        return target

    def get(self, document_id: str) -> ParsedDocument:
        if not DOCUMENT_ID.fullmatch(document_id):
            raise DocumentError("document_not_found", "Document not found.", 404)
        directory = self._path(document_id)
        path = directory / "parsed.json"
        if not path.is_file():
            raise DocumentError("document_not_found", "Document not found.", 404)
        if path.is_symlink() or path.resolve().parent != directory.resolve():
            raise DocumentError(
                "unsafe_storage", "Storage path failed containment validation.", 500
            )
        try:
            parsed = ParsedDocument.model_validate_json(path.read_bytes())
            if parsed.content.document_id != document_id:
                raise ValueError("identity mismatch")
            return parsed
        except (ValueError, OSError, ValidationError):
            raise DocumentError(
                "storage_corrupt", "Stored document could not be read reliably.", 500
            )

    def ingest(self, data: bytes, filename: str) -> UploadResult:
        fmt = validate_input(data, filename, self.settings)
        document_id, _ = cache_identity(data, fmt, self.settings)
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = self._path(document_id)
            if target.exists():
                return UploadResult(
                    document=self.get(document_id), reused=True, submitted_filename=filename
                )
            parsed = parse_document(data, filename, self.settings)
            staging = self._path(".tmp-" + uuid.uuid4().hex)
            staging.mkdir()
            try:
                self._write(staging / ("original." + fmt), data)
                self._write(staging / "parsed.json", parsed.model_dump_json(indent=2).encode())
                try:
                    os.rename(staging, target)
                except OSError:
                    if target.exists():
                        return UploadResult(
                            document=self.get(document_id), reused=True, submitted_filename=filename
                        )
                    raise
            finally:
                if staging.exists():
                    # Generated directory is checked before recursive cleanup.
                    if staging.resolve().parent != self.root or staging.is_symlink():
                        raise DocumentError("unsafe_storage", "Unsafe temporary storage path.", 500)
                    shutil.rmtree(staging)
            return UploadResult(document=parsed, reused=False, submitted_filename=filename)

    @staticmethod
    def _write(path, data):
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def list(self, offset=0, limit=50) -> list[DocumentSummary]:
        if not self.root.exists():
            return []
        result = []
        names = sorted(
            path.name for path in self.root.iterdir() if DOCUMENT_ID.fullmatch(path.name)
        )
        for name in names[offset : offset + limit]:
            parsed = self.get(name)
            result.append(
                DocumentSummary(
                    document_id=name,
                    original_filename=parsed.metadata.original_filename,
                    file_format=parsed.content.file_format,
                    status=parsed.content.status,
                    file_size=parsed.metadata.file_size,
                    statistics=parsed.content.statistics,
                )
            )
        return result

    def evidence(self, document_id, source_id):
        if not SOURCE_ID.fullmatch(source_id):
            raise DocumentError("source_not_found", "Evidence source not found.", 404)
        document = self.get(document_id).content
        ref = next((ref for ref in all_references(document) if ref.source_id == source_id), None)
        if ref is None:
            raise DocumentError("source_not_found", "Evidence source not found.", 404)
        return retrieve_evidence(document, [ref])
