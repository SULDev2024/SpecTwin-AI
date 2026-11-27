"""Executable LangGraph workflow over the existing compact, budgeted intelligence service."""

import uuid
from datetime import UTC, datetime
from time import perf_counter

from app.document_processing.common import DocumentError, stable_id
from app.schemas.compact import VERSION as TRANSPORT_VERSION
from app.schemas.intelligence import (
    SCHEMA_VERSION,
    AnalysisCoverage,
    AnalysisRequest,
    AnalysisResult,
    AnalysisStatus,
    RejectedItem,
)
from app.schemas.investigations import (
    VERSION,
    AgentContribution,
    AgentExecution,
    AgentFinding,
    AgentStatus,
    EvidenceOutcome,
    InvestigationEvent,
    InvestigationResult,
    InvestigationState,
    Role,
    WorkflowCoverage,
)
from app.services.compact_context import VERSION as CONTEXT_VERSION
from app.services.compact_context import CompactContext
from app.services.compact_intelligence import CompactIntelligenceService
from app.services.compact_prompts import metadata
from app.services.gemini import InferenceError, cache_identity
from app.services.investigation_challenger import (
    challenge,
    consolidate,
    disagreements,
    validate_requirement,
)
from app.services.investigation_roles import (
    DEFINITIONS,
    relevant_finding,
    relevant_requirements,
    scopes,
)
from app.storage.intelligence import canonical_hash
from app.storage.investigations import InvestigationStore
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import ConfigDict

SPECIALISTS = (Role.business, Role.logic, Role.qa, Role.technical, Role.standards)
NODES = (
    "initialize",
    "prepare",
    "extraction",
    "individual",
    "global",
    "blocked_dependents",
    *(r.value for r in SPECIALISTS),
    "challenger",
    "coordinator",
    "finalize",
    "persist",
)
QUOTA = {
    "rate_limit",
    "quota_exhaustion",
    "daily_quota_exhaustion",
    "provider_cooldown",
    "local_daily_limit",
    "local_minute_limit",
    "local_estimated_token_limit",
    "analysis_request_budget",
    "local_concurrency_limit",
}


class WorkingState(InvestigationState):
    """Private deep-copied node workspace; only validated immutable snapshots leave a node."""

    model_config = ConfigDict(extra="forbid", frozen=False)


