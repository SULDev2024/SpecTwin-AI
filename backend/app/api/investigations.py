"""Typed synchronous investigation endpoints. GETs only read persisted snapshots."""

from app.document_processing.common import DocumentError
from app.schemas.investigations import (
    AgentContribution,
    AgentExecution,
    AgentFinding,
    InvestigationEvent,
    InvestigationRequest,
    InvestigationResult,
    WorkflowCoverage,
)
from app.services.gemini import GeminiService, InferenceError
from app.services.investigation_fixtures import load
from app.services.investigations import InvestigationService
from app.storage.investigations import InvestigationStore
from fastapi import APIRouter, Query


def investigation_router(settings, documents, store, client_factory=None):
    router = APIRouter(prefix="/api/v1/investigations")
    snapshots = InvestigationStore(store)

    @router.post("", response_model=InvestigationResult, status_code=201)
    def create(request: InvestigationRequest):
        if request.mode == "live" and not request.authorize_live:
            raise DocumentError(
                "live_not_authorized", "Explicit live authorization is required.", 403
            )
        fixtures = None
        if request.mode == "fixture":
            if settings.app_env == "production":
                raise DocumentError(
                    "fixture_disabled", "Synthetic fixtures are development-only.", 403
                )
            try:
                fixtures = load(request.fixture_name, documents.get(request.document_id).content)
            except InferenceError as exc:
                raise DocumentError(exc.category, exc.message, 422)
        service = InvestigationService(
            documents,
            store,
            GeminiService(settings, store, client_factory=client_factory, fixtures=fixtures),
        )
        return service.run(request)

    @router.get("")
    def listing(limit: int = Query(default=50, ge=1, le=100)):
        return snapshots.list(limit)

    @router.get("/{investigation_id}", response_model=InvestigationResult)
    def get(investigation_id: str):
        return snapshots.get(investigation_id)

    for field, model in {
        "agents": list[AgentExecution],
        "contributions": list[AgentContribution],
        "events": list[InvestigationEvent],
        "findings": list[AgentFinding],
        "coverage": WorkflowCoverage,
    }.items():

        def endpoint_for(name):
            def endpoint(investigation_id: str):
                value = snapshots.get(investigation_id)
                return getattr(
                    value, {"agents": "executions", "findings": "accepted_findings"}.get(name, name)
                )

            return endpoint

        router.add_api_route(
            "/{investigation_id}/" + field, endpoint_for(field), response_model=model
        )
    return router
