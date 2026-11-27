"""Typed offline formalization/verification endpoints; bounded request bodies and queries."""

from app.document_processing.common import DocumentError
from app.schemas.formal import (
    ConflictWitness,
    FormalizationValidation,
    FormalRule,
    SatisfyingAssignment,
    UnsatisfiableCore,
    VerificationCoverage,
    VerificationMetrics,
    VerificationRequest,
    VerificationResult,
    VerificationSummary,
)
from app.storage.verifications import VerificationStore
from app.verification.integration import coordinator_context, simulation_contract
from app.verification.validation import validate
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse


def verification_router(documents, intelligence):
    router = APIRouter(prefix="/api/v1/verifications", tags=["formal verification"])
    store = VerificationStore(intelligence, documents)

    @router.post("/validate", response_model=FormalizationValidation)
    def admission(request: VerificationRequest):
        document, graph, analysis, investigation = store.context(request)
        try:
            value = validate(
                request, document, graph=graph, analysis=analysis, investigation=investigation
            )
            return FormalizationValidation(
                admitted_rule_ids=[r.rule_id for r in value.rules]
                if value.compiler is not None
                and not any(i.severity == "error" for i in value.issues)
                else [],
                rule_statuses=value.statuses,
                issues=value.issues,
            )
        except ValueError as exc:
            raise DocumentError(
                "invalid_formalization", "Formalization context is incompatible.", 409
            ) from exc

    @router.post("", response_model=VerificationResult, status_code=201)
    def create(request: VerificationRequest):
        try:
            return store.run(request)
        except ValueError as exc:
            raise DocumentError(
                "invalid_formalization", "Formalization context is incompatible.", 409
            ) from exc

    @router.get("", response_model=list[VerificationSummary])
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return store.list(offset, limit)

    @router.get("/{verification_id}", response_model=VerificationResult)
    def get(verification_id: str):
        return store.get(verification_id)

    @router.get("/{verification_id}/rules", response_model=list[FormalRule])
    def rules(verification_id: str, limit: int = Query(100, ge=1, le=128)):
        return store.get(verification_id).rules[:limit]

    @router.get("/{verification_id}/conflicts", response_model=list[ConflictWitness])
    @router.get("/{verification_id}/witnesses", response_model=list[ConflictWitness])
    def witnesses(verification_id: str, limit: int = Query(100, ge=1, le=512)):
        return store.get(verification_id).conflicts[:limit]

    @router.get("/{verification_id}/core", response_model=UnsatisfiableCore | None)
    def core(verification_id: str):
        return store.get(verification_id).core

    @router.get("/{verification_id}/assignment", response_model=SatisfyingAssignment | None)
    def assignment(verification_id: str):
        return store.get(verification_id).assignment

    @router.get("/{verification_id}/coverage", response_model=VerificationCoverage)
    def coverage(verification_id: str):
        return store.get(verification_id).coverage

    @router.get("/{verification_id}/metrics", response_model=VerificationMetrics)
    def metrics(verification_id: str):
        return store.get(verification_id).metrics

    @router.get("/{verification_id}/export", response_model=VerificationResult)
    def export(verification_id: str):
        return store.get(verification_id)

    @router.get("/{verification_id}/coordinator")
    def coordinator(verification_id: str):
        return coordinator_context(store.get(verification_id))

    @router.get("/{verification_id}/simulation-contract")
    def simulation(verification_id: str):
        return simulation_contract(store.get(verification_id))

    @router.get("/{verification_id}/overlay")
    def overlay(verification_id: str):
        return store.get(verification_id).overlay

    return router


class VerificationBodyLimit:
    def __init__(
        self,
        app,
        maximum=2_000_000,
        paths=None,
        code="formalization_too_large",
        message="Formalization body exceeds limit.",
    ):
        self.app, self.maximum = app, maximum
        self.paths = (
            set(paths)
            if paths is not None
            else {"/api/v1/verifications", "/api/v1/verifications/validate"}
        )
        self.code, self.message = code, message

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or not (
                scope["path"] in self.paths
                or any(p.endswith("/*") and scope["path"].startswith(p[:-1]) for p in self.paths)
            )
        ):
            return await self.app(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.maximum:
                return await JSONResponse(
                    status_code=413,
                    content={
                        "code": self.code,
                        "message": self.message,
                    },
                )(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body"):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        return await self.app(scope, bounded_receive, send)
