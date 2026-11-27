"""Offline simulation endpoints. Creation consumes explicit scenarios, not Gemini inference."""

from app.document_processing.common import DocumentError
from app.schemas.simulations import (
    ReplayResult,
    ScenarioComparison,
    SimulationComparisonRequest,
    SimulationConflict,
    SimulationCoverage,
    SimulationMetrics,
    SimulationReplayRequest,
    SimulationResult,
    SimulationScenario,
    SimulationSummary,
    SimulationValidation,
    SimulationViolation,
    StateSnapshot,
    TimelineEntry,
    WitnessScenario,
    WitnessScenarioRequest,
)
from app.simulation.integration import coordinator_context
from app.simulation.validation import prepare
from app.storage.simulations import SimulationStore
from fastapi import APIRouter, Query


def simulation_router(documents, intelligence):
    router = APIRouter(prefix="/api/v1/simulations", tags=["simulations"])
    store = SimulationStore(intelligence, documents)

    @router.post("/validate", response_model=SimulationValidation)
    def validation(scenario: SimulationScenario):
        document, context = store.context(scenario)
        try:
            result = prepare(scenario, document, **context)
            return {
                "status": result.error_status or "valid",
                "warnings": [w.model_dump(mode="json") for w in result.warnings],
                "simpy_executed": False,
            }
        except ValueError as exc:
            raise DocumentError(
                "invalid_scenario", "Scenario context is incompatible.", 409
            ) from exc

    @router.post("/witness", response_model=WitnessScenario)
    def witness(request: WitnessScenarioRequest):
        return store.witness(request)

    @router.post("/compare", response_model=ScenarioComparison, status_code=201)
    def comparison(request: SimulationComparisonRequest):
        return store.compare(request.original, request.alternative)

    @router.get("/comparisons/{comparison_id}", response_model=ScenarioComparison)
    def comparison_result(comparison_id: str):
        return store.comparison(comparison_id)

    @router.post("", response_model=SimulationResult, status_code=201)
    def create(scenario: SimulationScenario):
        try:
            return store.run(scenario)
        except ValueError as exc:
            raise DocumentError(
                "invalid_scenario", "Scenario context is incompatible.", 409
            ) from exc

    @router.get("", response_model=list[SimulationSummary])
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return store.list(offset, limit)

    @router.get("/{simulation_id}", response_model=SimulationResult)
    def get(simulation_id: str):
        return store.get(simulation_id)

    @router.get("/{simulation_id}/timeline", response_model=list[TimelineEntry])
    def timeline(
        simulation_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)
    ):
        return store.get(simulation_id).timeline.entries[offset : offset + limit]

    @router.get("/{simulation_id}/states", response_model=list[StateSnapshot])
    def states(
        simulation_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)
    ):
        return store.get(simulation_id).timeline.snapshots[offset : offset + limit]

    @router.get("/{simulation_id}/conflicts", response_model=list[SimulationConflict])
    def conflicts(simulation_id: str, limit: int = Query(100, ge=1, le=1000)):
        return [c for e in store.get(simulation_id).timeline.entries for c in e.conflicts][:limit]

    @router.get("/{simulation_id}/violations", response_model=list[SimulationViolation])
    def violations(simulation_id: str, limit: int = Query(100, ge=1, le=1000)):
        return [v for e in store.get(simulation_id).timeline.entries for v in e.violations][:limit]

    @router.get("/{simulation_id}/coverage", response_model=SimulationCoverage)
    def coverage(simulation_id: str):
        return store.get(simulation_id).coverage

    @router.get("/{simulation_id}/metrics", response_model=SimulationMetrics)
    def metrics(simulation_id: str):
        return store.get(simulation_id).metrics

    @router.get("/{simulation_id}/export", response_model=SimulationResult)
    def export(simulation_id: str):
        return store.get(simulation_id)

    @router.get("/{simulation_id}/coordinator")
    def coordinator(simulation_id: str):
        return coordinator_context(store.get(simulation_id))

    @router.post("/{simulation_id}/replay", response_model=ReplayResult, status_code=201)
    def replay(simulation_id: str, request: SimulationReplayRequest | None = None):
        if (
            request is not None
            and request.expected_input_identity is not None
            and (request.expected_input_identity != store.get(simulation_id).input_identity)
        ):
            raise DocumentError("incompatible_replay", "Replay input identity differs.", 409)
        return store.replay(simulation_id)

    return router
