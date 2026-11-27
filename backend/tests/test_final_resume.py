"""Synthetic Stage 13B.2T scope, evidence, independent global gate and bounded SDK mocks."""

import json
from unittest.mock import MagicMock

import pytest
from app.integration.final_received_prefix import complete_prefix_records
from app.integration.final_resume import apply_records, execute, global_gate, prepare
from app.services.final_reference import SYSTEM, TASKS, TGlobal, TIndividual
from test_compact import compact as compact
from test_compact import response
from test_quotation_recovery import sample as sample


def recovery_for(h, analysis):
    analysis = analysis.model_copy(deep=True)
    analysis.assessments = analysis.assessments[:1]
    analysis.completed_steps = ["extraction"]
    return {
        "analysis": analysis.model_dump(mode="json"),
        "target_requirement_ids": [analysis.requirements[1].requirement_id],
    }


def test_concise_scope_budget_and_uncertainty(sample):
    h, analysis, _ = sample
    recovery = recovery_for(h, analysis)
    plan = prepare(h.parsed.content, recovery, h.settings, h.gemini)
    for request, schema in zip(plan["requests"], (TIndividual, TGlobal)):
        system, content, config, _ = h.gemini.prepare(
            request["stage"], request["payload"], schema, "ru"
        )
        outgoing = json.loads(content[content.index("\n") + 1 :])
        assert outgoing == request["payload"] and system == SYSTEM
        assert config["max_output_tokens"] == (
            16384 if request["stage"].endswith("individual") else 24000
        )
        assert request["headroom"] > 2500
        assert "quote" not in str(schema.model_json_schema()["$defs"]["TCitation"]["properties"])
    assert plan["requests"][0]["requirement_aliases"] == ["R2"]
    assert plan["requests"][1]["requirement_aliases"] == ["R1", "R2"]
    assert plan["requests"][1]["payload"]["individual_assessment_status"][
        "incomplete_requirement_ids"
    ] == ["R2"]
    assert "uncertainty" in TIndividual.model_json_schema()["$defs"]["TAssessment"]["required"]


@pytest.mark.parametrize("mode", ["complete", "partial", "truncated", "provider_failure"])
def test_two_attempts_and_independent_global_gate(sample, tmp_path, monkeypatch, mode):
    h, analysis, _ = sample
    recovery = recovery_for(h, analysis)
    plan = prepare(h.parsed.content, recovery, h.settings, h.gemini)
    monkeypatch.setattr("app.integration.live_execution.ROOT", tmp_path)
    client = MagicMock()
    client.__enter__.return_value = client
    calls = []

    def generate(**kwargs):
        stage = next(s for s, t in TASKS.items() if kwargs["contents"].startswith(t))
        payload = json.loads(kwargs["contents"].split("\n", 1)[1])
        calls.append((stage, payload))
        if stage.endswith("individual"):
            assert [r["id"] for r in payload["requirements"]] == ["R2"]
            if mode == "provider_failure":
                raise RuntimeError("Synthetic provider failure")
            value = dict(
                assessments=[
                    dict(
                        requirement_id="R2",
                        outcomes=["satisfied"] * 10,
                        issue_reasons={"traceability": "inconsistent reason"}
                        if mode == "partial"
                        else {},
                        uncertainty=[],
                    )
                ],
                findings=[],
                coverage_complete=True,
                limitations=[],
            )
            return response(value, finish="MAX_TOKENS" if mode == "truncated" else "STOP")
        assert [r["id"] for r in payload["requirements"]] == ["R1", "R2"]
        assert (
            payload["individual_assessment_status"]["global_depends_on_individual_verdicts"]
            is False
        )
        if mode == "partial":
            assert payload["individual_assessment_status"]["incomplete_requirement_ids"] == ["R2"]
        return response(
            dict(
                findings=[],
                reviewed_section_ids=[h["id"] for h in payload["headings"]],
                clarification_questions=[],
                coverage_complete=True,
                limitations=[],
            )
        )

    client.models.generate_content.side_effect = generate
    output = tmp_path / "docs/artifacts/stage-13b/final-test"
    store = tmp_path / "data/intelligence/stage13b-workspace/final-test"
    with pytest.raises(ValueError, match="authorization"):
        execute(
            h.parsed.content,
            recovery,
            plan,
            output,
            store,
            h.settings,
            live=False,
            authorize=False,
            budget=2,
        )
    state = execute(
        h.parsed.content,
        recovery,
        plan,
        output,
        store,
        h.settings,
        live=True,
        authorize=True,
        budget=2,
        client_factory=MagicMock(return_value=client),
    )
    assert len(calls) == (1 if mode == "provider_failure" else 2)
    assert state["actual_live_requests"] == len(calls)
    assert state["status"] == ("semantic_phases_completed" if mode == "complete" else "partial")
    assert state["analysis"]["assessments"][0] == recovery["analysis"]["assessments"][0]
    if mode != "provider_failure":
        assert "global" in state["analysis"]["completed_steps"]
    with pytest.raises(ValueError, match="fresh"):
        execute(
            h.parsed.content,
            recovery,
            plan,
            output,
            store,
            h.settings,
            live=True,
            authorize=True,
            budget=2,
        )


