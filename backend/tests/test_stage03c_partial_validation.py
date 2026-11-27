"""Synthetic regressions for partial consistency validation; no provider traffic."""

from app.knowledge_graph.construction import build_graph
from app.schemas.intelligence import AnalysisRequest
from app.services.pilot_intelligence import (
    PilotGeminiService,
    PilotIntelligenceService,
    phase_valid,
)
from test_stage03c import fixture_response, harness, seed_all


def test_invalid_global_source_retains_valid_prior_phases_but_not_acceptance(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)

    def responses(stage, payload):
        response = fixture_response(stage, payload)
        if stage == "compact_global":
            source = next(s for s in payload["sources"] if s["k"] == "paragraph")
            response["findings"] = [
                dict(
                    category="missing_information",
                    criterion="completeness",
                    requirement_ids=["R1"],
                    severity="medium",
                    explanation="SYNTHETIC claim.",
                    impact="Synthetic missing information.",
                    related_behavior="Synthetic rule.",
                    evidence=[dict(source_id="R1", quote=source["t"], match="exact")],
                    recommendation=dict(kind="clarification", text="Clarify the synthetic rule."),
                )
            ]
        return response

    provider = PilotGeminiService(settings, store, fixtures=responses)
    result = PilotIntelligenceService(documents, store, provider).run(
        AnalysisRequest(
            document_id=parsed.content.document_id, mode="fixture", transport_profile="compact"
        )
    )
    assert phase_valid(result, "extraction") and phase_valid(result, "individual")
    assert "global" in result.completed_steps  # Function completion is not response acceptance.
    assert not phase_valid(result, "global") and result.status == "partial"
    assert result.rejected[0].payload["evidence"][0]["source_id"] == "R1"
    assert not any(v["stage"] == "compact_global" for v in result.batch_checkpoints.values())
    assert not result.findings and not store.inspect_cache()


def test_partial_semantic_graph_preserves_original_source_ownership(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider, request = seed_all(parsed, settings, store)
    analysis = PilotIntelligenceService(documents, store, provider).run(request)
    graph = build_graph(parsed.content, mode="validated_analysis", analysis=analysis)
    assert graph.metadata.analysis_id == analysis.analysis_id
    assert graph.metadata.document_fingerprint == parsed.content.fingerprint
    ids = {r.requirement_id for r in analysis.requirements}
    assert ids <= {n.payload.get("requirement_id") for n in graph.nodes}
    assert all(s.document_id == parsed.content.document_id for n in graph.nodes for s in n.sources)
