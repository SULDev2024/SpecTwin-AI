from typing import Annotated

from app.document_processing.common import DocumentError
from app.schemas.documents import (
    DocumentChunk,
    DocumentSummary,
    ErrorResponse,
    EvidenceResult,
    ParsedDocument,
    RequirementCandidate,
    Section,
    UploadResult,
)
from app.storage.documents import DocumentRepository
from fastapi import APIRouter, File, Query, UploadFile
from starlette.concurrency import run_in_threadpool


def document_router(repository: DocumentRepository):
    router = APIRouter(
        prefix="/api/v1/documents",
        tags=["documents"],
        responses={code: {"model": ErrorResponse} for code in (400, 404, 413, 415, 422, 500)},
    )

    @router.post("/upload", response_model=UploadResult, status_code=201)
    async def upload(file: Annotated[UploadFile, File()]):
        try:
            data = await file.read(repository.settings.max_file_bytes + 1)
            if len(data) > repository.settings.max_file_bytes:
                raise DocumentError("file_too_large", "Document exceeds the upload limit.", 413)
            return await run_in_threadpool(repository.ingest, data, file.filename or "")
        finally:
            await file.close()

    @router.get("", response_model=list[DocumentSummary])
    def documents(
        offset: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=100)] = 50
    ):
        return repository.list(offset, limit)

    @router.get("/{document_id}", response_model=ParsedDocument)
    def document(document_id: str):
        return repository.get(document_id)

    @router.get("/{document_id}/sections", response_model=list[Section])
    def sections(document_id: str):
        return repository.get(document_id).content.sections

    @router.get("/{document_id}/requirements", response_model=list[RequirementCandidate])
    def requirements(document_id: str):
        return repository.get(document_id).content.requirements

    @router.get("/{document_id}/chunks", response_model=list[DocumentChunk])
    def chunks(document_id: str):
        return repository.get(document_id).content.chunks

    @router.get("/{document_id}/evidence/{source_id}", response_model=EvidenceResult)
    def evidence(document_id: str, source_id: str):
        return repository.evidence(document_id, source_id)

    return router


class UploadBodyLimit:
    """Bound the complete multipart request before FastAPI's form parser reads it."""

    def __init__(self, app, maximum):
        self.app, self.maximum = app, maximum

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != ("/api/v1/documents/upload")
        ):
            return await self.app(scope, receive, send)
        from fastapi.responses import JSONResponse

        async def reject():
            return await JSONResponse(
                status_code=413,
                content=ErrorResponse(
                    code="request_too_large", message="Upload request exceeds the configured limit."
                ).model_dump(),
            )(scope, receive, send)

        headers = dict(scope["headers"])
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = self.maximum + 1
        if length > self.maximum:
            return await reject()
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.maximum:
                return await reject()
            if not message.get("more_body"):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)
