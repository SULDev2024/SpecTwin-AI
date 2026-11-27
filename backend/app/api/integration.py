"""Stage 13A HTTP surface: synchronous offline execution and persisted status only."""

from app.integration.execution import ExecutionService
from app.schemas.integration import IntegrationRequest, IntegrationRun
from app.storage.integration import IntegrationStore
from fastapi import APIRouter, Query


def integration_router(settings, documents, intelligence):
    router = APIRouter(prefix="/api/v1/executions", tags=["offline-integration"])

    @router.post("", response_model=IntegrationRun, status_code=201)
    def create(request: IntegrationRequest):
        return ExecutionService(documents, intelligence, settings).execute(request)

    @router.get("", response_model=list[IntegrationRun])
    def listing(limit: int = Query(50, ge=1, le=100)):
        return IntegrationStore(intelligence).list(limit=limit)

    @router.get("/{execution_id}", response_model=IntegrationRun)
    def get(execution_id: str):
        return IntegrationStore(intelligence).get(execution_id)

    return router
