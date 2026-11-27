"""Expose grounded retained records without promoting their failed parent phase."""

from app.schemas.investigations import AgentStatus
from app.services.pilot_integration import PilotInvestigationReuse


class RetainedPilotInvestigationReuse(PilotInvestigationReuse):
    def _phase(self, state, phase):
        status = super()._phase(state, phase)
        if phase != "global" or status == AgentStatus.completed:
            return status
        retained = [f for f in self.source.findings if "global" in f.provenance]
        for finding in retained:
            if not any(f.finding_id == finding.finding_id for f in state.analysis.findings):
                state.analysis.findings.append(finding.model_copy(deep=True))
                state.analysis.finding_inference_ids[finding.finding_id] = list(
                    self.source.finding_inference_ids[finding.finding_id]
                )
        if retained:
            state.phase_status[phase] = AgentStatus.partial
            self._event(
                state,
                "retained_partial_findings_reused",
                phase,
                "Grounded historical records reused; original consistency phase remains failed.",
                ids=sorted(
                    {
                        key
                        for f in retained
                        for key in self.source.finding_inference_ids[f.finding_id]
                    }
                ),
            )
            return AgentStatus.partial
        return status

    def _contribution(self, state, *args, **kwargs):
        status = super()._contribution(state, *args, **kwargs)
        contribution = state.contributions[-1]
        keys = set(contribution.shared_inference_ids)
        for identity in contribution.finding_ids:
            keys.update(state.analysis.finding_inference_ids.get(identity, []))
        state.contributions[-1] = contribution.model_copy(
            update=dict(
                input_provenance=("retained_historical_live_records_partial_scope",),
                shared_inference_ids=tuple(sorted(keys)),
            )
        )
        return status
