"""Synthetic offline Stage 8 checks; never evidence of live Gemini semantic accuracy."""

import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.document_processing.engine import parse_document
from app.evidence_verification.artifacts import formal_claim
from app.evidence_verification.engine import run
from app.evidence_verification.fixtures import CASES, build
from app.evidence_verification.semantic import review_payload, validate_review
from app.knowledge_graph.construction import build_graph
from app.main import create_app
from app.schemas.evidence import EvidenceVerificationRequest, SemanticReviewResponse
from app.schemas.intelligence import (
    AnalysisCoverage,
    AnalysisRequest,
    AnalysisResult,
    IntelligenceSettings,
)
from app.services.analysis_cli import main as cli
from app.services.gemini import GeminiService, InferenceError, cache_identity
from app.storage.documents import DocumentRepository
from app.storage.evidence import EvidenceStore
from app.storage.graphs import GraphStore
from app.storage.intelligence import IntelligenceStore
from app.storage.verifications import VerificationStore
from app.verification.fixtures import build as formal_fixture
from app.verification.solver import verify
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError


@pytest.mark.parametrize("case,expected", CASES.items())
def test_independent_fixture_adjudication(case, expected):
    parsed, request, context = build(case)
    result = run(request, parsed.content, **context)
    assert result.passports[-1].decision.status == expected
    assert result.metrics.actual_live_requests == 0
    assert result.coverage.assessed_findings == len(request.candidates)
    assert result.events[-1]["node"] == "persist"
    assert any(e["node"] == "challenger" for e in result.events)
    assert all(p.decision.human_approval == "not_approved" for p in result.passports)


@pytest.mark.parametrize(
    "field,value",
    [
        ("quote", "fabricated"),
        ("start", 1),
        ("end", 100000),
        ("source_id", "src_" + "0" * 32),
        ("document_id", "doc_" + "0" * 32),
        ("block_id", "blk_" + "0" * 32),
    ],
)
def test_corrupt_source_reference_rejected(field, value):
    p, q, c = build("mandatory_boolean")
    setattr(q.candidates[0].finding.evidence[0].reference, field, value)
    r = run(q, p.content, **c)
    assert r.passports[0].decision.status == "rejected_unsupported_claim"
    assert next(e for e in r.events if e["node"] == "semantic_review")["status"] == "not_run"


def test_location_and_requirement_ownership_and_unknown_claim_source():
    for mutation in ("location", "requirement", "claim_source"):
        p, q, c = build("mandatory_boolean")
        if mutation == "location":
            q.candidates[0].finding.evidence[0].reference.location.line_start += 1
        elif mutation == "requirement":
            q.candidates[0].finding.requirement_ids.append("unknown_requirement")
        else:
            q.candidates[0].claims[0].source_ids = ["src_unknown"]
        assert run(q, p.content, **c).passports[0].decision.status == "rejected_unsupported_claim"


def test_normalized_quotation_retains_original_text():
    p, q, c = build("mandatory_boolean")
    evidence = q.candidates[0].finding.evidence[0]
    evidence.cited_quote = "  " + evidence.reference.quote.replace(" ", "  ") + "  "
    evidence.match = "normalized"
    r = run(q, p.content, **c)
    assert r.passports[0].decision.dimensions["source_integrity"] == "validated"
    assert r.passports[0].sources[0].reference.quote == evidence.reference.quote


def test_atomic_claim_support_does_not_approve_financial_impact():
    p, q, c = build("unsupported_business_impact")
    passport = run(q, p.content, **c).passports[0]
    outcomes = list(passport.decision.claim_statuses.values())
    assert outcomes == [
        "formally_inconsistent_under_unreviewed_assumptions",
        "rejected_unsupported_claim",
    ]
    assert passport.decision.status == "partially_supported_finding"
    assert not passport.severity_review["quantified_loss_established"]
    assert passport.severity_review["retained_severity"] == "high"


def test_sat_is_not_a_blanket_rejection():
    p, q, c = build("compatible_bounds")
    claim = q.candidates[0].claims[0]
    v = c["verifications"][0]
    assert v.solver_status == "sat"
    v.checks.clear()
    assert formal_claim(claim, v)[0] == "incomplete"
    claim.kind = "semantic_interpretation"
    assert formal_claim(claim, v)[0] == "not_applicable"


