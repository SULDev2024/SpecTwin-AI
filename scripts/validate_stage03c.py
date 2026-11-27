"""Controlled three-attempt Stage 3C pilot. Default prepares offline; --live is single-use."""

import argparse
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.config import Settings  # noqa: E402
from app.document_processing.cli import atomic_json  # noqa: E402
from app.document_processing.evidence import validate_reference  # noqa: E402
from app.evidence_verification.engine import run as evidence_run  # noqa: E402
from app.knowledge_graph.construction import build_graph  # noqa: E402
from app.schemas.evidence import EvidenceVerificationRequest  # noqa: E402
from app.schemas.intelligence import AnalysisRequest  # noqa: E402
from app.schemas.investigations import InvestigationRequest  # noqa: E402
from app.services.analysis_cli import ParsedArtifactRepository  # noqa: E402
from app.services.compact_prompts import TASKS  # noqa: E402
from app.services.gemini import GeminiService  # noqa: E402
from app.services.pilot_integration import PilotInvestigationReuse  # noqa: E402
from app.services.pilot_intelligence import (  # noqa: E402
    PHASES,
    PilotContext,
    PilotGeminiService,
    PilotIntelligenceService,
    PilotStore,
    phase_valid,
    pilot_preflight,
)
from app.storage.evidence import EvidenceStore  # noqa: E402
from app.storage.graphs import GraphStore  # noqa: E402
from app.storage.verifications import VerificationStore  # noqa: E402
from app.verification.formalization import formalize  # noqa: E402
from google import genai  # noqa: E402

OUT = ROOT / "docs/artifacts/stage-03c"
LEDGER = ROOT / "data/intelligence/stage03c-validation"
SHA = "8c2b35d617f1629bef0871ec058658b51b2dc093b75eadb3cb59487f4e7da6b5"


def save(name, value):
    path = OUT / name
    if path.exists():
        raise ValueError("Prior Stage 3C artifact cannot be overwritten")
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    atomic_json(path, json.dumps(value, ensure_ascii=False, indent=2))


def code_identity():
    paths = [
        *sorted((ROOT / "backend/app").rglob("*.py")),
        *sorted((ROOT / "backend/tests").glob("*.py")),
        ROOT / "scripts/validate_stage03c.py",
        ROOT / "backend/requirements.txt",
    ]
    return hashlib.sha256(
        "".join(hashlib.sha256(p.read_bytes()).hexdigest() for p in paths).encode()
    ).hexdigest()


def preservation():
    baseline = json.loads((ROOT / "tmp/stage03c-preservation.json").read_bytes())
    assert all(
        hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == h for p, h in baseline.items()
    )
    assert hashlib.sha256((ROOT / "data/samples/requirements.md").read_bytes()).hexdigest() == SHA
    return len(baseline)


def live_metrics(store):
    with store.connection() as db:
        rows = db.execute(
            "SELECT metrics FROM usage WHERE provenance='live' ORDER BY at"
        ).fetchall()
    return [
        json.loads(r[0]) if r[0] else dict(status="running_or_abandoned", total_tokens=None)
        for r in rows
    ]


def usage(store):
    rows = live_metrics(store)
    return dict(
        api_version="v1beta",
        actual_provider_attempts=len(list(LEDGER.glob("attempt-*.claim"))),
        persisted_live_admissions=len(rows),
        requests=rows,
        reported_token_subtotals={
            f: sum(m[f] for m in rows if m.get(f) is not None)
            if any(m.get(f) is not None for m in rows)
            else None
            for f in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens")
        },
        token_usage_complete=all(m.get("total_tokens") is not None for m in rows),
        warning="Unknown token metadata does not mean zero token consumption.",
    )


def offline_documents():
    documents = ParsedArtifactRepository(ROOT / "docs/artifacts/official-sample.parsed.json")
    assert documents.document.content.fingerprint == SHA
    return documents


