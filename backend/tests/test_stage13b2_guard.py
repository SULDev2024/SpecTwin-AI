"""Required batch gate: isolated mocked provider only, never external requests."""

import json

import pytest
from test_compact import response
from test_integration13b0 import extract
from test_integration13b0 import handoff as handoff


def test_report_distinguishes_context_from_assessment(handoff):
    from app.integration.execution import ExecutionService
    from app.schemas.integration import IntegrationRequest
    from app.storage.reports import ReportStore

    h = handoff
    state = extract(h)
    run = ExecutionService(h.documents, h.store, h.settings).execute(
        IntegrationRequest(
            document_id=h.doc.content.document_id,
            mode="existing",
            analysis_id=state.analysis.analysis_id,
            formats=["json"],
        )
    )
    report = ReportStore(h.store.root / "reports").get(run.artifacts["report"][0])
    c = report.report.coverage
    assert c.supplied_source_blocks == 82 and c.unassessed_source_blocks == 42
    assert c.nonblank_source_blocks == 82 and c.blank_source_blocks == 42
    assert c.individually_assessed_source_blocks == 0 and c.unassessed_nonblank_source_blocks == 82


@pytest.mark.parametrize("reject_first", [False, True])
def test_assessment_batch_gate(handoff, reject_first):
    h = handoff
    h.settings.compact_limits.max_requirements = 2
    original = h.client.models.generate_content.side_effect

    def generate(**kwargs):
        result = original(**kwargs)
        value = json.loads(result.text)
        if "requirements" in value:
            first = value["requirements"][0]
            value["requirements"] = [
                dict(first, statement=first["statement"] + " " + str(i)) for i in range(3)
            ]
        elif "assessments" in value and reject_first:
            value["assessments"] = value["assessments"][:1]
        return response(value)

    h.client.models.generate_content.side_effect = generate
    state = extract(h)
    state = h.service.execute(
        h.doc.content.document_id,
        "individual",
        live=True,
        authorize=True,
        budget=2,
        resume=state.execution_id,
    )
    individual = [p for p, _ in h.calls if p == "individual"]
    assert len(individual) == (1 if reject_first else 2)
    assert state.phase_status["individual"] == ("partial" if reject_first else "completed")
    assert len(state.analysis.assessments) == (1 if reject_first else 3)
    assert state.phase_status["extraction"] == "completed"