def test_invalid_essential_reference_never_supports_verdict(sample):
    h, analysis, _ = sample
    recovery = recovery_for(h, analysis)
    request = prepare(h.parsed.content, recovery, h.settings, h.gemini)["requests"][0]
    raw = dict(
        assessments=[
            dict(
                requirement_id="R2",
                outcomes=["potential_issue"] + ["satisfied"] * 9,
                issue_reasons={"clarity": "Synthetic"},
                uncertainty=[],
            )
        ],
        findings=[
            dict(
                category="ambiguity",
                criterion="clarity",
                related_criteria=[],
                requirement_ids=["R2"],
                severity="low",
                claim="Synthetic claim",
                impact="Synthetic impact",
                evidence=[dict(source_id="R2", relevance="Not a source")],
                recommendation=dict(kind="clarification", text="Synthetic recommendation"),
                uncertainty=[],
            )
        ],
        coverage_complete=True,
        limitations=[],
    )
    from app.schemas.intelligence import AnalysisResult

    current = AnalysisResult.model_validate(recovery["analysis"])
    phase, valid = apply_records(h.parsed.content, current, request, raw, envelope_complete=True)
    assert not valid and len(phase["quarantine"]) == 1 and len(phase["partial"]) == 1
    assert len(current.assessments) == 1
    assert global_gate(h.parsed.content, current, recovery["target_requirement_ids"])["safe"]


def test_received_prefix_scalar_coverage_does_not_close_missing_root():
    text = '{"assessments":[],"findings":[],"coverage_complete":true'
    records, complete = complete_prefix_records(text, scalar_keys={"coverage_complete"})
    assert not complete and records["coverage_complete"]["value"] is True


def test_explicit_related_criteria_preserve_one_distinct_claim(sample):
    h, analysis, _ = sample
    recovery = recovery_for(h, analysis)
    request = prepare(h.parsed.content, recovery, h.settings, h.gemini)["requests"][0]
    source = request["payload"]["requirements"][0]["s"][0]
    raw = dict(
        assessments=[
            dict(
                requirement_id="R2",
                outcomes=["potential_issue"] * 2 + ["satisfied"] * 8,
                issue_reasons={
                    "clarity": "Synthetic concern",
                    "unambiguity": "Synthetic related concern",
                },
                uncertainty=[],
            )
        ],
        findings=[
            dict(
                category="ambiguity",
                criterion="clarity",
                related_criteria=["unambiguity"],
                requirement_ids=["R2"],
                severity="low",
                claim="Synthetic single claim",
                impact="Synthetic impact",
                evidence=[dict(source_id=source, relevance="Synthetic relation")],
                recommendation=dict(kind="clarification", text="Synthetic clarification"),
                uncertainty=[],
            )
        ],
        coverage_complete=True,
        limitations=[],
    )
    from app.schemas.intelligence import AnalysisResult

    current = AnalysisResult.model_validate(recovery["analysis"])
    phase, valid = apply_records(h.parsed.content, current, request, raw, envelope_complete=True)
    assert valid and len(phase["accepted_findings"]) == 1 and len(current.assessments) == 2


def test_report_summary_qualifies_rejected_passport_records(tmp_path):
    from app.core.config import Settings
    from app.reporting.aggregation import sections
    from app.reporting.collection import collect
    from app.reporting.fixtures import seed_synthetic
    from app.reporting.service import ReportService
    from app.storage.intelligence import IntelligenceStore

    store = IntelligenceStore(tmp_path / "synthetic", Settings(_env_file=None).intelligence_limits)
    documents, request = seed_synthetic(store)
    request.configuration.formats = ["json"]
    result = ReportService(documents, store).generate(request)
    report = result.report
    assert report.metadata.synthetic
    report.findings[0].passport_status = "rejected_unsupported_claim"
    report.findings[0].finding.provenance = ["reference_t_global"]
    generated = sections(report, collect(request, documents, store))
    rows = generated[0].rows
    registry = next(row for row in rows if "включая отклоненные" in row[0])
    assert "1 отклонено" in registry[1]
    assert str(len(report.findings) - 1) + " потенциальных" in registry[1]
    global_section = next(s for s in generated if s.section_id == "global")
    assert report.findings[0].finding.finding_id in "\n".join(global_section.paragraphs)
