"""Explicitly mocked cache finding attribution through genuine LangGraph execution."""

from app.schemas.investigations import InvestigationRequest
from app.services.pilot_integration import PilotInvestigationReuse
from app.services.pilot_intelligence import PilotContext, PilotIntelligenceService
from test_stage03c import harness, seed_all


def test_cached_finding_retains_real_cache_key_attribution(tmp_path):
    parsed, documents, settings, store = harness(tmp_path)
    provider, request = seed_all(parsed, settings, store)
    context = PilotContext(parsed.content)
    sources = [s for s in context.sources if s["k"] == "paragraph"]
    for entry in store.inspect_cache():
        payload = store.get_cache(entry["key"])
        if "reviewed_section_ids" not in payload:
            continue
        payload["findings"] = [
            dict(
                category="contradiction",
                criterion="consistency",
                requirement_ids=["R1", "R2"],
                severity="high",
                explanation="SYNTHETIC candidate.",
                impact="Synthetic interpretation requires review.",
                related_behavior="Synthetic constraints.",
                evidence=[dict(source_id=s["id"], quote=s["t"], match="exact") for s in sources],
                recommendation=dict(kind="clarification", text="Clarify the synthetic policy."),
            )
        ]
        store.put_cache(entry["key"], payload)
    source = PilotIntelligenceService(documents, store, provider).run(request)
    assert source.findings and source.finding_inference_ids[source.findings[0].finding_id]
    investigation = PilotInvestigationReuse(documents, store, provider, source).run(
        InvestigationRequest(
            document_id=parsed.content.document_id, mode="cache_only", max_requests=0
        )
    )
    assert investigation.accepted_findings
    assert all(c.shared_inference_ids for c in investigation.accepted_findings)
    assert investigation.usage.live_attempts == 0
