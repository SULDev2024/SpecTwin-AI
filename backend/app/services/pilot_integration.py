"""Explicit persisted-pilot import into the existing actual LangGraph workflow."""

from app.schemas.investigations import AgentStatus, Role
from app.services.investigation_challenger import validate_requirement
from app.services.investigations import InvestigationService
from app.services.pilot_intelligence import PilotContext, phase_valid


class PilotInvestigationReuse(InvestigationService):
    """Reuse actual validated phase artifacts; do not mislabel a role-prompt cache hit."""

    def __init__(self, documents, store, gemini, source):
        self.source = source.model_copy(deep=True)
        super().__init__(documents, store, gemini)

    def _prepare(self, state):
        if self.source.document_fingerprint != self.document.fingerprint or (
            self.source.request.document_id != self.document.document_id
        ):
            raise ValueError("Pilot document mismatch")
        context = PilotContext(self.document)
        if context.manifest["included"] != self.source.context_manifest["included"]:
            raise ValueError("Pilot source selection differs")
        state.coverage.prepared_source_ids = [r.source_id for r in context.references.values()]
        self._event(
            state,
            "persisted_pilot_import",
            "prepare",
            "Importing validated pilot phases; native role-scoped keys differ; zero inference.",
        )

    def _phase(self, state, phase):
        if not phase_valid(self.source, phase):
            state.phase_status[phase] = AgentStatus.blocked
            state.errors[phase] = "pilot_phase_unavailable: No validated persisted phase."
            self._event(
                state, "phase_not_run", phase, "Unavailable pilot phase; no inference attempted."
            )
            return AgentStatus.blocked
        analysis = state.analysis
        for requirement in self.source.requirements:
            validate_requirement(self.document, requirement)
        analysis.requirements = [r.model_copy(deep=True) for r in self.source.requirements]
        analysis.context_manifest = dict(self.source.context_manifest)
        analysis.prompt_metadata.update(self.source.prompt_metadata)
        for key, checkpoint in self.source.batch_checkpoints.items():
            if checkpoint["stage"] == "compact_" + phase:
                analysis.batch_checkpoints[key] = dict(checkpoint)
        if phase == "extraction":
            analysis.coverage.extraction_source_ids = list(
                self.source.coverage.extraction_source_ids
            )
            analysis.coverage.extraction_source_block_ids = list(
                self.source.coverage.extraction_source_block_ids
            )
            analysis.coverage.extracted_requirements = len(analysis.requirements)
            state.classifications = {r.requirement_id: r.category for r in analysis.requirements}
        elif phase == "individual":
            analysis.assessments = [a.model_copy(deep=True) for a in self.source.assessments]
            analysis.coverage.individually_assessed_requirement_ids = list(
                self.source.coverage.individually_assessed_requirement_ids
            )
        else:
            analysis.coverage.global_source_ids = list(self.source.coverage.global_source_ids)
            analysis.coverage.global_section_ids = list(self.source.coverage.global_section_ids)
            analysis.coverage.global_strategy = "persisted_pilot_subset_reuse"
            analysis.clarification_questions = list(self.source.clarification_questions)
        for finding in self.source.findings:
            if phase in finding.provenance and not any(
                f.finding_id == finding.finding_id for f in analysis.findings
            ):
                analysis.findings.append(finding.model_copy(deep=True))
                analysis.finding_inference_ids[finding.finding_id] = list(
                    self.source.finding_inference_ids[finding.finding_id]
                )
        analysis.completed_steps.append(phase)
        analysis.execution_provenance = ["persisted_pilot_phase_reuse"]
        state.execution_provenance = ["persisted_pilot_phase_reuse"]
        state.phase_status[phase] = AgentStatus.completed
        self._event(
            state,
            "persisted_phase_reused",
            phase,
            "Validated pilot response reused; no fresh inference or role-prompt cache hit.",
            ids=self._inference_ids(state, {phase}),
        )
        if phase == "extraction":
            self._contribution(
                state, Role.extraction, analysis.requirements, [], [], "persisted_phase_reuse"
            )
        return AgentStatus.completed

    def _contribution(self, state, *args, **kwargs):
        status = super()._contribution(state, *args, **kwargs)
        state.contributions[-1] = state.contributions[-1].model_copy(
            update={"input_provenance": ("persisted_pilot_phase_reuse",)}
        )
        return status

    def _finalize(self, state):
        state.errors["pilot_scope"] = "partial_scope: Only selected original blocks were analyzed."
        super()._finalize(state)
        state.analysis.coverage.partial_reasons.append(
            "Partial-document pilot; no full-document semantic coverage."
        )
        state.coverage.analysis = state.analysis.coverage.model_copy(deep=True)
        self._event(
            state, "pilot_scope_retained", "finalize", "Only pilot source content was assessed."
        )