@pytest.mark.parametrize("kind", ["currency", "calendar_period", "customer", "operational_state"])
def test_exact_scope_dimensions_not_inferred_equivalent(kind):
    p, formal = formal_fixture("boolean_conflict")
    from app.schemas.formal import RuleScope

    dimensions = {
        "currency": ["KZT", "USD"],
        "calendar_period": ["P1", "P2"],
        "customer": ["customer_a", "customer_b"],
        "operational_state": ["completed", "declined"],
    }
    for rule, value in zip(formal.rules, dimensions[kind]):
        rule.scope = RuleScope(kind="entity", **{kind: value})
    actual = verify(formal, p.content)
    _, q, _ = build("different_scopes")
    assert formal_claim(q.candidates[0].claims[0], actual)[0] == "contradicted"


def test_permission_does_not_create_obligation():
    p, q, _ = build("mandatory_boolean")
    _, f = formal_fixture("boolean_conflict")
    f.rules[1].modality = "permitted"
    actual = verify(f, p.content)
    assert formal_claim(q.candidates[0].claims[0], actual)[0] == "not_applicable"


@pytest.mark.parametrize("case", ["unreachable", "unsupported"])
def test_unreachable_or_unsupported_not_positive(case):
    p, f = formal_fixture(case)
    actual = verify(f, p.content)
    _, q, _ = build("mandatory_boolean")
    assert formal_claim(q.candidates[0].claims[0], actual)[0] != "supported"


def test_attributed_review_preserves_unapproved_human_boundary():
    p, q, c = build("mandatory_boolean")
    f = c["verifications"][0].request.model_copy(deep=True)
    for rule in f.rules:
        rule.provenance.human_reviewed = True
        rule.provenance.reviewer = "synthetic attributed reviewer"
    actual = verify(f, p.content)
    q.verification_ids = [actual.verification_id]
    r = run(q, p.content, verifications=[actual])
    assert r.passports[0].decision.status == "formally_inconsistent_under_reviewed_assumptions"
    assert r.passports[0].decision.human_approval == "not_approved"


def semantic_setup(tmp_path, outcome="supported"):
    p, q, _ = build("missing_semantic_inference")
    q.mode, q.provenance, q.author, q.max_requests = (
        "cache_only",
        "human_authored",
        "test author",
        1,
    )
    store = IntelligenceStore(tmp_path / "isolated-semantic", IntelligenceSettings())

    def forbidden(**kwargs):
        raise AssertionError("No external provider initialization allowed")

    config = Settings(_env_file=None, gemini_api_key="", app_env="test")
    service = GeminiService(config, store, client_factory=forbidden)
    claim = q.candidates[0].claims[0]
    payload, allowed = review_payload(
        p.content, [claim], set(claim.source_ids), q.max_context_characters
    )
    evidence = q.candidates[0].finding.evidence[0]
    response = SemanticReviewResponse.model_validate(
        dict(
            assessments=[
                dict(
                    claim_id=claim.claim_id,
                    status=outcome,
                    rationale="Isolated MOCKED cache response; not live accuracy.",
                    citations=[
                        dict(
                            source_id=evidence.cited_source_id,
                            quote=evidence.cited_quote,
                            match=evidence.match,
                        )
                    ],
                )
            ]
        )
    )
    _, _, generation, _ = service.prepare(
        "evidence_semantic_review", payload, SemanticReviewResponse, "en"
    )
    key = cache_identity(
        p.content,
        "evidence_semantic_review",
        payload,
        "en",
        SemanticReviewResponse,
        config.gemini_model,
        {"api_version": "v1beta", "parameters": generation},
    )
    return p, q, service, store, payload, allowed, response, key


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("supported", "supported_finding"),
        ("partially_supported", "partially_supported_finding"),
        ("contradicted", "contradicted_by_available_evidence"),
        ("ambiguous", "clarification_required"),
        ("insufficient_evidence", "insufficient_evidence"),
        ("not_assessable", "insufficient_evidence"),
        ("not_run", "verification_incomplete"),
    ],
)
def test_isolated_cache_semantic_outcomes(tmp_path, outcome, expected):
    p, q, service, store, _, _, response, key = semantic_setup(tmp_path, outcome)
    store.put_cache(key, response.model_dump(mode="json"))  # Isolated mocked cache only.
    r = run(q, p.content, gemini=service)
    assert r.passports[0].decision.status == expected
    assert r.metrics.actual_live_requests == 0
    assert r.passports[0].provenance.semantic_method == "cache"
    if outcome == "not_run":
        assert r.coverage.semantic_reviewed_claims == 0
        assert next(e for e in r.events if e["node"] == "semantic_review")["status"] == "not_run"
    assert store.usage()["requests_attempted"] == 0