class InvestigationAdapter(CompactIntelligenceService):
    def _call(self, document, result, stage, payload, schema, validate):
        if stage in {"individual", "global"}:
            payload = {**payload, "review_scopes": scopes()}
        _, _, generation, _ = self.gemini.prepare(
            "compact_" + stage, payload, schema, result.request.output_language
        )
        self.active_inference_key = cache_identity(
            document,
            "compact_" + stage,
            payload,
            result.request.output_language,
            schema,
            self.gemini.settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        return super()._call(document, result, stage, payload, schema, validate)

    def _findings(self, document, result, findings, stage, allowed_sources):
        accepted = super()._findings(document, result, findings, stage, allowed_sources)
        for finding in accepted:
            keys = result.finding_inference_ids.setdefault(finding.finding_id, [])
            if self.active_inference_key not in keys:
                keys.append(self.active_inference_key)
        return accepted


def compatibility(document, settings, request):
    return canonical_hash(
        {
            "document_id": document.document_id,
            "fingerprint": document.fingerprint,
            "parser": document.parser_version,
            "schema": SCHEMA_VERSION,
            "graph": VERSION,
            "transport": TRANSPORT_VERSION,
            "context": CONTEXT_VERSION,
            "prompts": {p: metadata(p) for p in ("extraction", "individual", "global")},
            "scopes": scopes(),
            "model": settings.gemini_model,
            "limits": settings.intelligence_limits.model_dump(mode="json"),
            "compact": settings.compact_limits.model_dump(mode="json", exclude={"live_enabled"}),
            "language": request.output_language,
            "budget": request.max_requests,
            "fixture": request.fixture_name if request.mode == "fixture" else None,
            "mode_family": "fixture" if request.mode == "fixture" else "provider",
        }
    )


class InvestigationService:
    def __init__(self, documents, store, gemini):
        self.documents, self.store, self.gemini = documents, store, gemini
        self.snapshots = InvestigationStore(store)
        self.graph = self._compile()

    def _event(self, state, kind, node, summary, role=None, ids=()):
        state.events.append(
            InvestigationEvent(
                event_id=uuid.uuid4().hex,
                sequence=len(state.events) + 1,
                timestamp=datetime.now(UTC),
                kind=kind,
                node=node,
                role=role,
                summary=summary,
                inference_ids=tuple(ids),
            )
        )

    def _node(self, name, action, role=None, method="deterministic"):
        def node(state: InvestigationState):
            state = WorkingState.model_validate(state.model_dump())
            state.errors.pop(name, None)
            start, began = datetime.now(UTC), perf_counter()
            self._event(
                state, "agent_started" if role else "node_started", name, "Executing " + name, role
            )
            # Persist before work: no successful inference is lost if a later node fails.
            state.updated_at = start
            state = WorkingState.model_validate(self.snapshots.save(state).model_dump())
            outcome = AgentStatus.completed
            try:
                outcome = action(state) or AgentStatus.completed
            except InferenceError as exc:
                state.errors[name] = exc.category + ": " + exc.message
                state.phase_status[name] = AgentStatus.failed
                outcome = AgentStatus.failed
                if exc.category in QUOTA:
                    self._event(
                        state,
                        "quota_blocked",
                        name,
                        "Shared request admission or provider quota blocked work.",
                    )
                elif exc.category == "server":
                    self._event(
                        state,
                        "provider_unavailable",
                        name,
                        "Provider unavailable; no automatic retry.",
                    )
            except (ValueError, DocumentError):
                state.errors[name] = "validation_failed: Node input or evidence validation failed."
                state.phase_status[name] = AgentStatus.failed
                outcome = AgentStatus.failed
            except Exception:
                state.errors[name] = "internal_error: Node failed; sensitive details withheld."
                state.phase_status[name] = AgentStatus.failed
                outcome = AgentStatus.failed
            stop = datetime.now(UTC)
            routers = {
                "prepare": self._prepared_route,
                "extraction": self._extracted_route,
                "individual": self._individual_route,
            }
            if name in routers:
                self._event(
                    state,
                    "route_selected",
                    name,
                    "Conditional edge selected: " + routers[name](state),
                )
            duration = max(0, perf_counter() - began)
            state.executions.append(
                AgentExecution(
                    execution_id=uuid.uuid4().hex,
                    role=role,
                    node=name,
                    status=outcome,
                    started_at=start,
                    completed_at=stop,
                    duration_seconds=duration,
                    method=method,
                )
            )
            state.coverage.executed_nodes.append(name)
            if outcome == AgentStatus.completed and name not in state.completed_nodes:
                state.completed_nodes.append(name)
            state.pending_nodes = [n for n in NODES if n not in state.completed_nodes]
            self._event(
                state,
                "agent_failed"
                if outcome == AgentStatus.failed
                else "agent_skipped"
                if outcome in {AgentStatus.blocked, AgentStatus.skipped}
                else "agent_completed"
                if role
                else "node_completed",
                name,
                "Node finished with status " + outcome.value,
                role,
            )
            state.updated_at = stop
            state.analysis.updated_at = stop
            self.store.save(state.analysis)
            saved = self.snapshots.save(state)
            return saved.model_dump(mode="python")

        return node

    def _compile(self):
        builder = StateGraph(InvestigationState)
        builder.add_node("initialize", self._node("initialize", self._initialize))
        builder.add_node("prepare", self._node("prepare", self._prepare))
        for phase in ("extraction", "individual", "global"):
            role = Role.extraction if phase == "extraction" else None
            builder.add_node(
                phase, self._node(phase, lambda s, p=phase: self._phase(s, p), role, "shared_phase")
            )
        builder.add_node("blocked_dependents", self._node("blocked_dependents", self._blocked))
        for role in SPECIALISTS:
            builder.add_node(
                role.value,
                self._node(
                    role.value,
                    lambda s, r=role: self._specialist(s, r),
                    role,
                    "shared_response_projection",
                ),
            )
        builder.add_node("challenger", self._node("challenger", self._challenge, Role.challenger))
        builder.add_node(
            "coordinator", self._node("coordinator", self._coordinate, Role.coordinator)
        )
        builder.add_node("finalize", self._node("finalize", self._finalize))
        builder.add_node("persist", self._node("persist", lambda _: None))
        builder.add_edge(START, "initialize")
        builder.add_edge("initialize", "prepare")
        builder.add_conditional_edges(
            "prepare",
            self._prepared_route,
            {"ready": "extraction", "blocked": "blocked_dependents"},
        )
        builder.add_conditional_edges(
            "extraction",
            self._extracted_route,
            {"ready": "individual", "blocked": "blocked_dependents"},
        )
        builder.add_conditional_edges(
            "individual",
            self._individual_route,
            {"ready": "global", "partial": Role.business.value},
        )
        builder.add_edge("global", Role.business.value)
        for a, b in zip(SPECIALISTS, SPECIALISTS[1:]):
            builder.add_edge(a.value, b.value)
        builder.add_edge(SPECIALISTS[-1].value, "challenger")
        builder.add_edge("blocked_dependents", "challenger")
        builder.add_edge("challenger", "coordinator")
        builder.add_edge("coordinator", "finalize")
        builder.add_edge("finalize", "persist")
        builder.add_edge("persist", END)
        return builder.compile()

    def _prepared_route(self, state):
        route = "blocked" if "prepare" in state.errors else "ready"
        return route

    def _extracted_route(self, state):
        return (
            "ready"
            if state.phase_status.get("extraction") == AgentStatus.completed
            and state.analysis.requirements
            else "blocked"
        )

    def _individual_route(self, state):
        return (
            "ready" if state.phase_status.get("individual") == AgentStatus.completed else "partial"
        )

    def _initialize(self, state):
        state.status = AnalysisStatus.running
        state.analysis.status = AnalysisStatus.running
        state.coverage.blocked_roles = []
        self._event(
            state,
            "investigation_started",
            "initialize",
            "Invoking real LangGraph workflow; no artificial progress.",
        )

    def _prepare(self, state):
        context = CompactContext(self.document)
        if self.document.status != "complete":
            raise ValueError("Incomplete document")
        state.coverage.prepared_source_ids = [r.source_id for r in context.references.values()]
        self._event(
            state, "route_selected", "prepare", "Document ready; semantic extraction eligible."
        )

    def _inference_ids(self, state, phases):
        keys = {
            m.cache_key
            for m in state.analysis.metrics.requests
            if m.stage.removeprefix("compact_") in phases and m.status == "success"
        }
        keys.update(
            k
            for k, value in state.analysis.batch_checkpoints.items()
            if value["stage"].removeprefix("compact_") in phases
        )
        return tuple(sorted(keys))

    def _phase(self, state, phase):
        analysis = state.analysis
        if state.phase_status.get(phase) == AgentStatus.completed:
            for requirement in analysis.requirements:
                validate_requirement(self.document, requirement)
            self._event(
                state,
                "checkpoint_reused",
                phase,
                "Compatible completed phase reused without inference.",
                ids=self._inference_ids(state, {phase}),
            )
            if phase == "extraction":
                self._contribution(
                    state, Role.extraction, analysis.requirements, [], [], "checkpoint_reuse"
                )
            return AgentStatus.completed
        state.errors.pop(phase, None)
        analysis.coverage.partial_reasons = []
        analysis.rejected = [r for r in analysis.rejected if r.stage != phase]
        analysis.completed_steps = [p for p in analysis.completed_steps if p != phase]
        if phase == "extraction":
            analysis.requirements = []
            analysis.coverage.extraction_source_ids = []
            analysis.coverage.extraction_source_block_ids = []
        elif phase == "individual":
            analysis.assessments = []
            analysis.coverage.individually_assessed_requirement_ids = []
        else:
            analysis.coverage.global_source_ids = []
            analysis.coverage.global_section_ids = []
            analysis.clarification_questions = []
        analysis.findings = [f for f in analysis.findings if phase not in f.provenance]
        adapter = InvestigationAdapter(self.documents, self.store, self.gemini)
        adapter.context = CompactContext(self.document)
        before = len(analysis.metrics.requests)
        self._event(
            state,
            "shared_inference_started",
            phase,
            "Resolving shared phase through checkpoints/cache, fixture or authorized provider.",
        )
        try:
            getattr(adapter, "_extract" if phase == "extraction" else "_" + phase)(
                self.document, analysis
            )
        finally:
            for metric in analysis.metrics.requests[before:]:
                if metric.cache_status in {"hit", "miss"}:
                    self._event(
                        state,
                        "cache_" + metric.cache_status,
                        phase,
                        "Centralized response cache " + metric.cache_status,
                        ids=(metric.cache_key,),
                    )
                self._event(
                    state,
                    "shared_inference_completed"
                    if metric.status == "success"
                    else "shared_inference_failed",
                    phase,
                    metric.provenance + ": " + metric.status,
                    ids=(metric.cache_key,),
                )
            state.usage = analysis.metrics.model_copy(deep=True)
            state.execution_provenance = list(dict.fromkeys(analysis.execution_provenance))
        valid = (
            phase in analysis.completed_steps
            and not any(r.stage == phase for r in analysis.rejected)
            and not analysis.coverage.partial_reasons
        )
        if phase == "extraction":
            valid &= bool(analysis.requirements)
            for requirement in analysis.requirements:
                validate_requirement(self.document, requirement)
            state.classifications = {r.requirement_id: r.category for r in analysis.requirements}
        if phase == "individual":
            valid &= {a.requirement_id for a in analysis.assessments} == {
                r.requirement_id for r in analysis.requirements
            }
        state.phase_status[phase] = AgentStatus.completed if valid else AgentStatus.partial
        if not valid:
            state.errors[phase] = (
                "partial_response: Phase inventory, coverage or evidence is incomplete."
            )
        self._event(
            state,
            "route_selected",
            phase,
            "Validated phase; dependent work eligible."
            if valid
            else "Dependent inference blocked; deterministic processing continues.",
        )
        if phase == "extraction":
            self._contribution(
                state, Role.extraction, analysis.requirements, [], [], "shared_phase"
            )
        return state.phase_status[phase]

    def _blocked(self, state):
        for role in SPECIALISTS:
            self._event(
                state,
                "agent_skipped",
                "blocked_dependents",
                "Valid semantic extraction unavailable; dependent role blocked.",
                role,
            )
            state.coverage.blocked_roles.append(role)
        return AgentStatus.completed

    def _contribution(self, state, role, requirements, assessments, findings, method):
        start = datetime.now(UTC)
        phases = {"extraction"} if role == Role.extraction else {"individual", "global"}
        if role in {Role.challenger, Role.coordinator}:
            phases = set()
        ids = self._inference_ids(state, phases)
        refs = {e.reference.source_id: e.reference for r in requirements for e in r.evidence}
        for finding in findings:
            refs.update({e.reference.source_id: e.reference for e in finding.evidence})
        metrics = [m for m in state.analysis.metrics.requests if m.cache_key in ids]
        stop = datetime.now(UTC)
        status = (
            AgentStatus.completed
            if all(state.phase_status.get(p) == AgentStatus.completed for p in phases)
            else AgentStatus.partial
        )
        contribution = AgentContribution(
            contribution_id=stable_id("contribution", state.investigation_id, role.value),
            role=role,
            requirement_ids=tuple(r.requirement_id for r in requirements),
            sources=tuple(refs.values()),
            assessments=tuple(assessments),
            finding_ids=tuple(f.finding_id for f in findings),
            execution_method=method,
            input_provenance=tuple(sorted({m.provenance for m in metrics})),
            shared_inference_ids=ids,
            started_at=start,
            completed_at=stop,
            duration_seconds=max(0, (stop - start).total_seconds()),
            validation_status=status,
            limitations=(
                "Shared response projection; not an independent opinion or semantic proof.",
            ),
        )
        state.contributions = [c for c in state.contributions if c.role != role] + [contribution]
        for finding in findings:
            if role in {Role.challenger, Role.coordinator}:
                continue
            stage_ids = tuple(state.analysis.finding_inference_ids.get(finding.finding_id, []))
            state.candidate_findings.append(
                AgentFinding(
                    finding=finding.model_copy(deep=True),
                    originating_roles=(role,),
                    shared_inference_ids=stage_ids,
                    request_ids=tuple(
                        m.request_id
                        for m in metrics
                        if m.cache_key in stage_ids
                        and m.status in {"success", "partially_rejected"}
                    ),
                )
            )
        return status

    def _specialist(self, state, role):
        if not state.analysis.assessments and not state.analysis.findings:
            state.coverage.blocked_roles.append(role)
            self._event(
                state,
                "agent_skipped",
                role.value,
                "No usable shared review output; specialist projection blocked.",
                role,
            )
            return AgentStatus.blocked
        definition = next(d for d in DEFINITIONS if d.role == role)
        selected = relevant_requirements(definition, state.analysis.requirements)
        findings = [f for f in state.analysis.findings if relevant_finding(definition, f, selected)]
        selected.update(r for f in findings for r in f.requirement_ids)
        requirements = [r for r in state.analysis.requirements if r.requirement_id in selected]
        assessments = [
            a.model_copy(
                update={
                    "criteria": [c for c in a.criteria if c.criterion.value in definition.criteria]
                }
            )
            for a in state.analysis.assessments
            if a.requirement_id in selected
        ]
        return self._contribution(
            state, role, requirements, assessments, findings, "shared_response_projection"
        )

    def _challenge(self, state):
        state.accepted_findings = []
        state.rejected_findings = [r for r in state.analysis.rejected if r.kind == "finding"]
        state.evidence_outcomes = []
        ids = {r.requirement_id for r in state.analysis.requirements}
        for requirement in state.analysis.requirements:
            validate_requirement(self.document, requirement)
            state.evidence_outcomes.append(
                EvidenceOutcome(
                    item_id=requirement.requirement_id,
                    valid=True,
                    reason="Source ownership and reconstruction validated; semantics unverified",
                    source_ids=tuple(e.reference.source_id for e in requirement.evidence),
                )
            )
        for rejected in state.rejected_findings:
            self._event(
                state,
                "evidence_rejected",
                "challenger",
                "Upstream structured/evidence validation rejected a finding.",
                Role.challenger,
            )
        for candidate in state.candidate_findings:
            outcome = challenge(self.document, candidate, ids)
            state.evidence_outcomes.append(outcome)
            if outcome.valid:
                state.accepted_findings.append(
                    candidate.model_copy(update={"source_validation": "valid"})
                )
                self._event(
                    state,
                    "finding_accepted",
                    "challenger",
                    "Source-grounded potential finding; semantics unverified.",
                    Role.challenger,
                    candidate.shared_inference_ids,
                )
            else:
                state.rejected_findings.append(
                    RejectedItem(
                        stage="challenger",
                        kind="finding",
                        reason=outcome.reason,
                        payload={"finding_id": candidate.finding.finding_id},
                    )
                )
                self._event(
                    state, "evidence_rejected", "challenger", outcome.reason, Role.challenger
                )

        self._contribution(
            state,
            Role.challenger,
            state.analysis.requirements,
            [],
            [c.finding for c in state.accepted_findings],
            "deterministic",
        )

    def _coordinate(self, state):
        state.accepted_findings, count = consolidate(state.accepted_findings)
        state.disagreements = disagreements(state.contributions, state.accepted_findings)
        for _ in range(count):
            self._event(
                state,
                "finding_deduplicated",
                "coordinator",
                "Conservatively merged identical finding; role/request provenance retained.",
                Role.coordinator,
            )
        state.analysis.coverage.accepted_findings = len(state.accepted_findings)
        state.analysis.coverage.rejected_findings = len(state.rejected_findings)
        state.analysis.coverage.extracted_requirements = len(state.analysis.requirements)
        state.coverage.analysis = state.analysis.coverage.model_copy(deep=True)
        state.coverage.completed_roles = [
            c.role for c in state.contributions if c.validation_status == AgentStatus.completed
        ]
        self._contribution(
            state,
            Role.coordinator,
            state.analysis.requirements,
            [],
            [c.finding for c in state.accepted_findings],
            "deterministic",
        )
        state.coverage.completed_roles = [
            c.role for c in state.contributions if c.validation_status == AgentStatus.completed
        ]

    def _finalize(self, state):
        if any(value.split(":", 1)[0] in QUOTA for value in state.errors.values()):
            state.status = AnalysisStatus.quota_blocked
        elif not state.analysis.requirements:
            state.status = AnalysisStatus.failed
        elif (
            state.errors
            or state.rejected_findings
            or state.disagreements
            or any(
                state.phase_status.get(p) != AgentStatus.completed
                for p in ("extraction", "individual", "global")
            )
        ):
            state.status = AnalysisStatus.partial
        else:
            state.status = AnalysisStatus.completed
        state.analysis.status = state.status
        state.usage = state.analysis.metrics.model_copy(deep=True)
        self._event(
            state,
            "investigation_" + state.status.value,
            "finalize",
            "Investigation ended with status "
            + state.status.value
            + "; no semantic proof claimed.",
        )

    def from_completed_analysis(self, analysis):
        """Run existing deterministic LangGraph nodes over validated completed phases only."""
        from app.schemas.investigations import InvestigationRequest

        self.document = self.documents.get(analysis.request.document_id).content
        if (
            set(analysis.completed_steps) != {"extraction", "individual", "global"}
            or analysis.document_fingerprint != self.document.fingerprint
            or analysis.parser_version != self.document.parser_version
        ):
            raise DocumentError(
                "completed_analysis_required", "Compatible completed phases required.", 409
            )
        for requirement in analysis.requirements:
            validate_requirement(self.document, requirement)
        request = InvestigationRequest(
            document_id=self.document.document_id, mode="cache_only", max_requests=0
        )
        now = datetime.now(UTC)
        # Preserve the source analysis and all provider records; projections get a new identity.
        projected = analysis.model_copy(deep=True)
        projected.analysis_id = "analysis_" + uuid.uuid4().hex
        state = InvestigationResult(
            investigation_id="investigation_" + uuid.uuid4().hex,
            document_id=self.document.document_id,
            document_fingerprint=self.document.fingerprint,
            configuration=request,
            compatibility_hash=compatibility(self.document, self.gemini.settings, request),
            analysis=projected,
            agents=list(DEFINITIONS),
            request_budget=0,
            coverage=WorkflowCoverage(analysis=projected.coverage),
            phase_status={p: AgentStatus.completed for p in ("extraction", "individual", "global")},
            completed_nodes=["extraction", "individual", "global"],
            started_at=now,
            updated_at=now,
        )
        with self.snapshots.lease(state.investigation_id), tracing_context(enabled=False):
            output = self.graph.invoke(
                state.model_dump(mode="python"), config={"recursion_limit": 40}
            )
            return self.snapshots.save(InvestigationResult.model_validate(output))

    def run(self, request):
        if request.mode == "fixture" and self.gemini.settings.app_env == "production":
            raise DocumentError("fixture_disabled", "Synthetic fixtures are development-only.", 403)
        if request.mode == "live" and not request.authorize_live:
            raise DocumentError(
                "live_not_authorized", "Live inference requires explicit authorization.", 403
            )
        self.document = self.documents.get(request.document_id).content
        signature = compatibility(self.document, self.gemini.settings, request)
        now = datetime.now(UTC)
        if request.resume_id:
            state = self.snapshots.get(request.resume_id)
            if state.compatibility_hash != signature or state.schema_version != VERSION:
                raise DocumentError(
                    "resume_mismatch", "Document, configuration, prompts or schemas differ.", 409
                )
            analysis = state.analysis.model_copy(deep=True)
            # A process can stop after the shared service saved a successful batch but
            # before the graph node checkpoint. Recover those newer domain checkpoints.
            try:
                latest = self.store.get(analysis.analysis_id)
            except DocumentError as exc:
                if exc.code != "analysis_not_found":
                    raise
            else:
                if (
                    latest.document_fingerprint != state.document_fingerprint
                    or latest.parser_version != self.document.parser_version
                    or latest.schema_version != SCHEMA_VERSION
                    or latest.request.document_id != request.document_id
                    or latest.request.transport_profile != "compact"
                    or latest.request.output_language != request.output_language
                    or latest.request.max_requests != request.max_requests
                    or (latest.request.mode == "fixture") != (request.mode == "fixture")
                ):
                    raise DocumentError(
                        "resume_mismatch", "Persisted batch configuration differs.", 409
                    )
                analysis = latest.model_copy(deep=True)
            analysis.request = analysis.request.model_copy(
                update={"mode": request.mode, "authorize_live": request.authorize_live}
            )
            state = state.model_copy(
                update={
                    "configuration": request,
                    "analysis": analysis,
                    "candidate_findings": [],
                    "accepted_findings": [],
                    "contributions": [],
                    "completed_nodes": [
                        n
                        for n in state.completed_nodes
                        if n in {"extraction", "individual", "global"}
                    ],
                    "pending_nodes": [
                        n for n in NODES if state.phase_status.get(n) != AgentStatus.completed
                    ],
                }
            )
        else:
            analysis = AnalysisResult(
                analysis_id="analysis_" + uuid.uuid4().hex,
                request=AnalysisRequest(
                    document_id=request.document_id,
                    mode=request.mode,
                    authorize_live=request.authorize_live,
                    transport_profile="compact",
                    output_language=request.output_language,
                    max_requests=request.max_requests,
                    fixture_name=request.fixture_name,
                ),
                status=AnalysisStatus.pending,
                document_fingerprint=self.document.fingerprint,
                parser_version=self.document.parser_version,
                created_at=now,
                updated_at=now,
                coverage=AnalysisCoverage(total_source_blocks=len(self.document.blocks)),
            )
            state = InvestigationResult(
                investigation_id="investigation_" + uuid.uuid4().hex,
                document_id=request.document_id,
                document_fingerprint=self.document.fingerprint,
                configuration=request,
                compatibility_hash=signature,
                analysis=analysis,
                agents=list(DEFINITIONS),
                request_budget=request.max_requests,
                coverage=WorkflowCoverage(analysis=analysis.coverage),
                pending_nodes=list(NODES),
                started_at=now,
                updated_at=now,
            )
        with self.snapshots.lease(state.investigation_id), tracing_context(enabled=False):
            # Load again after exclusive lease acquisition to avoid stale concurrent resumes.
            if (
                request.resume_id
                and self.snapshots.get(state.investigation_id).revision != state.revision
            ):
                raise DocumentError(
                    "investigation_conflict", "Investigation changed during resume.", 409
                )
            began = perf_counter()
            output = self.graph.invoke(
                state.model_dump(mode="python"), config={"recursion_limit": 40}
            )
            result = InvestigationResult.model_validate(output)
            result = result.model_copy(
                update={
                    "execution_duration_seconds": result.execution_duration_seconds
                    + max(0, perf_counter() - began)
                }
            )
            return self.snapshots.save(result)
