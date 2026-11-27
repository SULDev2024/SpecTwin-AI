"""Phase-gated Stage 13B handoff; no provider is created until all gates pass."""

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.document_processing.cli import atomic_json
from app.document_processing.common import DocumentError
from app.integration.coverage import full_document_plan, merge_requirements
from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisRequest,
    AnalysisResult,
    AnalysisStatus,
    StrictModel,
)
from app.services.compact_context import CompactContext, batches
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.compact_prompts import metadata
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.services.preflight import measure
from app.storage.intelligence import canonical_hash
from app.storage.investigations import InvestigationStore
from app.storage.provider_diagnostics import ProviderDiagnostics
from pydantic import Field

PHASES = ("extraction", "individual", "global")
SCHEMAS = dict(zip(PHASES, (CompactExtraction, CompactIndividual, CompactGlobal)))
ROOT = Path(__file__).resolve().parents[3]


def namespaces(output, store):
    suffixes = []
    for path, root in [
        (output, ROOT / "docs/artifacts/stage-13b"),
        (store, ROOT / "data/intelligence/stage13b-workspace"),
    ]:
        if any(
            p.is_symlink() or p.is_junction() for p in (path, *path.parents)
        ) or not path.resolve().is_relative_to(root.resolve()):
            raise DocumentError("stage13b_namespace", "Isolated Stage 13B namespace required.", 409)
        suffix = path.resolve().relative_to(root.resolve()).parts
        if not suffix:
            raise DocumentError("stage13b_namespace", "Versioned workspace suffix required.", 409)
        suffixes.append(suffix)
    if suffixes[0] != suffixes[1]:
        raise DocumentError(
            "stage13b_namespace", "Output and store workspace versions differ.", 409
        )


class LiveCheckpoint(StrictModel):
    version: str = "13b.0"
    execution_id: str = Field(pattern=r"^execution_[a-f0-9]{32}$")
    identity: str
    analysis: AnalysisResult
    source_plan: dict
    phase_status: dict[str, str] = Field(default_factory=dict)
    remaining_phases: list[str] = Field(default_factory=lambda: list(PHASES))
    status: str = "partial"
    errors: list[dict] = Field(default_factory=list)
    diagnostics: list[dict] = Field(default_factory=list)
    downstream_execution_id: str | None = None
    semantic_completeness_claimed: bool = False
    recovery: dict = Field(default_factory=dict)


