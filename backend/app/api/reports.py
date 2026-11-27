"""Typed generation and immutable report retrieval; downloads never accept filesystem paths."""

from app.reporting.service import ReportService
from app.schemas.reports import ReportGenerationResult, ReportRequest
from fastapi import APIRouter, Query
from fastapi.responses import FileResponse


def report_router(settings, documents, intelligence):
    router = APIRouter(prefix="/api/v1/reports", tags=["reports"])
    service = ReportService(
        documents, intelligence, secrets=(settings.gemini_api_key.get_secret_value(),)
    )

    @router.post("", response_model=ReportGenerationResult, status_code=201)
    def create(request: ReportRequest):
        return service.generate(request)

    @router.get("")
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.store.list(offset, limit)

    @router.get("/{report_id}", response_model=ReportGenerationResult)
    def get(report_id: str):
        return service.store.get(report_id)

    @router.get("/{report_id}/manifest")
    def manifest(report_id: str):
        return service.store.get(report_id).manifest

    @router.get("/{report_id}/summary")
    def summary(report_id: str):
        return service.store.get(report_id).report.summary

    @router.get("/{report_id}/download")
    def download(report_id: str, format: str = Query("pdf", pattern=r"^(pdf|json|docx|html|md)$")):
        path = service.store.download(report_id, format)
        return FileResponse(
            path,
            filename="report." + format,
            media_type={
                "pdf": "application/pdf",
                "json": "application/json",
                "html": "text/html",
                "md": "text/markdown",
                "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            }[format],
        )

    return router