def prepare(documents, settings):
    preservation()
    assert datetime.now(UTC).date().isoformat() < "2026-12-01", (
        "Exclusive model routing cutoff reached"
    )
    report = pilot_preflight(documents.document.content, settings)
    secret = settings.gemini_api_key.get_secret_value()
    if not secret or any(char.isspace() for char in secret):
        report["blockers"].append("Credential configuration unusable; no provider request allowed.")
    report.update(
        code_identity=code_identity(),
        sample_sha256_verified=True,
        sdk_version=genai.__version__,
        credential_configured=bool(settings.gemini_api_key.get_secret_value()),
        provider_attempts=0,
        model="gemini-2.5-flash",
        api_version="v1beta",
    )
    save("pilot-source-manifest.json", report["pilot_manifest"])
    save("preflight.json", report)
    print(
        json.dumps(
            dict(
                preflight="blocked" if report["blockers"] else "passed",
                selected_blocks=report["pilot_manifest"]["included_block_count"],
                planned_requests=report["planned_request_count"],
                actual_provider_attempts=0,
            )
        ),
        flush=True,
    )
    return report


def execute(documents, settings, store):
    document = documents.document.content
    active_phase = "extraction"

    @contextmanager
    def guarded_client(**kwargs):
        assert kwargs["http_options"].api_version == "v1beta"
        assert kwargs["http_options"].retry_options.attempts == 1
        assert kwargs["http_options"].timeout == settings.intelligence_limits.timeout_seconds * 1000
        with genai.Client(**kwargs) as client:

            def generate(**arguments):
                assert arguments["model"] == "gemini-2.5-flash"
                assert arguments["contents"].startswith(TASKS[active_phase])
                claims = list(LEDGER.glob("attempt-*.claim"))
                if len(claims) >= 3:
                    raise RuntimeError("Stage 3C persistent provider-attempt cap reached")
                claim = LEDGER / f"attempt-{len(claims) + 1}.claim"
                with claim.open("x", encoding="utf-8") as stream:
                    stream.write(
                        json.dumps(
                            dict(
                                phase=active_phase,
                                at=datetime.now(UTC).isoformat(),
                                model="gemini-2.5-flash",
                                api_version="v1beta",
                            )
                        )
                    )
                    stream.flush()
                    os.fsync(stream.fileno())
                return client.models.generate_content(**arguments)

            yield SimpleNamespace(models=SimpleNamespace(generate_content=generate))

    provider = PilotGeminiService(settings, store, client_factory=guarded_client)
    request = AnalysisRequest(
        document_id=document.document_id,
        transport_profile="compact",
        mode="live",
        authorize_live=True,
        max_requests=1,
    )
    result = None
    completed = []
    for number, phase in enumerate(PHASES, 1):
        active_phase = provider.phase = phase
        if result:
            adapter = PilotIntelligenceService(documents, store, provider)
            adapter.context = PilotContext(document)
            report = pilot_preflight(
                document,
                settings,
                adapter._inventory(result),
                completed=completed,
                prior_attempts=len(live_metrics(store)),
            )
            save(f"preflight-before-{phase}.json", report)
            if report["blockers"]:
                save(
                    "stop.json",
                    dict(
                        phase=phase,
                        reason="actual_inventory_preflight_blocked",
                        details=report["blockers"],
                        further_live_calls_authorized=False,
                    ),
                )
                break
        request = request.model_copy(
            update=dict(max_requests=number, resume_id=result.analysis_id if result else None)
        )
        result = PilotIntelligenceService(documents, store, provider, phase=phase).run(request)
        save(f"attempt-{number}-{phase}.json", result)
        accepted = (
            len(result.requirements)
            if phase == "extraction"
            else len(result.assessments)
            if phase == "individual"
            else len([f for f in result.findings if "global" in f.provenance])
        )
        save(
            f"validation-{phase}.json",
            dict(
                phase=phase,
                valid=phase_valid(result, phase),
                accepted_count=accepted,
                rejected_count=sum(r.stage == phase for r in result.rejected),
            ),
        )
        print(
            json.dumps(
                dict(
                    phase=phase,
                    valid=phase_valid(result, phase),
                    requirements=len(result.requirements),
                    assessments=len(result.assessments),
                    findings=len(result.findings),
                    provider_attempts=len(list(LEDGER.glob("attempt-*.claim"))),
                )
            ),
            flush=True,
        )
        if not phase_valid(result, phase):
            save(
                "stop.json",
                dict(
                    phase=phase,
                    reason="invalid_or_failed_phase",
                    further_live_calls_authorized=False,
                    unspent_attempts_are_not_retry_authorization=True,
                ),
            )
            break
        completed.append(phase)
    if result is None:
        raise RuntimeError("No pilot result")
    save("analysis-result.json", result)
    save("usage-metrics.json", usage(store))
    evidence = []
    for kind, items in (("requirement", result.requirements), ("finding", result.findings)):
        for item in items:
            for citation in item.evidence:
                validate_reference(document, citation.reference)
                evidence.append(
                    dict(
                        kind=kind,
                        source_id=citation.reference.source_id,
                        valid=True,
                        semantic_support="not_independently_verified",
                    )
                )
    save(
        "evidence-validation.json",
        dict(
            checked_references=len(evidence),
            checks=evidence,
            source_validation_is_not_semantic_proof=True,
        ),
    )
    if "extraction" in completed:
        save("semantic-requirements.json", [r.model_dump(mode="json") for r in result.requirements])
    if "individual" in completed:
        save("individual-assessments.json", [a.model_dump(mode="json") for a in result.assessments])
    if "global" in completed:
        save(
            "consistency-findings.json",
            [f.model_dump(mode="json") for f in result.findings if "global" in f.provenance],
        )
    replay_provider = PilotGeminiService(
        settings,
        store,
        client_factory=lambda **_: (_ for _ in ()).throw(
            AssertionError("No SDK initialization allowed during cache replay")
        ),
    )
    before = usage(store)["actual_provider_attempts"]
    replay = PilotIntelligenceService(documents, store, replay_provider).run(
        request.model_copy(
            update=dict(mode="cache_only", authorize_live=False, resume_id=None, max_requests=3)
        )
    )
    save("cache-only-result.json", replay)
    save(
        "cache-replay-validation.json",
        dict(
            cache_hits=replay.metrics.cache_hits,
            completed_live_phases=completed,
            replay_completed_phases=[p for p in PHASES if phase_valid(replay, p)],
            nonempty_requirement_identity_preserved=bool(result.requirements)
            and result.requirements == replay.requirements,
            requirements_equal=result.requirements == replay.requirements,
            assessments_equal=result.assessments == replay.assessments,
            findings_equal=result.findings == replay.findings,
            sdk_initializations=0,
            additional_provider_attempts=usage(store)["actual_provider_attempts"] - before,
            complete_pilot_cache_reuse=len(completed) == 3
            and replay.metrics.cache_hits == 3
            and result.requirements == replay.requirements
            and result.assessments == replay.assessments
            and result.findings == replay.findings,
        ),
    )
    downstream(documents, store, result, settings)
    save(
        "acceptance.json",
        dict(
            successful_pilot=len(completed) == 3
            and replay.metrics.cache_hits == 3
            and result.requirements == replay.requirements
            and result.assessments == replay.assessments
            and result.findings == replay.findings,
            completed_phases=completed,
            full_document_analysis_completed=False,
            stage3b_resolved=False,
            actual_provider_attempts=usage(store)["actual_provider_attempts"],
        ),
    )
    preservation()