def test_cache_miss_and_budget_do_not_initialize_provider(tmp_path):
    p, q, service, store, *_ = semantic_setup(tmp_path)
    r = run(q, p.content, gemini=service)
    assert r.passports[0].decision.status == "verification_incomplete"
    assert any("cache_miss" in s for s in r.limitations)
    q.max_requests = 0
    r = run(q, p.content, gemini=service)
    assert not r.metrics.semantic_requests
    assert store.usage()["requests_attempted"] == 0


def test_live_interface_requires_consent_and_server_gate(tmp_path):
    p, q, service, store, *_ = semantic_setup(tmp_path)
    q.mode = "live"
    for authorized, enabled in ((False, False), (True, False), (False, True)):
        q.authorize_live = authorized
        r = run(q, p.content, gemini=service, live_enabled=enabled)
        assert r.metrics.actual_live_requests == 0
        assert r.passports[0].decision.status == "verification_incomplete"
    assert store.usage()["requests_attempted"] == 0


@pytest.mark.parametrize(
    "mutation", ["unknown_claim", "missing", "duplicate", "bad_quote", "unknown_source"]
)
def test_invalid_structured_semantic_review_never_accepted(tmp_path, mutation):
    p, q, service, store, _, allowed, response, key = semantic_setup(tmp_path)
    if mutation == "unknown_claim":
        response.assessments[0].claim_id = "claim_" + "0" * 32
    elif mutation == "missing":
        response.assessments.clear()
    elif mutation == "duplicate":
        response.assessments.append(response.assessments[0])
    elif mutation == "bad_quote":
        response.assessments[0].citations[0].quote = "unrelated fabricated quote"
    else:
        response.assessments[0].citations[0].source_id = "src_unknown"
    assert not validate_review(p.content, response, q.candidates[0].claims, allowed)
    store.put_cache(key, response.model_dump(mode="json"))
    assert (
        run(q, p.content, gemini=service).passports[0].decision.status == "verification_incomplete"
    )
    assert store.get_cache(key) is None


def test_fixture_provider_response_is_never_cached_as_live(tmp_path):
    p, q, service, store, payload, allowed, response, key = semantic_setup(tmp_path)
    transport = AnalysisRequest(document_id=p.content.document_id, mode="fixture")
    service.fixtures = lambda stage, data: response.model_dump(mode="json")
    answer, metric = service.request(
        p.content,
        "evidence_semantic_review",
        payload,
        SemanticReviewResponse,
        transport,
        "isolated-fixture-review",
        lambda a: validate_review(p.content, a, q.candidates[0].claims, allowed),
    )
    assert answer == response and metric.provenance == "fixture_replay"
    assert store.get_cache(key) is None and store.usage()["requests_attempted"] == 0


def test_provider_failure_is_preserved_without_retry(tmp_path):
    p, q, _, _, *_ = semantic_setup(tmp_path)

    class Broken:
        calls = 0

        def request(self, *args):
            self.calls += 1
            raise InferenceError("mocked_unavailable", "Sanitized synthetic failure")

    broken = Broken()
    result = run(q, p.content, gemini=broken)
    assert broken.calls == 1 and "semantic_review_mocked_unavailable" in result.limitations
    assert result.passports[0].decision.status == "verification_incomplete"


def test_context_is_compact_deduplicated_and_unanchored(tmp_path):
    p, q, _, _, payload, _, _, _ = semantic_setup(tmp_path)
    assert len({s["source_id"] for s in payload["sources"]}) == len(payload["sources"])
    assert "severity" not in json.dumps(payload) and "confidence" not in json.dumps(payload)
    with pytest.raises(ValueError):
        review_payload(
            p.content, q.candidates[0].claims, set(q.candidates[0].claims[0].source_ids), 10
        )


