"""Typed generation and immutable report retrieval; downloads never accept filesystem paths."""

from typing import Literal

from app.reporting.service import ReportService
from app.schemas.intelligence import StrictModel
from app.schemas.reports import ReportGenerationResult, ReportRequest
from fastapi import APIRouter, Query
from fastapi.responses import FileResponse


class ReportVariant(StrictModel):
    profile: Literal["executive", "full_technical"]


def report_router(settings, documents, intelligence, *, catalog=None):
    router = APIRouter(prefix="/api/v1/reports", tags=["reports"])
    service = ReportService(
        documents, intelligence, secrets=(settings.gemini_api_key.get_secret_value(),)
    )

    @router.post("", response_model=ReportGenerationResult, status_code=201)
    def create(request: ReportRequest):
        return service.generate(request)

    @router.get("")
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        if catalog:
            items = {x["report_id"]: x for x in service.store.list(0, 10000)}
            for entry in catalog.entries():
                manifest = entry["manifest"]
                items[manifest.report_id] = dict(
                    report_id=manifest.report_id,
                    generation_id=manifest.generation_id,
                    status=manifest.status,
                )
            return list(items.values())[offset : offset + limit]
        return service.store.list(offset, limit)

    @router.get("/{report_id}", response_model=ReportGenerationResult)
    def get(report_id: str):
        entry = catalog.select(run_id=report_id) if catalog else None
        if entry:
            return ReportGenerationResult(report=entry["report"], manifest=entry["manifest"])
        return service.store.get(report_id)

    @router.get("/{report_id}/manifest")
    def manifest(report_id: str):
        return get(report_id).manifest

    @router.post("/{report_id}/variant", status_code=201)
    def variant(report_id: str, body: ReportVariant):
        from app.document_processing.common import DocumentError
        from app.reporting.variants import generate

        if not catalog:
            raise DocumentError("report_context_missing", "Published report catalog required.", 409)
        return generate(catalog, report_id, body.profile, settings)

    @router.get("/{report_id}/summary")
    def summary(report_id: str):
        return get(report_id).report.summary

    @router.get("/{report_id}/download")
    def download(report_id: str, format: str = Query("pdf", pattern=r"^(pdf|json|docx|html|md)$")):
        entry = catalog.select(run_id=report_id) if catalog else None
        path = (
            catalog.download(entry, format) if entry else service.store.download(report_id, format)
        )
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
