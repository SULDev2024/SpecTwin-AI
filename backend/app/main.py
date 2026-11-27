import logging

from app.api.corrections import correction_router
from app.api.documents import UploadBodyLimit, document_router
from app.api.evidence import evidence_router
from app.api.graphs import graph_router
from app.api.integration import integration_router
from app.api.intelligence import intelligence_router
from app.api.investigations import investigation_router
from app.api.reports import report_router
from app.api.simulations import simulation_router
from app.api.studios import studio_router
from app.api.verifications import VerificationBodyLimit, verification_router
from app.api.workbench import workbench_router
from app.core.config import Settings
from app.core.logging import configure_logging
from app.document_processing.common import DocumentError
from app.schemas.documents import ErrorResponse
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


def create_app(settings: Settings | None = None, *, ai_client_factory=None):
    settings = settings or Settings()
    configure_logging(settings.log_level)
    app = FastAPI(title="SpecTwin AI", version="0.3.0")
    repository = DocumentRepository(settings.document_storage_root, settings.document_limits)
    catalog = None
    if settings.website_submission_discovery:
        from app.storage.submissions import FederatedDocuments, SubmissionCatalog

        catalog = SubmissionCatalog()
        repository = FederatedDocuments(repository, catalog)
    app.include_router(document_router(repository))
    intelligence = IntelligenceStore(
        settings.intelligence_storage_root, settings.intelligence_limits
    )
    app.include_router(
        workbench_router(
            repository, intelligence, catalog=catalog, live_enabled=settings.website_live_enabled
        )
    )
    app.include_router(integration_router(settings, repository, intelligence))
    app.include_router(studio_router(repository, intelligence, catalog=catalog))
    app.include_router(correction_router(repository, intelligence, settings, catalog=catalog))
    app.include_router(report_router(settings, repository, intelligence, catalog=catalog))
    from app.api.website import website_router

    app.include_router(website_router(settings, repository, client_factory=ai_client_factory))
    app.add_middleware(
        VerificationBodyLimit,
        paths={"/api/v1/reports", "/api/v1/reports/*"},
        code="report_too_large",
        message="Report request body exceeds limit.",
    )
    from app.storage.corrections import CorrectionStore

    @app.get("/api/v1/documents/{document_id}/versions")
    def versions(document_id: str):
        document = repository.get(document_id).content
        return dict(
            original_fingerprint=document.fingerprint,
            revisions=CorrectionStore(intelligence).versions(document_id),
        )

    app.add_middleware(
        VerificationBodyLimit,
        paths={"/api/v1/corrections", "/api/v1/corrections/*"},
        code="correction_too_large",
        message="Correction request body exceeds limit.",
    )
    app.include_router(intelligence_router(settings, repository, intelligence, ai_client_factory))
    app.include_router(investigation_router(settings, repository, intelligence, ai_client_factory))
    app.include_router(graph_router(repository, intelligence))
    app.include_router(verification_router(repository, intelligence))
    app.include_router(simulation_router(repository, intelligence))
    app.include_router(evidence_router(settings, repository, intelligence, ai_client_factory))
    app.add_middleware(
        VerificationBodyLimit,
        paths={"/api/v1/evidence-verifications", "/api/v1/evidence-verifications/*"},
        code="evidence_too_large",
        message="Evidence verification body exceeds limit.",
    )
    app.add_middleware(
        VerificationBodyLimit,
        paths={
            "/api/v1/simulations",
            "/api/v1/simulations/validate",
            "/api/v1/simulations/compare",
            "/api/v1/simulations/witness",
            "/api/v1/simulations/*",
        },
        code="simulation_too_large",
        message="Simulation request body exceeds limit.",
    )
    app.add_middleware(VerificationBodyLimit)
    app.add_middleware(UploadBodyLimit, maximum=settings.document_limits.max_file_bytes + 65536)

    @app.exception_handler(DocumentError)
    async def document_error(request: Request, exc: DocumentError):
        return JSONResponse(
            status_code=exc.http_status,
            content=ErrorResponse(code=exc.code, message=exc.message).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content=ErrorResponse(
                code="invalid_request", message="Request fields or query parameters are invalid."
            ).model_dump(),
        )

    @app.exception_handler(Exception)
    async def handle_error(request: Request, exc: Exception):
        logging.getLogger("spectwin").error("request_failed")
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/v1/system/status")
    def status():
        return {
            "stage": 3,
            "version": "0.3.0",
            "environment": settings.app_env,
            "model": settings.gemini_model,
            "credentials_configured": bool(settings.gemini_api_key.get_secret_value()),
            "analysis_available": True,
        }

    return app


app = create_app()
