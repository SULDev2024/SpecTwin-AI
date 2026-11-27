"""Stage 3C original-source pilot using existing compact schemas/grounding/cache/quota."""

import threading

from app.document_processing.common import stable_id
from app.document_processing.evidence import validate_reference
from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.schemas.intelligence import AnalysisStatus
from app.services.compact_context import CompactContext, batches, expected_output
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.preflight import measure
from app.storage.intelligence import IntelligenceStore

PHASES = ("extraction", "individual", "global")


class PilotContext(CompactContext):
    """First intact immediate section with multiple explicit candidates + ancestor headings."""

    def __init__(self, document):
        super().__init__(document)
        explicit_blocks = {
            r.block_id
            for candidate in document.requirements
            if candidate.classification == "explicit_identifier"
            for r in candidate.sources
        }
        selected = None
        for section in document.sections:
            local = [
                b
                for b in document.blocks
                if b.source.location.section_id == section.section_id and b.original_text.strip()
            ]
            if len({b.block_id for b in local} & explicit_blocks) >= 2:
                selected = local
                chosen = section
                break
        if selected is None:
            raise ValueError("No intact section with multiple explicit requirement candidates")
        sections = {s.section_id: s for s in document.sections}
        selected_sections = {chosen.section_id}
        parent = chosen.parent_id
        while parent:
            selected_sections.add(parent)
            heading = sections[parent].heading_source
            selected.append(next(b for b in document.blocks if b.block_id == heading.block_id))
            parent = sections[parent].parent_id
        selected_ids = {b.block_id for b in selected}
        if not 4 <= len(selected_ids) <= 16:
            raise ValueError(
                "Pilot must retain a small intact section plus complete heading context"
            )
        self.sources = [
            s for s in self.sources if self.references[s["id"]].block_id in selected_ids
        ]
        self.references = {s["id"]: self.references[s["id"]] for s in self.sources}
        self.sections = {k: v for k, v in self.sections.items() if k in selected_sections}
        aliases = set(self.sections.values())
        self.headings = [h for h in self.headings if h["id"] in aliases]
        included = [r for r in self.manifest["included"] if r["block_id"] in selected_ids]
        excluded = [
            dict(
                block_id=b.block_id,
                reason="whitespace_only" if not b.original_text.strip() else "outside_pilot",
            )
            for b in document.blocks
            if b.block_id not in selected_ids
        ]
        self.manifest.update(
            version="pilot-3c.1",
            included=included,
            excluded=excluded,
            scope="partial_document",
            original_fingerprint=document.fingerprint,
            selected_section_ids=list(self.sections),
            included_block_count=len(included),
            excluded_block_count=len(excluded),
            included_nonblank_blocks=len(included),
            original_nonblank_blocks=sum(bool(b.original_text.strip()) for b in document.blocks),
            selection_rationale=(
                "First immediate section with multiple explicit candidates, intact; "
                "ancestor headings retained. No expected answers selected."
            ),
            policy="Unmodified original blocks once; stable original aliases and ownership.",
            limitations=[
                "Other sections/definitions/APIs/tests are outside the pilot; "
                "cross-section conclusions are incomplete."
            ],
        )
        for reference in self.references.values():
            validate_reference(document, reference)

    def payload(self, sources=None, requirements=None):
        value = super().payload(sources, requirements)
        value["analysis_scope"] = dict(
            version="pilot-3c.1", scope="partial_document", excluded_content_assessed=False
        )
        return value


