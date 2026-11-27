from app.document_processing.common import DocumentError
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisMetrics,
    AnalysisRequest,
    AnalysisResult,
    DefectFinding,
    SemanticRequirement,
)
from app.services.fixtures import load_fixtures
from app.services.gemini import GeminiService, InferenceError
from app.services.intelligence import IntelligenceService
from fastapi import APIRouter, Query


def intelligence_router(settings, documents, store, client_factory=None):
    router = APIRouter(prefix="/api/v1")

    @router.post("/analyses", response_model=AnalysisResult, status_code=201)
    def create(request: AnalysisRequest):
        if request.mode == "live" and not request.authorize_live:
            raise DocumentError(
                "live_not_authorized", "Live inference requires explicit authorization.", 403
            )
        fixtures = None
        if request.mode == "fixture":
            try:
                fixtures = load_fixtures(
                    settings.intelligence_fixture_root,
                    request.fixture_name,
                    documents.get(request.document_id).content.fingerprint,
                )
            except InferenceError as exc:
                raise DocumentError(exc.category, exc.message, 422)
        provider = GeminiService(settings, store, client_factory=client_factory, fixtures=fixtures)
        return IntelligenceService(documents, store, provider).run(request)

    @router.get("/analyses")
    def analyses(limit: int = Query(default=50, ge=1, le=100)):
        return store.list(limit)

    @router.get("/analyses/{analysis_id}", response_model=AnalysisResult)
    def analysis(analysis_id: str):
        return store.get(analysis_id)

    for suffix in ("requirements", "findings", "coverage", "metrics"):

        def endpoint_for(field):
            def endpoint(analysis_id: str):
                return getattr(store.get(analysis_id), field)

            return endpoint

        models = {
            "requirements": list[SemanticRequirement],
            "findings": list[DefectFinding],
            "coverage": AnalysisCoverage,
            "metrics": AnalysisMetrics,
        }
        router.add_api_route(
            "/analyses/{analysis_id}/" + suffix,
            endpoint_for(suffix),
            methods=["GET"],
            response_model=models[suffix],
        )

    @router.get("/system/ai-usage")
    def usage():
        return store.usage()

    @router.get("/system/ai-cache")
    def cache():
        return store.inspect_cache()

    return router
