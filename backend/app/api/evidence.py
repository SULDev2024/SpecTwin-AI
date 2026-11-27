"""Offline evidence runs/passports. Ordinary reads never run inference or workflows."""

from app.schemas.evidence import (
    EvidencePassport,
    EvidenceVerificationRequest,
    EvidenceVerificationRun,
)
from app.services.gemini import GeminiService
from app.storage.evidence import EvidenceStore
from fastapi import APIRouter, Query


def evidence_router(settings, documents, intelligence, client_factory=None):
    router = APIRouter(tags=["evidence-passports"])
    store = EvidenceStore(
        intelligence,
        documents,
        GeminiService(settings, intelligence, client_factory=client_factory),
        live_enabled=settings.evidence_live_enabled,
    )
    base = "/api/v1/evidence-verifications"
    passports = "/api/v1/evidence-passports"

    @router.post(base, response_model=EvidenceVerificationRun, status_code=201)
    def create(request: EvidenceVerificationRequest):
        return store.run(request)

    @router.get(base)
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return store.list(offset, limit)

    @router.get(base + "/{run_id}", response_model=EvidenceVerificationRun)
    def get(run_id: str):
        return store.get(run_id)

    @router.get(base + "/{run_id}/findings", response_model=list[EvidencePassport])
    def findings(
        run_id: str,
        status: str | None = Query(None, max_length=100),
        category: str | None = Query(None, max_length=100),
        severity: str | None = Query(None, pattern=r"^(critical|high|medium|low)$"),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
    ):
        values = [
            p
            for p in store.get(run_id).passports
            if (not status or p.decision.status == status)
            and (not category or p.finding.category == category)
            and (not severity or p.finding.severity == severity)
        ]
        return values[offset : offset + limit]

    @router.get(base + "/{run_id}/coverage")
    def coverage(run_id: str):
        return store.get(run_id).coverage

    @router.get(base + "/{run_id}/metrics")
    def metrics(run_id: str):
        return store.get(run_id).metrics

    @router.get(passports + "/{passport_id}", response_model=EvidencePassport)
    def passport(passport_id: str):
        return store.passport(passport_id)

    @router.get(passports + "/{passport_id}/checks")
    def checks(passport_id: str):
        return store.passport(passport_id).checks

    @router.get(passports + "/{passport_id}/alternatives")
    def alternatives(passport_id: str):
        return store.passport(passport_id).alternatives

    @router.get(passports + "/{passport_id}/history")
    def history(passport_id: str):
        return store.history(passport_id)

    @router.get(passports + "/{passport_id}/export", response_model=EvidencePassport)
    def export(passport_id: str):
        return store.passport(passport_id)

    @router.get("/api/v1/graphs/{graph_id}/evidence-passports")
    def graph_passports(graph_id: str):
        return store.overlays(graph_id)

    return router
