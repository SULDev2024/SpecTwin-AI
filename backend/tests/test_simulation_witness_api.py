"""Actual verification-to-SimPy API bridge and exact rational transition regression."""

from hashlib import sha256

from app.core.config import Settings
from app.main import create_app
from app.schemas.simulations import (
    ScenarioProvenance,
    SimulationScenario,
    SimulationState,
    SimulationVariable,
)
from app.simulation.engine import run
from app.simulation.evaluator import key
from app.simulation.fixtures import scheduled
from app.storage.documents import DocumentRepository
from app.verification.fixtures import build
from fastapi.testclient import TestClient


def test_actual_verification_witness_api_round_trip(tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("Witness conversion must not initialize an LLM provider")

    parsed, request = build("boolean_conflict")
    lines = [""] * max(b.source.location.line_end for b in parsed.content.blocks)
    for block in parsed.content.blocks:
        start = block.source.location.line_start - 1
        text = block.original_text.splitlines()
        lines[start : start + len(text)] = text
    raw = "\n".join(lines)
    if parsed.content.blocks[-1].original_text.endswith("\n"):
        raw += "\n"
    assert sha256(raw.encode()).hexdigest() == parsed.content.fingerprint
    config = Settings(
        _env_file=None,
        app_env="test",
        gemini_api_key="",
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "intelligence",
    )
    stored = DocumentRepository(config.document_storage_root).ingest(raw.encode(), "witness.md")
    assert stored.document.content.document_id == request.document_id
    client = TestClient(create_app(config, ai_client_factory=forbidden))
    verified = client.post("/api/v1/verifications", json=request.model_dump(mode="json"))
    assert verified.status_code == 201 and verified.json()["conflicts"]
    converted = client.post(
        "/api/v1/simulations/witness", json={"verification_id": verified.json()["verification_id"]}
    )
    assert converted.status_code == 200 and converted.json()["status"] == "witness_initialized"
    assert not converted.json()["event_sequence_reachability_established"]
    simulated = client.post("/api/v1/simulations", json=converted.json()["scenario"])
    assert simulated.status_code == 201
    assert simulated.json()["status"] == "blocked_by_unresolved_conflict"
    assert simulated.json()["reachability"] == "witness_initialized_not_event_sequence_reachable"
    assert simulated.json()["metrics"]["observed_conflicts"] == 1


def test_exact_rational_transitions_merge_compatible_outcomes():
    parsed, request = build("money")
    scope, definition = request.rules[0].scope, request.rules[0].variables[0]
    scenario = SimulationScenario(
        label="Exact synthetic money transition",
        rule_request=request,
        initial_state=SimulationState(
            variables={
                key(scope, definition.name): SimulationVariable(
                    definition=definition, scope=scope, value=None
                )
            }
        ),
        events=[scheduled("rule_check", scope, 0, 0)],
        provenance=ScenarioProvenance(
            kind="synthetic", description="Exact structured outcome fixture."
        ),
    )
    result = run(scenario, parsed.content)
    assert result.status == "completed" and not result.metrics.observed_conflicts
    assert result.final_state.variables[key(scope, "amount")].value == "3/10"
    assert len(result.timeline.entries[0].committed) == 1
    assert len(result.timeline.entries[0].committed[0].rule_ids) == 2