@given(st.integers(min_value=0, max_value=30))
@settings(max_examples=12, deadline=None)
def test_source_corruption_never_strengthens_evidence(offset):
    p, q, c = build("mandatory_boolean")
    q.candidates[0].finding.evidence[0].reference.start += offset + 1
    result = run(q, p.content, **c)
    assert result.passports[0].decision.status == "rejected_unsupported_claim"


def storage(tmp_path, case="mandatory_boolean"):
    p, q, c = build(case)
    documents = SimpleNamespace(get=lambda identity: p)
    intelligence = IntelligenceStore(tmp_path / "ai", IntelligenceSettings())
    for v in c["verifications"]:
        VerificationStore(intelligence, documents).save(v)
    return p, q, EvidenceStore(intelligence, documents), intelligence


def test_passport_stability_append_only_history_and_staleness(tmp_path):
    p, q, store, _ = storage(tmp_path)
    first = store.run(q)
    second = store.run(q)
    assert first.run_id != second.run_id
    assert first.passports[0].passport_id == second.passports[0].passport_id
    assert len(store.history(first.passports[0].passport_id)) == 2
    assert store.get(first.run_id).metrics.persistence_seconds > 0
    changed = first.model_copy(deep=True)
    changed.limitations.append("cannot replace history")
    with pytest.raises(DocumentError, match="overwritten"):
        store.save(changed)
    p.content.blocks[0].normalized_text += "changed"
    with pytest.raises(DocumentError) as error:
        store.get(first.run_id)
    assert error.value.code == "stale_passport"
    assert store.history(first.passports[0].passport_id)


def test_checksum_and_version_rejection(tmp_path):
    _, q, store, intelligence = storage(tmp_path)
    result = store.run(q)
    with intelligence.connection() as db:
        row = db.execute("SELECT body FROM evidence_runs WHERE id=?", (result.run_id,)).fetchone()
        payload = json.loads(row[0])
        payload["schema_version"] = "99.0.0"
        body = json.dumps(payload)
        db.execute(
            "UPDATE evidence_runs SET body=?,checksum=? WHERE id=?",
            (body, sha256(body.encode()).hexdigest(), result.run_id),
        )
    with pytest.raises(DocumentError) as error:
        store.get(result.run_id)
    assert error.value.code == "invalid_evidence_run"


def register(documents, parsed):
    lines = [""] * max(b.source.location.line_end for b in parsed.content.blocks)
    for block in parsed.content.blocks:
        parts = block.original_text.splitlines()
        start = block.source.location.line_start - 1
        lines[start : start + len(parts)] = parts
    raw = "\n".join(lines) + (
        "\n" if parsed.content.blocks[-1].original_text.endswith("\n") else ""
    )
    assert sha256(raw.encode()).hexdigest() == parsed.content.fingerprint
    stored = documents.ingest(raw.encode(), "fixture.md").document
    assert stored.content == parsed.content


def test_api_all_reads_filters_overlay_and_body_guard(tmp_path):
    def forbidden(**kwargs):
        raise AssertionError("No provider")

    config = Settings(
        _env_file=None,
        gemini_api_key="",
        app_env="test",
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "ai",
    )
    client = TestClient(create_app(config, ai_client_factory=forbidden))
    p, q, c = build("mandatory_boolean")
    documents = DocumentRepository(config.document_storage_root)
    register(documents, p)
    intelligence = IntelligenceStore(config.intelligence_storage_root, config.intelligence_limits)
    for v in c["verifications"]:
        VerificationStore(intelligence, documents).save(v)
    graph = GraphStore(intelligence, documents).save(build_graph(p.content, mode="synthetic"))
    q.graph_id = graph.graph_id
    response = client.post("/api/v1/evidence-verifications", json=q.model_dump(mode="json"))
    assert response.status_code == 201
    payload = response.json()
    run_root = "/api/v1/evidence-verifications/" + payload["run_id"]
    passport_root = "/api/v1/evidence-passports/" + payload["passports"][0]["passport_id"]
    for path in [
        "/api/v1/evidence-verifications",
        run_root,
        run_root + "/findings",
        run_root + "/coverage",
        run_root + "/metrics",
        passport_root,
        passport_root + "/checks",
        passport_root + "/alternatives",
        passport_root + "/history",
        passport_root + "/export",
        "/api/v1/graphs/" + graph.graph_id + "/evidence-passports",
    ]:
        assert client.get(path).status_code == 200, path
    assert client.get(run_root + "/findings?severity=low").json() == []
    assert client.get(run_root + "/findings?category=contradiction&severity=high").json()
    assert client.get(run_root + "/findings?status=verification_incomplete").json() == []
    assert client.get("/api/v1/evidence-passports/bad").status_code == 404
    assert (
        client.post("/api/v1/evidence-verifications", content=b"x" * 2_000_001).status_code == 413
    )
    assert client.get(passport_root).json()["related_graph_nodes"]