class PilotStore(IntelligenceStore):
    """Additional lifetime cap, under the single-invocation Stage 3C lease."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pilot_admission = threading.Lock()

    def reserve(self, *args, **kwargs):
        with self._pilot_admission:
            with self.connection() as db:
                attempted = db.execute(
                    "SELECT count(*) FROM usage WHERE provenance='live'"
                ).fetchone()[0]
            if attempted >= 3:
                return "stage03c_lifetime_attempt_budget"
            return super().reserve(*args, **kwargs)


class PilotGeminiService(GeminiService):
    def __init__(self, *args, phase="extraction", **kwargs):
        super().__init__(*args, **kwargs)
        self.phase = phase

    def request(self, document, stage, payload, schema, request, analysis_id, validate):
        if request.mode == "live" and stage != "compact_" + self.phase:
            request = request.model_copy(update={"mode": "cache_only", "authorize_live": False})
        return super().request(document, stage, payload, schema, request, analysis_id, validate)


class PilotIntelligenceService(CompactIntelligenceService):
    def __init__(self, *args, phase="global", **kwargs):
        super().__init__(*args, **kwargs)
        self.phase = phase

    def _context(self, document):
        return PilotContext(document)

    def _call(self, document, result, stage, payload, schema, validate):
        if PHASES.index(stage) > PHASES.index(self.phase):
            raise InferenceError(
                "pilot_phase_gate", "Dependent phase intentionally not authorized in this step."
            )
        _, _, generation, _ = self.gemini.prepare(
            "compact_" + stage, payload, schema, result.request.output_language
        )
        self.active_key = cache_identity(
            document,
            "compact_" + stage,
            payload,
            result.request.output_language,
            schema,
            self.gemini.settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )

        def checked(response):
            if stage == "extraction" and (
                not response.requirements
                or any(not item.statement.strip() for item in response.requirements)
            ):
                return False
            return validate(response)

        return super()._call(document, result, stage, payload, schema, checked)

    def _findings(self, document, result, findings, stage, allowed_sources):
        accepted = super()._findings(document, result, findings, stage, allowed_sources)
        for finding in accepted:
            keys = result.finding_inference_ids.setdefault(finding.finding_id, [])
            if self.active_key not in keys:
                keys.append(self.active_key)
        return accepted

    def run(self, request):
        result = super().run(request)
        document = self.documents.get(request.document_id).content
        context = self._context(document)
        result.context_manifest.update(context.manifest)
        result.context_manifest["pilot_identity"] = stable_id("pilot", context.manifest)
        if "global" in result.completed_steps:
            result.coverage.global_strategy = "pilot_original_subset_and_inventory"
        reason = "Partial-document pilot; excluded source blocks were not semantically assessed."
        if reason not in result.coverage.partial_reasons:
            result.coverage.partial_reasons.append(reason)
        if result.requirements:
            result.status = AnalysisStatus.partial
        self.store.save(result)
        return result


def phase_valid(result, phase):
    if (
        phase not in result.completed_steps
        or not result.requirements
        or any(r.stage == phase for r in result.rejected)
    ):
        return False
    if not any(v["stage"] == "compact_" + phase for v in result.batch_checkpoints.values()):
        return False
    if phase == "individual" and {a.requirement_id for a in result.assessments} != {
        r.requirement_id for r in result.requirements
    }:
        return False
    if phase == "global" and set(result.coverage.global_section_ids) != set(
        result.context_manifest["selected_section_ids"]
    ):
        return False
    return True


def pilot_preflight(document, settings, requirements=None, *, completed=(), prior_attempts=0):
    context = PilotContext(document)
    provider = GeminiService(settings, None)
    rows, blockers = [], []
    source_batches = batches(context, "extraction", context.sources, settings.compact_limits)
    for batch in source_batches:
        payload = context.payload(batch)
        system, content, generation, _ = provider.prepare(
            "compact_extraction", payload, CompactExtraction, "ru"
        )
        rows.append(
            dict(
                stage="extraction",
                **measure(system, content, generation),
                expected_output_tokens_estimate=expected_output("extraction", batch),
            )
        )
    inventory = (
        requirements
        if requirements is not None
        else [
            dict(
                id="R" + str(i + 1),
                original_id=None,
                t="x" * 180,
                c="unspecified",
                origin="explicit",
                s=[s["id"]],
            )
            for i, s in enumerate(context.sources)
            if s["k"] != "heading"
        ]
    )
    for batch in batches(context, "individual", inventory, settings.compact_limits):
        aliases = {a for r in batch for a in r["s"]}
        payload = context.payload([s for s in context.sources if s["id"] in aliases], batch)
        payload["criteria"] = [c.value for c in settings.intelligence_limits.quality_criteria]
        system, content, generation, _ = provider.prepare(
            "compact_individual", payload, CompactIndividual, "ru"
        )
        rows.append(
            dict(
                stage="individual",
                **measure(system, content, generation),
                expected_output_tokens_estimate=expected_output("individual", batch),
            )
        )
    payload = context.payload(requirements=inventory)
    system, content, generation, _ = provider.prepare(
        "compact_global", payload, CompactGlobal, "ru"
    )
    rows.append(
        dict(
            stage="global",
            **measure(system, content, generation),
            expected_output_tokens_estimate=expected_output("global", inventory),
        )
    )
    if any(sum(r["stage"] == phase for r in rows) != 1 for phase in PHASES):
        blockers.append("Pilot requires exactly one request per phase; do not truncate inventory.")
    for row in rows:
        if (
            row["approximate_input_tokens"] > settings.compact_limits.max_input_tokens
            or (
                row["content_and_system_characters"]
                > settings.intelligence_limits.max_input_characters
            )
            or row["expected_output_tokens_estimate"]
            > min(
                settings.compact_limits.max_expected_output_tokens,
                row["max_output_tokens"] - row["thinking_budget"],
            )
        ):
            blockers.append(row["stage"] + ": input/output planning budget exceeded")
    remaining = sum(r["stage"] not in completed for r in rows)
    available = min(3, settings.intelligence_limits.max_requests_per_analysis) - prior_attempts
    if remaining > available:
        blockers.append("Insufficient remaining local request budget")
    return dict(
        scope="partial_document",
        pilot_manifest=context.manifest,
        requests=rows,
        planned_request_count=len(rows),
        remaining_planned_requests=remaining,
        available_local_request_budget=max(0, available),
        provider_quota_remaining="unknown",
        review_inventory="actual_validated"
        if requirements is not None
        else "planning_placeholder_only",
        sdk_attempts_per_request=1,
        automatic_retries=0,
        timeout_seconds=settings.intelligence_limits.timeout_seconds,
        blockers=blockers,
    )
