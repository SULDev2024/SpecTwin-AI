"""Offline, immutable recovery forks of exact website checkpoints and source mappings."""

import hashlib
import json
import re
import shutil
import sqlite3
import uuid

from app.document_processing.common import DocumentError
from app.integration.live_execution import PHASES, LiveCheckpoint, LiveExecutionService
from app.schemas.compact import CompactExtraction
from app.schemas.intelligence import AnalysisResult
from app.schemas.references import ReferenceMap
from app.services.compact_context import CompactContext
from app.services.investigation_challenger import validate_requirement
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore, canonical_hash
from app.storage.reports import ReportStore


def namespace(root, identity):
    if not re.fullmatch(r"job_[a-f0-9]{32}", identity):
        raise DocumentError("job_not_found", "Invalid recovery job.", 404)
    suffix = "web_" + identity[4:20]
    output = root / "docs/artifacts/stage-13b" / suffix
    store = root / "data/intelligence/stage13b-workspace" / suffix
    for p in (output, store):
        ReportStore(p)._safe(p)
    return output, store


def load_checkpoint(store):
    path = store / "intelligence.sqlite3"
    ReportStore(store)._safe(path)
    try:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute(
                "SELECT body,checksum FROM live_checkpoints ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if not row or canonical_hash(json.loads(row[0])) != row[1]:
            raise ValueError("checksum")
        return LiveCheckpoint.model_validate_json(row[0])
    except (sqlite3.Error, ValueError) as exc:
        raise DocumentError(
            "recovery_checkpoint_unavailable", "Validated checkpoint unavailable.", 409
        ) from exc


def extraction_candidate(state, store, *, secrets=()):
    """Only retained, complete, checksummed answer text with its exact request map is eligible."""
    metrics = [m for m in state.analysis.metrics.requests if m.stage == "compact_extraction"]
    if not metrics:
        return None
    metric = metrics[-1]
    for receipt in reversed(state.diagnostics):
        identity = receipt.get("record_id", "")
        if not re.fullmatch(r"diagnostic_[a-f0-9]{32}", identity):
            continue
        path = ReportStore(store)._safe(store / "restricted-responses" / (identity + ".json"))
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != receipt.get("sha256"):
            raise DocumentError(
                "recovery_diagnostic_corrupt", "Retained response checksum differs.", 409
            )
        data = json.loads(raw)
        if (
            data.get("kind") != "candidate_before_application_validation"
            or data.get("application_request_id") != metric.request_id
        ):
            continue
        try:
            mapping = ReferenceMap.model_validate(data["mapping"])
        except ValueError as exc:
            # Diagnostics redact credential-like text even inside public source quotations.
            # Reconcile only the exact redaction of the independently checksummed request map.
            from app.storage.provider_diagnostics import SENSITIVE

            stored = state.analysis.context_manifest.get("reference_request_maps", {}).get(
                metric.cache_key
            )
            if stored is None:
                raise DocumentError(
                    "recovery_mapping_mismatch", "Exact request map unavailable.", 409
                ) from exc
            mapping = ReferenceMap.model_validate(stored)
            expected_mapping = mapping.model_dump(mode="json", exclude={"tracking"})
            rendered = json.dumps(expected_mapping, ensure_ascii=False, separators=(",", ":"))
            for secret in secrets:
                if secret:
                    rendered = rendered.replace(secret, "[REDACTED]")
            rendered = SENSITIVE.sub("[REDACTED]", rendered)
            if json.loads(rendered) != {
                k: v for k, v in data["mapping"].items() if k != "tracking"
            }:
                raise DocumentError(
                    "recovery_mapping_mismatch", "Redacted map differs from exact request.", 409
                ) from exc
        if (
            mapping.request_key != metric.cache_key
            or mapping.document_id != state.analysis.request.document_id
            or mapping.document_fingerprint != state.analysis.document_fingerprint
            or mapping.parser_version != state.analysis.parser_version
            or data.get("stage") != "compact_extraction"
            or not re.fullmatch(r"gemini-2\.5-flash(?:-\d{3})?", data.get("model") or "")
        ):
            raise DocumentError(
                "recovery_mapping_mismatch", "Retained request context differs.", 409
            )
        candidates = data.get("candidates", [])
        if (
            metric.http_status != 200
            or metric.finish_reasons != ["STOP"]
            or len(candidates) != 1
            or candidates[0].get("finish_reason") != "STOP"
            or candidates[0].get("text_qualification") != "exact_provider_non_thought_text_parts"
        ):
            return None
        try:
            return CompactExtraction.model_validate_json(candidates[0]["text"], strict=True)
        except (ValueError, TypeError):
            return None
    return None


def prepare(root, source_job, new_identity, settings):
    """Validate retained records, then publish a fresh fork. Never construct an SDK client."""
    source_output, source_store = namespace(root, source_job["job_id"])
    state = load_checkpoint(source_store)
    ReportStore(source_output)._safe(source_output / "source-artifacts")
    repository = DocumentRepository(source_output / "source-artifacts", settings.document_limits)
    parsed = repository.get(source_job["document_id"])
    document = parsed.content
    # A worker may save a successful batch before the enclosing phase checkpoint.
    with sqlite3.connect(
        (source_store / "intelligence.sqlite3").as_uri() + "?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT body FROM runs WHERE id=?", (state.analysis.analysis_id,)
        ).fetchone()
        recorded_attempts = db.execute(
            "SELECT count(*) FROM usage WHERE provenance='live'"
        ).fetchone()[0]
    if row:
        latest = AnalysisResult.model_validate_json(row[0])
        if (
            latest.analysis_id != state.analysis.analysis_id
            or latest.request.document_id != document.document_id
            or latest.document_fingerprint != state.analysis.document_fingerprint
            or latest.parser_version != state.analysis.parser_version
            or latest.metrics.requests[: len(state.analysis.metrics.requests)]
            != state.analysis.metrics.requests
        ):
            raise DocumentError(
                "recovery_analysis_mismatch", "Persisted batch history differs.", 409
            )
        state.analysis = latest
    if recorded_attempts != sum(m.provenance == "live" for m in state.analysis.metrics.requests):
        raise DocumentError(
            "recovery_usage_receipt_incomplete",
            "An attempted request has no complete checkpoint receipt; manual review required.",
            409,
        )
    if (
        state.analysis.document_fingerprint != document.fingerprint
        or state.analysis.parser_version != document.parser_version
        or state.analysis.request.document_id != document.document_id
    ):
        raise DocumentError("recovery_source_mismatch", "Recovery source/version differs.", 409)
    original = next((repository.root / document.document_id).glob("original.*"), None)
    if (
        not original
        or original.is_symlink()
        or hashlib.sha256(original.read_bytes()).hexdigest() != document.fingerprint
    ):
        raise DocumentError("recovery_source_mismatch", "Original source bytes differ.", 409)
    if all(state.phase_status.get(p) == "completed" for p in PHASES):
        raise DocumentError(
            "semantic_phases_complete", "No incomplete semantic phase to resume.", 409
        )
    accepted, quarantine = [], list(state.recovery.get("quarantine", []))
    for requirement in state.analysis.requirements:
        try:
            validate_requirement(document, requirement)
            accepted.append(requirement)
        except (ValueError, DocumentError):
            quarantine.append(
                dict(
                    stage="extraction",
                    kind="stored_requirement",
                    reason="offline_grounding_revalidation_failed",
                    payload=requirement.model_dump(mode="json"),
                )
            )
    quarantine.extend(r.model_dump(mode="json") for r in state.analysis.rejected)
    accepted_ids = {r.requirement_id for r in accepted}
    valid_assessments, seen_assessments = [], set()
    criteria = list(settings.intelligence_limits.quality_criteria)
    for assessment in state.analysis.assessments:
        if (
            assessment.requirement_id in accepted_ids
            and assessment.requirement_id not in seen_assessments
            and [c.criterion for c in assessment.criteria] == criteria
        ):
            valid_assessments.append(assessment)
            seen_assessments.add(assessment.requirement_id)
        else:
            quarantine.append(
                dict(
                    stage="individual",
                    kind="assessment",
                    reason="offline_assessment_revalidation_failed",
                    payload=assessment.model_dump(mode="json"),
                )
            )
    individual_targets = accepted_ids - seen_assessments
    for rejected in state.analysis.rejected:
        if rejected.stage == "individual" and rejected.kind == "finding":
            payload = rejected.payload if isinstance(rejected.payload, dict) else {}
            aliases = payload.get("requirement_ids", [])
            for stored in state.analysis.context_manifest.get(
                "reference_request_maps", {}
            ).values():
                if stored.get("stage") == "compact_individual":
                    mapping = ReferenceMap.model_validate(stored)
                    individual_targets.update(
                        r.canonical_id
                        for r in mapping.requirements
                        if r.alias in aliases and r.canonical_id in accepted_ids
                    )
    context = CompactContext(document)
    aliases = {ref.source_id: alias for alias, ref in context.references.items()}
    expected = {s["id"] for s in context.sources}
    descriptive = set(state.recovery.get("validated_descriptive_source_ids", []))
    candidate = extraction_candidate(
        state, source_store, secrets=(settings.gemini_api_key.get_secret_value(),)
    )
    if candidate:
        descriptive |= set(candidate.descriptive_source_ids) & expected
        for unknown in set(candidate.descriptive_source_ids) - expected:
            quarantine.append(
                dict(
                    stage="extraction",
                    kind="source_id",
                    reason="unknown_descriptive_source",
                    payload=unknown,
                )
            )
    covered = {aliases[e.reference.source_id] for r in accepted for e in r.evidence}
    missing = sorted(expected - covered - descriptive)
    blockers = []
    if state.phase_status.get("extraction") != "completed" and not missing:
        blockers.append("extraction_rejection_requires_manual_review_no_unresolved_known_sources")
    if (
        state.phase_status.get("individual") == "partial"
        and not individual_targets
        and any(r.stage == "individual" for r in state.analysis.rejected)
    ):
        blockers.append("individual_rejection_requires_manual_review")
    if state.phase_status.get("extraction") == "completed":
        # Reuse completed extraction only with retained complete source classification.
        if missing or len(accepted) != len(state.analysis.requirements):
            raise DocumentError(
                "recovery_completed_phase_invalid",
                "Completed extraction failed offline revalidation.",
                409,
            )
        missing = []
    output, target_store = namespace(root, new_identity)
    if output.exists() or target_store.exists():
        raise DocumentError(
            "recovery_namespace_exists", "A fresh recovery namespace is required.", 409
        )
    output.mkdir(parents=True)
    target_store.mkdir(parents=True)
    target_document = output / "source-artifacts" / document.document_id
    target_document.mkdir(parents=True)
    for path in (original, repository.root / document.document_id / "parsed.json"):
        ReportStore(source_output)._safe(path)
        shutil.copyfile(path, target_document / path.name)
    with sqlite3.connect(
        (source_store / "intelligence.sqlite3").as_uri() + "?mode=ro", uri=True
    ) as source:
        with sqlite3.connect(target_store / "intelligence.sqlite3") as target:
            source.backup(target)
    # Exact restricted diagnostics remain local, checksummed and separate from public responses.
    if (source_store / "restricted-responses").exists():
        diagnostic_target = target_store / "restricted-responses"
        diagnostic_target.mkdir()
        for path in (source_store / "restricted-responses").glob("diagnostic_*.json"):
            ReportStore(source_store)._safe(path)
            if not path.is_file():
                raise DocumentError("unsafe_diagnostic_path", "Invalid diagnostic file.", 409)
            shutil.copyfile(path, diagnostic_target / path.name)
    service = LiveExecutionService(
        DocumentRepository(output / "source-artifacts", settings.document_limits),
        IntelligenceStore(target_store, settings.intelligence_limits),
        settings,
        output,
        client_factory=lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("Offline recovery cannot invoke Gemini")
        ),
    )
    previous_identity = state.identity
    state.execution_id = "execution_" + uuid.uuid4().hex
    state.analysis = state.analysis.model_copy(deep=True)
    state.analysis.analysis_id = "analysis_" + uuid.uuid4().hex
    state.analysis.requirements = accepted
    state.analysis.assessments = valid_assessments
    state.analysis.rejected = []
    state.identity = service.identity(document)
    state.errors = []
    state.recovery = dict(
        parent_job_id=source_job["job_id"],
        original_identity=previous_identity,
        extraction_target_source_ids=missing,
        individual_target_requirement_ids=sorted(individual_targets),
        validated_descriptive_source_ids=sorted(descriptive),
        quarantine=quarantine,
        accepted_requirements=len(accepted),
        historical_attempts=sum(m.provenance == "live" for m in state.analysis.metrics.requests),
        historical_tokens=sum(m.total_tokens or 0 for m in state.analysis.metrics.requests),
        policy="exact_source_revalidation_then_targeted_recovery_no_automatic_inference",
    )
    service.intelligence.save(state.analysis)
    service.checkpoints.save(state)
    (output / "quarantine.json").write_text(
        json.dumps(quarantine, ensure_ascii=True, indent=2), encoding="utf-8"
    )
    summary = dict(
        accepted_requirements=len(accepted),
        unresolved_source_ids=missing,
        preserved_phases=[p for p in PHASES if state.phase_status.get(p) == "completed"],
        pending_phases=[p for p in PHASES if state.phase_status.get(p) != "completed"],
        quarantine_count=len(quarantine),
        blockers=blockers,
        actual_new_provider_attempts=0,
        historical_attempts=state.recovery["historical_attempts"],
        historical_tokens=state.recovery["historical_tokens"],
    )
    return state, summary