def downstream(documents, store, result, settings):
    document = documents.document.content

    def forbidden(**_):
        raise AssertionError("Downstream SDK disabled")

    if not result.requirements:
        for name in (
            "investigation-validation.json",
            "semantic-graph-validation.json",
            "formal-verification-validation.json",
            "simulation-validation.json",
        ):
            save(
                name,
                dict(
                    status="not_run",
                    reason="No validated pilot extraction available",
                    additional_provider_attempts=0,
                ),
            )
        save("evidence-passports.json", dict(count=0, passports=[], reason="No accepted findings"))
        return
    provider = GeminiService(settings, store, client_factory=forbidden)
    investigation = PilotInvestigationReuse(documents, store, provider, result).run(
        InvestigationRequest(document_id=document.document_id, mode="cache_only", max_requests=0)
    )
    save(
        "investigation-validation.json",
        dict(
            method="persisted_validated_pilot_phase_import",
            native_role_scoped_prompt_cache_compatibility=False,
            additional_provider_attempts=0,
            limitation=(
                "Native review_scopes cache keys differ; "
                "original validated responses imported explicitly."
            ),
            result=investigation.model_dump(mode="json"),
        ),
    )
    graph = GraphStore(store, documents).save(
        build_graph(document, mode="validated_analysis", analysis=result)
    )
    save("pilot-semantic.graph.json", graph)
    save(
        "semantic-graph-validation.json",
        dict(
            graph_id=graph.graph_id,
            nodes=len(graph.nodes),
            edges=len(graph.edges),
            original_document_only_nodes=167,
            original_document_only_edges=298,
            partial_document=True,
            analysis_id=result.analysis_id,
            additional_provider_attempts=0,
        ),
    )
    formal = formalize(document)
    formal.analysis_id, formal.graph_id = result.analysis_id, graph.graph_id
    verification = VerificationStore(store, documents).run(formal)
    save("formal-verification-validation.json", verification)
    save(
        "simulation-validation.json",
        dict(
            status="not_run",
            reason=(
                "No executable structured rules/scenario available; "
                "semantic extraction is not formalization."
            ),
            formal_verification_id=verification.verification_id,
            simulation_count=0,
            additional_provider_attempts=0,
        ),
    )
    if result.findings:
        request = EvidenceVerificationRequest(
            document_id=document.document_id,
            document_fingerprint=document.fingerprint,
            analysis_id=result.analysis_id,
            graph_id=graph.graph_id,
            verification_ids=[verification.verification_id],
            mode="offline",
        )
        passports = evidence_run(
            request,
            document,
            analysis=result,
            graph=graph,
            verifications=[verification],
            persist=EvidenceStore(store, documents).save,
        )
        save("evidence-passports.json", passports)
    else:
        save("evidence-passports.json", dict(count=0, passports=[], reason="No accepted findings"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    documents = offline_documents()
    settings = Settings()
    settings = settings.model_copy(
        update=dict(
            intelligence_storage_root=LEDGER,
            compact_limits=settings.compact_limits.model_copy(update={"live_enabled": args.live}),
        )
    )
    if not args.live:
        report = prepare(documents, settings)
        return int(bool(report["blockers"]))
    preservation()
    preflight = json.loads((OUT / "preflight.json").read_bytes())
    checks = json.loads((OUT / "offline-checks.json").read_bytes())
    assert (
        not preflight["blockers"]
        and preflight["code_identity"] == code_identity() == checks["code_identity"]
    )
    assert checks["tests_passed"] and checks["ruff_passed"] and checks["dependencies_passed"]
    assert datetime.now(UTC).date().isoformat() < "2026-12-01"
    assert preflight["pilot_manifest"] == PilotContext(documents.document.content).manifest
    store = PilotStore(LEDGER, settings.intelligence_limits)
    assert not live_metrics(store) and not list(LEDGER.glob("attempt-*.claim"))
    descriptor = os.open(LEDGER / "live-invocation.lock", os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    os.close(descriptor)
    execute(documents, settings, store)
    print(
        json.dumps(
            dict(
                status="stopped_at_stage03c_boundary",
                actual_provider_attempts=usage(store)["actual_provider_attempts"],
            )
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
