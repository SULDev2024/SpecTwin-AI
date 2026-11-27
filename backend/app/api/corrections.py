"""Local review actions only; no authenticated organizational authority or inference GETs."""

from app.corrections.engine import CorrectionService
from app.schemas.corrections import (
    AlternativeRequest,
    ClarificationAnswer,
    CorrectionRequest,
    CorrectionWorkspace,
    HumanReview,
    RevalidationInput,
)
from app.schemas.intelligence import StrictModel
from fastapi import APIRouter, Query
from pydantic import Field


class SequenceRequest(StrictModel):
    expected_sequence: int = Field(ge=1)


def correction_router(documents, intelligence, settings=None):
    service = CorrectionService(documents, intelligence)
    router = APIRouter(prefix="/api/v1/corrections", tags=["specflow"])

    @router.post("", response_model=CorrectionWorkspace, status_code=201)
    def create(request: CorrectionRequest):
        return service.create(request)

    @router.get("")
    def listing(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
        return service.store.list(offset, limit)

    @router.get("/{identity}", response_model=CorrectionWorkspace)
    def get(identity: str):
        return service.store.get(identity)

    @router.get("/{identity}/export", response_model=CorrectionWorkspace)
    def export(identity: str):
        return service.store.get(identity)

    @router.get("/{identity}/alternatives")
    def alternatives(identity: str):
        return service.store.get(identity).proposal.alternatives

    @router.post("/{identity}/alternatives", response_model=CorrectionWorkspace)
    def alternative(identity: str, request: AlternativeRequest):
        return service.add_alternative(identity, request)

    @router.get("/{identity}/clarifications")
    def questions(identity: str):
        return service.store.get(identity).questions

    @router.post("/{identity}/clarifications", response_model=CorrectionWorkspace)
    def answer(identity: str, request: ClarificationAnswer):
        return service.answer(identity, request)

    @router.post("/{identity}/review", response_model=CorrectionWorkspace)
    def review(identity: str, request: HumanReview):
        return service.review(identity, request)

    @router.get("/{identity}/diff")
    def diff(identity: str):
        return service.store.get(identity).diffs

    @router.get("/{identity}/impact")
    def impact(identity: str):
        return service.store.get(identity).impact

    @router.post("/{identity}/apply", response_model=CorrectionWorkspace)
    def apply(identity: str, request: SequenceRequest):
        return service.apply(identity, request.expected_sequence)

    @router.post("/{identity}/editorial", response_model=CorrectionWorkspace)
    def editorial(identity: str, request: SequenceRequest):
        return service.editorial(identity, request.expected_sequence)

    @router.post("/{identity}/generate-cache")
    def generate_cache(identity: str, request: SequenceRequest):
        from app.core.config import Settings
        from app.corrections.generation import generate
        from app.document_processing.common import DocumentError
        from app.services.gemini import GeminiService, InferenceError

        service._load(identity, request.expected_sequence)
        def forbidden(**kwargs):
            raise AssertionError("Stage 9 cache-only generation cannot initialize a provider")
        try:
            return generate(service, [identity], GeminiService(settings or Settings(_env_file=None),
                intelligence, client_factory=forbidden))
        except InferenceError as exc:
            raise DocumentError("correction_cache_unavailable", exc.message, 409) from None

    @router.post("/{identity}/revalidate", response_model=CorrectionWorkspace)
    def revalidate(identity: str, request: RevalidationInput):
        return service.revalidate(identity, request)

    @router.get("/{identity}/comparison")
    def comparison(identity: str):
        return service.store.get(identity).comparison

    @router.get("/{identity}/history")
    def history(identity: str):
        return service.store.history(identity)

    return router
