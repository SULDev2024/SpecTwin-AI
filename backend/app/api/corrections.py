"""Local review actions only; no authenticated organizational authority or inference GETs."""

from typing import Literal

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
from fastapi.responses import Response
from pydantic import Field


class SequenceRequest(StrictModel):
    expected_sequence: int = Field(ge=1)


class EditableCopyRequest(StrictModel):
    author: str = Field(min_length=1, max_length=100)
    workspace: Literal["local", "latest", "pilot", "synthetic"] = "local"
    run_id: str | None = Field(default=None, pattern=r"^report_[a-f0-9]{32}$")


def correction_router(documents, intelligence, settings=None, *, catalog=None):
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

    @router.post("/{identity}/editable-copy", response_model=CorrectionWorkspace, status_code=201)
    def editable_copy(identity: str, request: EditableCopyRequest):
        import uuid

        from app.api.workbench import archived
        from app.corrections.engine import event
        from app.document_processing.common import DocumentError
        from app.schemas.corrections import CorrectionStatus

        if request.workspace == "local":
            entry = catalog.select(run_id=request.run_id) if catalog and request.run_id else None
            if not entry:
                raise DocumentError(
                    "source_run_required", "Select the historical analysis run.", 409
                )
            bundle = catalog.bundle(entry)
        else:
            bundle = archived(request.workspace)
        source = next((w for w in bundle.corrections if w.correction_id == identity), None)
        if not source or not source.eligibility.draft_allowed:
            raise DocumentError(
                "correction_not_editable", "Finding is unavailable or ineligible.", 409
            )
        w = source.model_copy(deep=True)
        version, state = service.store.head(
            w.request.document_id, w.request.document_fingerprint, w.base_requirements
        )
        if version != w.base_version:
            raise DocumentError(
                "stale_document", "A newer local revision exists; re-review is required.", 409
            )
        w.correction_id = "correction_" + uuid.uuid4().hex
        w.sequence = 1
        w.request.author = request.author
        # Import a validated graph locally; the archived graph remains unchanged.
        if bundle.graph and w.request.graph_id:
            from app.storage.graphs import GraphStore

            GraphStore(intelligence, documents).save(bundle.graph)
        w.base_requirements = state
        w.status = CorrectionStatus.awaiting_clarification
        w.answers, w.decisions, w.patches, w.diffs, w.audit = [], [], [], [], []
        w.approval = w.revision = w.derived_document = w.plan = w.revalidation = w.comparison = None
        w.proposal.proposed_text = {}
        event(
            w,
            "editable_fork_created",
            "Editable copy of historical workspace " + identity,
            request.author,
            "human_authored",
        )
        return service.store.save(w)

    @router.get("/{identity}/document-download")
    def corrected_document(identity: str):
        from app.document_processing.common import DocumentError

        w = service.store.get(identity)
        if not w.revision or not w.derived_document:
            raise DocumentError(
                "revision_required", "Apply an approved revision before downloading.", 409
            )
        import hashlib

        text = "# SpecFlow structured revision\n\n" + "\n\n".join(
            f"REQ-{i + 1}: {wording}" for i, wording in enumerate(w.revision.requirements.values())
        )
        if hashlib.sha256(text.encode()).hexdigest() != w.derived_document.content.fingerprint:
            raise DocumentError(
                "revision_integrity_failed", "Derived document checksum differs.", 409
            )
        return Response(
            text,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="corrected-requirements.md"',
                "X-Content-Type-Options": "nosniff",
            },
        )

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
            return generate(
                service,
                [identity],
                GeminiService(
                    settings or Settings(_env_file=None), intelligence, client_factory=forbidden
                ),
            )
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