def test_existing_analysis_intake_does_not_invent_claim_decomposition(tmp_path):
    from datetime import UTC, datetime

    p, q, _ = build("missing_semantic_inference")
    analysis = AnalysisResult(
        analysis_id="analysis_" + "1" * 32,
        request=AnalysisRequest(document_id=p.content.document_id, mode="fixture"),
        status="completed",
        document_fingerprint=p.content.fingerprint,
        parser_version=p.content.parser_version,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        findings=[q.candidates[0].finding],
        coverage=AnalysisCoverage(total_source_blocks=len(p.content.blocks)),
    )
    q.candidates = []
    q.provenance = "existing_analysis"
    q.analysis_id = analysis.analysis_id
    result = run(q, p.content, analysis=analysis)
    assert len(result.passports[0].claims) == 1
    assert result.passports[0].claims[0].text == analysis.findings[0].explanation
    assert result.passports[0].analysis_id == analysis.analysis_id


@pytest.mark.parametrize(
    "command",
    [
        "passport",
        "unsupported",
        "clarifications",
        "mathematical",
        "behavioral",
        "disagreements",
        "export",
    ],
)
def test_cli_export_inspection(tmp_path, command):
    p, q, c = build("mandatory_boolean")
    path = tmp_path / "run.json"
    path.write_text(run(q, p.content, **c).model_dump_json(), encoding="utf-8")
    assert cli(["evidence", command, str(path), "--output", str(tmp_path / "out.json")]) == 0


def test_cli_demo_run_live_preparation_and_env_guard(tmp_path):
    output = tmp_path / "demo.json"
    assert cli(["evidence", "demo", "mandatory_boolean", "--output", str(output)]) == 0
    assert cli(["evidence", "demo", "mandatory_boolean", "--output", str(output)]) == 2
    assert cli(["evidence", "demo", "mandatory_boolean", "--output", str(tmp_path / ".env")]) == 2
    p, q, _ = build("missing_semantic_inference")
    source = tmp_path / "parsed.json"
    source.write_text(p.model_dump_json(), encoding="utf-8")
    request = tmp_path / "request.json"
    q.mode, q.provenance, q.author = "live", "human_authored", "test"
    request.write_text(q.model_dump_json(), encoding="utf-8")
    assert (
        cli(
            [
                "evidence",
                "prepare-live",
                str(source),
                "--request",
                str(request),
                "--output",
                str(tmp_path / "prepared.json"),
            ]
        )
        == 0
    )
    assert (
        cli(
            [
                "evidence",
                "run",
                str(source),
                "--request",
                str(request),
                "--output",
                str(tmp_path / "blocked.json"),
            ]
        )
        == 2
    )


def test_bounded_payloads_and_synthetic_provenance():
    _, q, _ = build("mandatory_boolean")
    data = q.model_dump(mode="json")
    data["mode"] = "offline"
    with pytest.raises(ValidationError):
        EvidenceVerificationRequest.model_validate(data)
    data = q.model_dump(mode="json")
    data["simulation_ids"] = ["../../etc"]
    with pytest.raises(ValidationError):
        EvidenceVerificationRequest.model_validate(data)
    data = q.model_dump(mode="json")
    data["candidates"] *= 201
    with pytest.raises(ValidationError):
        EvidenceVerificationRequest.model_validate(data)


def test_no_candidates_official_style_has_no_passports():
    parsed = parse_document(b"# No validated semantic findings\n", "synthetic.md")
    q = EvidenceVerificationRequest(
        document_id=parsed.content.document_id, document_fingerprint=parsed.content.fingerprint
    )
    result = run(q, parsed.content)
    assert result.status == "insufficient_information" and not result.passports
    assert result.coverage.total_candidates == 0