class Checkpoints:
    def __init__(self, intelligence, output):
        self.store, self.output = intelligence, output

    def save(self, state):
        body = state.model_dump_json()
        if len(body.encode()) > 10_000_000:
            raise DocumentError("checkpoint_size", "Checkpoint exceeds bound.", 413)
        with self.store.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS live_checkpoints "
                "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS live_checkpoint_history "
                "(sequence INTEGER PRIMARY KEY, id TEXT, body TEXT, checksum TEXT)"
            )
            digest = canonical_hash(json.loads(body))
            db.execute(
                "INSERT OR REPLACE INTO live_checkpoints VALUES (?,?,?)",
                (state.execution_id, body, digest),
            )
            db.execute(
                "INSERT INTO live_checkpoint_history(id,body,checksum) VALUES (?,?,?)",
                (state.execution_id, body, digest),
            )
        atomic_json(self.output / (state.execution_id + ".json"), body)

    def load(self, identity):
        if not re.fullmatch(r"execution_[a-f0-9]{32}", identity):
            raise DocumentError("checkpoint_missing", "Invalid checkpoint identifier.", 404)
        with self.store.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS live_checkpoints "
                "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT)"
            )
            row = db.execute(
                "SELECT body,checksum FROM live_checkpoints WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("checkpoint_missing", "Checkpoint unavailable.", 404)
        try:
            if canonical_hash(json.loads(row[0])) != row[1]:
                raise ValueError("checksum")
            return LiveCheckpoint.model_validate_json(row[0])
        except ValueError as exc:
            raise DocumentError("checkpoint_corrupt", "Checkpoint integrity differs.", 409) from exc


class PhaseCompact(CompactIntelligenceService):
    """Reuse existing validators/checkpoints, with the actual full-source extraction payload."""

    def __init__(self, documents, store, gemini, extraction):
        super().__init__(documents, store, gemini)
        self.extraction = extraction
        self.batch_rejected = False

    def _extraction_batches(self, context):
        aliases = set(self.extraction["payload"]["assessment_target_source_ids"])
        return [[s for s in context.sources if s["id"] in aliases]]

    def _extraction_payload(self, context, batch):
        return self.extraction["payload"]

    def _call(self, document, result, stage, payload, schema, validate):
        if self.batch_rejected:
            raise InferenceError(
                "prior_batch_rejected", "Stop after rejected required batch; no dependent call."
            )
        if stage == "individual":
            payload = self.context.payload(requirements=payload["requirements"]) | {
                "criteria": payload["criteria"]
            }

        def checked(response):
            from app.storage.provider_diagnostics import SENSITIVE

            secret = self.gemini.settings.gemini_api_key.get_secret_value()
            body = response.model_dump_json()
            if (secret and secret in body) or SENSITIVE.search(body):
                raise InferenceError("sensitive_response", "Sensitive provider output withheld.")
            valid = validate(response)
            if stage == "extraction":
                classified = set(response.descriptive_source_ids) | {
                    s for r in response.requirements for s in r.source_ids
                }
                expected = set(payload["assessment_target_source_ids"])
                result.context_manifest.setdefault("source_classification", {})[
                    self.active_reference_map.request_key
                ] = dict(
                    expected=sorted(expected),
                    classified=sorted(classified),
                    missing=sorted(expected - classified),
                    unexpected=sorted(classified - expected),
                )
                if classified != expected:
                    self._reject(
                        result,
                        stage,
                        "coverage",
                        "Source classification inventory incomplete or invalid",
                        response,
                    )
                    return False
            return valid

        before_metrics = len(result.metrics.requests)
        response = super()._call(document, result, stage, payload, schema, checked)
        if (
            len(result.metrics.requests) > before_metrics
            and result.metrics.requests[-1].status != "success"
        ):
            self.batch_rejected = True
        return response

    def _findings_compact(self, document, result, findings, stage, allowed):
        from app.schemas.intelligence import RejectedItem
        from app.services.reference_validation import validate_records

        canonical = {self.context.references[s].source_id for s in allowed}

        def builder(draft):
            before = len(result.rejected)
            accepted = self._findings(document, result, [draft], stage, canonical)
            reason = (
                result.rejected[-1].reason
                if len(result.rejected) > before
                else "Finding validation failed"
            )
            del result.rejected[before:]
            return accepted, reason

        report = validate_records(document, self.active_reference_map, findings, builder)
        result.context_manifest.setdefault("finding_validation", {})[
            self.active_reference_map.request_key
        ] = report.model_dump(mode="json")
        result.rejected.extend(
            RejectedItem(
                stage=stage,
                kind="finding",
                reason=r.code + ": " + r.reason,
                payload=r.original_record,
            )
            for r in report.records
            if r.status == "rejected"
        )
        return report.findings


class PhaseGemini(GeminiService):
    """The same centralized admission ledger, scoped to each explicitly authorized phase."""

    def request(self, document, stage, payload, schema, request, analysis_id, validate):
        return super().request(
            document, stage, payload, schema, request, analysis_id + "_" + stage, validate
        )


class LiveExecutionService:
    def __init__(self, documents, intelligence, settings, output, *, client_factory=None):
        namespaces(output, intelligence.root)
        self.documents, self.intelligence, self.settings = documents, intelligence, settings
        self.output, self.client_factory = output, client_factory
        self.checkpoints = Checkpoints(intelligence, output)

    def identity(self, document):
        provider = GeminiService(self.settings, None)
        return canonical_hash(
            {
                "document": document.fingerprint,
                "parser": document.parser_version,
                "version": "13b.0",
                "compact_limits": self.settings.compact_limits.model_dump(
                    mode="json", exclude={"live_enabled"}
                ),
                "intelligence_limits": self.settings.intelligence_limits.model_dump(mode="json"),
                "model": self.settings.gemini_model,
                "prompts": {p: metadata("compact_" + p) for p in PHASES},
                "generation": {
                    p: provider.prepare("compact_" + p, {}, SCHEMAS[p], "ru")[2] for p in PHASES
                },
            }
        )

    def preflight(self, document):
        plan = full_document_plan(document, self.settings)
        plan["status"] = "prepared_extraction_only_requires_explicit_authorization"
        plan["execution_adapter_version"] = "13b.0"
        plan["proposed_command"] = (
            "Integrated CLI --phase extraction --live --authorize-live --max-live-requests 1; "
            "never run without new authorization."
        )
        plan["blockers"] = [
            b.replace("and implementation review", "and approved execution")
            for b in plan["blockers"]
        ]
        extraction = [r for r in plan["requests"] if r["purpose"] == "extraction"]
        targets = [b for r in extraction for b in r["source_blocks"]]
        expected = [b.block_id for b in document.blocks if b.original_text.strip()]
        if (
            document.status != "complete"
            or len(extraction) != 1
            or len(targets) != len(set(targets))
            or set(targets) != set(expected)
        ):
            raise DocumentError(
                "full_source_coverage",
                "One complete, lossless extraction request is required.",
                422,
            )
        if any("budget requires replanning" in b for b in plan["blockers"]):
            raise DocumentError("preflight_budget", "Request exceeds planning limits.", 422)
        return plan

    def plan_next(self, state):
        document = self.documents.get(state.analysis.request.document_id).content
        if (
            state.identity != self.identity(document)
            or state.phase_status.get("extraction") != "completed"
        ):
            raise DocumentError(
                "checkpoint_incompatible", "Compatible complete extraction required.", 409
            )
        provider = GeminiService(self.settings, self.intelligence)
        service = PhaseCompact(self.documents, self.intelligence, provider, {})
        service.context = CompactContext(document)
        inventory = service._inventory(state.analysis)
        rows = []
        groups = batches(service.context, "individual", inventory, self.settings.compact_limits)
        for phase, payload in [
            (
                "individual",
                service.context.payload(requirements=g)
                | {
                    "criteria": [
                        c.value for c in self.settings.intelligence_limits.quality_criteria
                    ]
                },
            )
            for g in groups
        ] + [("global", service.context.payload(requirements=inventory))]:
            system, text, generation, _ = provider.prepare(
                "compact_" + phase, payload, SCHEMAS[phase], "ru"
            )
            key = cache_identity(
                document,
                "compact_" + phase,
                payload,
                "ru",
                SCHEMAS[phase],
                self.settings.gemini_model,
                {"api_version": "v1beta", "parameters": generation},
            )
            from app.services.compact_context import expected_output

            measured = measure(system, text, generation)
            fits = (
                measured["approximate_input_tokens"]
                <= self.settings.compact_limits.max_input_tokens
                and expected_output(phase, payload["requirements"])
                <= min(
                    self.settings.compact_limits.max_expected_output_tokens,
                    generation["max_output_tokens"]
                    - generation["thinking_config"]["thinking_budget"],
                )
                and len(system) + len(text)
                <= self.settings.intelligence_limits.max_input_characters
            )
            rows.append(
                {
                    "phase": phase,
                    "dependencies": ["accepted_extraction"]
                    if phase == "individual"
                    else ["accepted_extraction", "completed_individual"],
                    **measured,
                    "cache_key": key,
                    "cache_available": self.intelligence.get_cache(key) is not None,
                    "checkpoint_available": key in state.analysis.batch_checkpoints,
                    "fits_limits": fits,
                    "requirement_scope": [r["id"] for r in payload["requirements"]],
                    "payload": payload,
                }
            )
        return {
            "execution_id": state.execution_id,
            "actual_extracted_requirements": len(inventory),
            "individual_batches": len(groups),
            "global_strategy": "full_inventory_and_original_evidence_or_stop_and_replan",
            "estimated_uncached_requests": sum(
                not (r["cache_available"] or r["checkpoint_available"]) for r in rows
            ),
            "requests": rows,
            "actual_provider_attempts": 0,
        }

    def execute(self, document_id, phase, *, live=False, authorize=False, budget=0, resume=None):
        if phase not in PHASES:
            raise DocumentError("invalid_phase", "Explicit inference phase required.", 422)
        if (
            not live
            or not authorize
            or not 1 <= budget <= 30
            or (phase == "extraction" and budget != 1)
        ):
            raise DocumentError(
                "live_authorization_required",
                "Explicit live authorization and bounded budget required; extraction cap is one.",
                403,
            )
        document = self.documents.get(document_id).content
        plan = self.preflight(document)
        if resume:
            state = self.checkpoints.load(resume)
            if (
                state.identity != self.identity(document)
                or state.analysis.request.document_id != document_id
            ):
                raise DocumentError(
                    "checkpoint_incompatible", "Document or request versions differ.", 409
                )
            if phase == "extraction" and state.recovery:
                targets = state.recovery.get("extraction_target_source_ids", [])
                original = next(r for r in plan["requests"] if r["purpose"] == "extraction")
                expected = set(original["payload"]["assessment_target_source_ids"])
                if not targets or not set(targets) <= expected:
                    raise DocumentError(
                        "invalid_recovery_targets", "Recovery source targets differ.", 409
                    )
                original["payload"]["assessment_target_source_ids"] = targets
                original["payload"]["neighbor_context_only_ids"] = sorted(expected - set(targets))
        else:
            if phase != "extraction" or list(self.output.glob("execution_*.json")):
                raise DocumentError(
                    "checkpoint_required",
                    "New extraction workspace or explicit resume required.",
                    409,
                )
            now = datetime.now(UTC)
            analysis = AnalysisResult(
                model=self.settings.gemini_model,
                analysis_id="analysis_" + uuid.uuid4().hex,
                request=AnalysisRequest(
                    document_id=document_id,
                    transport_profile="compact",
                    mode="live",
                    authorize_live=True,
                    max_requests=budget,
                ),
                status="partial",
                document_fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                created_at=now,
                updated_at=now,
                coverage=AnalysisCoverage(total_source_blocks=len(document.blocks)),
            )
            state = LiveCheckpoint(
                execution_id="execution_" + uuid.uuid4().hex,
                identity=self.identity(document),
                analysis=analysis,
                source_plan=plan,
            )
        with InvestigationStore(self.intelligence).lease("stage13b_workspace"):
            if not resume and list(self.output.glob("execution_*.json")):
                raise DocumentError(
                    "checkpoint_required", "Workspace already contains an execution.", 409
                )
            if resume:
                state = self.checkpoints.load(resume)
            if state.phase_status.get(phase) == "completed":
                return state
            for prior in PHASES[: PHASES.index(phase)]:
                if state.phase_status.get(prior) != "completed":
                    raise DocumentError(
                        "phase_dependency", "Prior semantic phase is incomplete.", 409
                    )
            if phase != "extraction" and not all(
                r["fits_limits"] for r in self.plan_next(state)["requests"] if r["phase"] == phase
            ):
                raise DocumentError("phase_budget", "Dynamic request plan exceeds limits.", 422)
            state.phase_status[phase] = "running"
            self.checkpoints.save(state)
            # Gates above precede settings opt-in, diagnostics and any possible SDK construction.
            settings = self.settings.model_copy(deep=True)
            settings.compact_limits.live_enabled = True
            settings.intelligence_limits.max_requests_per_analysis = 30
            diagnostics = ProviderDiagnostics(
                self.intelligence.root / "restricted-responses",
                limits=settings.provider_diagnostics_limits,
                secrets=(settings.gemini_api_key.get_secret_value(),),
                allowed_stages={"compact_" + phase},
            )
            try:
                diagnostics.preflight()
            except DocumentError as exc:
                state.phase_status[phase] = "blocked"
                state.errors.append({"phase": phase, "code": exc.code})
                self.checkpoints.save(state)
                raise
            provider = PhaseGemini(settings, self.intelligence, client_factory=self.client_factory)
            service = PhaseCompact(
                self.documents,
                self.intelligence,
                provider,
                next(r for r in plan["requests"] if r["purpose"] == "extraction"),
            )
            service.context = CompactContext(document)
            provider.candidate_sink = lambda stage, response, metric: diagnostics.capture(
                stage, response, metric, service.active_reference_map
            )
            analysis = state.analysis
            previous = analysis.model_copy(deep=True)
            analysis.request = AnalysisRequest(
                document_id=document_id,
                mode="live",
                transport_profile="compact",
                authorize_live=True,
                max_requests=budget,
            )
            # Rebuild the selected phase from its exact successful batch checkpoints only.
            if phase == "extraction":
                if not state.recovery:
                    analysis.requirements = []
            elif phase == "individual":
                if state.recovery:
                    service.reuse_accepted_assessments = True
                    redo = set(state.recovery.get("individual_target_requirement_ids", []))
                    analysis.assessments = [
                        a for a in analysis.assessments if a.requirement_id not in redo
                    ]
                else:
                    analysis.assessments = []
                analysis.findings = [
                    f for f in analysis.findings if "individual" not in f.provenance
                ]
            else:
                analysis.findings = [f for f in analysis.findings if "global" not in f.provenance]
                analysis.clarification_questions = []
            analysis.rejected = [r for r in analysis.rejected if r.stage != phase]
            before = len(analysis.metrics.requests)
            try:
                getattr(service, "_extract" if phase == "extraction" else "_" + phase)(
                    document, analysis
                )
                if any(r.stage == phase for r in analysis.rejected) or any(
                    m.status != "success" for m in analysis.metrics.requests[before:]
                ):
                    raise InferenceError(
                        "phase_partially_rejected",
                        "Required phase outputs did not all pass validation.",
                    )
                if phase == "extraction":
                    analysis.requirements = merge_requirements(document, analysis.requirements)
                    if not analysis.requirements:
                        raise InferenceError(
                            "empty_inventory", "No semantic requirements accepted."
                        )
                if phase == "global" and set(analysis.coverage.global_section_ids) != set(
                    service.context.sections
                ):
                    raise InferenceError(
                        "global_coverage", "Not all sections were reported reviewed."
                    )
                state.phase_status[phase] = "completed"
            except Exception as exc:
                state.phase_status[phase] = "partial"
                state.errors.append(
                    {
                        "phase": phase,
                        "code": exc.category
                        if isinstance(exc, InferenceError)
                        else "phase_validation",
                    }
                )
                analysis.completed_steps = [p for p in analysis.completed_steps if p != phase]
                analysis.requirements = list(
                    {
                        r.requirement_id: r
                        for r in [*previous.requirements, *analysis.requirements]
                    }.values()
                )
                analysis.assessments = list(
                    {
                        a.requirement_id: a for a in [*previous.assessments, *analysis.assessments]
                    }.values()
                )
                from app.services.intelligence import deduplicate

                analysis.findings = deduplicate([*previous.findings, *analysis.findings])
            finally:
                analysis.completed_steps = list(dict.fromkeys(analysis.completed_steps))
                analysis.status = (
                    AnalysisStatus.completed
                    if all(state.phase_status.get(p) == "completed" for p in PHASES)
                    else AnalysisStatus.partial
                )
                service._finish(analysis)
                state.remaining_phases = [
                    p for p in PHASES if state.phase_status.get(p) != "completed"
                ]
                state.status = (
                    "semantic_phases_completed" if not state.remaining_phases else "partial"
                )
                receipt = diagnostics.finalize(analysis.metrics.requests[before:], None)
                state.diagnostics.append(diagnostics.receipt(receipt))
                if diagnostics.last_capture:
                    state.diagnostics.append(diagnostics.receipt(diagnostics.last_capture))
                self.checkpoints.save(state)
            return state
