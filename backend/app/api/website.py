"""Asynchronous website adapter for the existing bounded submission coordinator."""

import hashlib
import json
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlsplit

from app.document_processing.common import DocumentError
from app.schemas.intelligence import StrictModel
from app.submission import execute
from fastapi import APIRouter, Request
from pydantic import Field, StrictBool

ROOT = Path(__file__).resolve().parents[3]
TERMINAL = {"completed", "partial", "failed", "cancelled", "interrupted", "prepared"}


class WebsiteStart(StrictModel):
    model: Literal["gemini-2.5-flash", "gemini-4-hydrogen"] = "gemini-2.5-flash"
    document_id: str = Field(pattern=r"^doc_[a-f0-9]{32}$")
    authorize_live: StrictBool = False
    max_requests: int = Field(ge=1, le=30)
    submission_key: str = Field(pattern=r"^[a-f0-9]{32}$")


class WebsiteResume(StrictModel):
    authorize_live: StrictBool = False
    max_requests: int = Field(ge=1, le=30)


class WebsiteJobs:
    def __init__(self, settings, documents, client_factory=None):
        self.settings, self.documents, self.client_factory = settings, documents, client_factory
        self.root = settings.intelligence_storage_root / "website-jobs"
        self.lock = threading.RLock()
        self.threads = {}

    def connection(self):
        from app.storage.reports import ReportStore

        ReportStore(self.root)._safe(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        path = ReportStore(self.root)._safe(self.root / "jobs.sqlite3")
        db = sqlite3.connect(path, timeout=10)
        db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, token TEXT UNIQUE, body TEXT)"
        )
        return db

    def save(self, job):
        with self.connection() as db:
            db.execute("UPDATE jobs SET body=? WHERE id=?", (json.dumps(job), job["job_id"]))

    def get(self, identity):
        if not re.fullmatch(r"job_[a-f0-9]{32}", identity):
            raise DocumentError("job_not_found", "Analysis job not found.", 404)
        with self.connection() as db:
            row = db.execute("SELECT body FROM jobs WHERE id=?", (identity,)).fetchone()
        if not row:
            raise DocumentError("job_not_found", "Analysis job not found.", 404)
        job = json.loads(row[0])
        # Restart never resumes inference or spends the old authorization.
        if job["status"] not in TERMINAL and identity not in self.threads:
            job.update(
                status="interrupted",
                finished_at=datetime.now(UTC).isoformat(),
                error="server_restarted_no_automatic_retry",
            )
            self.save(job)
        return job

    def start(self, request):
        if not self.settings.website_live_enabled or not request.authorize_live:
            raise DocumentError(
                "website_live_not_authorized", "Live analysis requires explicit authorization.", 403
            )
        if not self.settings.gemini_api_key.get_secret_value():
            raise DocumentError("credentials_missing", "Configure the backend Gemini API key.", 409)
        parsed = self.documents.get(request.document_id)
        with self.lock, self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT body FROM jobs WHERE token=?", (request.submission_key,)
            ).fetchone()
            if row:
                job = json.loads(row[0])
                if (
                    job["document_id"] != request.document_id
                    or job["budget"] != request.max_requests
                    or job.get("model", "gemini-2.5-flash") != request.model
                ):
                    raise DocumentError(
                        "submission_conflict", "Submission key already has different inputs.", 409
                    )
                return self.public(job)
            for row in db.execute("SELECT body FROM jobs"):
                job = json.loads(row[0])
                if job["status"] not in TERMINAL:
                    if job["job_id"] in self.threads:
                        raise DocumentError(
                            "analysis_already_running",
                            "Wait for or cancel the active analysis.",
                            409,
                        )
                    job.update(status="interrupted", error="server_restarted_no_automatic_retry")
                    db.execute(
                        "UPDATE jobs SET body=? WHERE id=?", (json.dumps(job), job["job_id"])
                    )
            identity = "job_" + uuid.uuid4().hex
            job = dict(
                model=request.model,
                job_id=identity,
                document_id=request.document_id,
                status="queued",
                phase="queued",
                completed_phases=[],
                budget=request.max_requests,
                attempts_used=0,
                tokens=None,
                error=None,
                started_at=datetime.now(UTC).isoformat(),
                finished_at=None,
                cancel_requested=False,
                run_id=None,
            )
            # Keep source bytes private; all later work remains in a fresh isolated namespace.
            source_dir = self.root / identity
            source_dir.mkdir()
            source = source_dir / parsed.metadata.original_filename
            if source.name != parsed.metadata.original_filename or source.parent != source_dir:
                raise DocumentError("unsafe_filename", "Invalid source filename.", 422)
            original = next((self.documents.root / request.document_id).glob("original.*"), None)
            if not original and hasattr(self.documents, "catalog"):
                entry = self.documents.catalog.select(request.document_id)
                original = (
                    next(
                        (entry["directory"] / "source-artifacts" / request.document_id).glob(
                            "original.*"
                        ),
                        None,
                    )
                    if entry
                    else None
                )
            if not original or original.is_symlink():
                raise DocumentError(
                    "source_missing", "Original uploaded bytes are unavailable.", 409
                )
            source_bytes = original.read_bytes()
            if hashlib.sha256(source_bytes).hexdigest() != parsed.content.fingerprint:
                raise DocumentError("source_mismatch", "Uploaded source bytes changed.", 409)
            source.write_bytes(source_bytes)
            db.execute(
                "INSERT INTO jobs VALUES (?,?,?)",
                (identity, request.submission_key, json.dumps(job)),
            )
            thread = threading.Thread(target=self.run, args=(identity, source), daemon=True)
            self.threads[identity] = thread
        thread.start()
        return self.public(job)

    def run(self, identity, source):
        job = self.get(identity)
        output = ROOT / "docs/artifacts/stage-13b" / ("web_" + identity[4:20])
        if job.get("official_recovery"):
            return self.run_official(job, output)

        def progress(phase, state):
            with self.lock:
                current = self.get(identity)
                current.update(status="running", phase=phase)
                if state:
                    current["completed_phases"] = [
                        p for p, s in state.phase_status.items() if s == "completed"
                    ]
                    current["attempts_used"] = sum(
                        m.provenance == "live" for m in state.analysis.metrics.requests
                    )
                    totals = [
                        m.total_tokens
                        for m in state.analysis.metrics.requests
                        if m.total_tokens is not None
                    ]
                    current["tokens"] = sum(totals) if totals else None
                    if state.errors:
                        current["error"] = state.errors[-1]["code"]
                    failures = [m for m in state.analysis.metrics.requests if m.status != "success"]
                    if failures:
                        current["error"] = failures[-1].error_category or current["error"]
                self.save(current)

        try:
            receipt = execute(
                SimpleNamespace(
                    mode="live",
                    authorize_live=True,
                    max_live_requests=job["budget"],
                    input=source,
                    output_dir=output,
                ),
                settings=self.settings.model_copy(
                    update={"gemini_model": job.get("model", "gemini-2.5-flash")}
                ),
                client_factory=self.client_factory,
                progress=progress,
                cancelled=lambda: self.get(identity)["cancel_requested"],
                consolidate_analysis=True,
                recovery_execution_id=job.get("recovery_execution_id"),
            )
            with self.lock:
                job = self.get(identity)
                job.update(
                    status="cancelled" if job["cancel_requested"] else receipt["status"],
                    phase="finished",
                    finished_at=datetime.now(UTC).isoformat(),
                    attempts_used=receipt.get(
                        "new_provider_attempts", receipt["actual_provider_attempts"]
                    ),
                    run_id=receipt["artifacts"]["report"][0],
                )
                if (
                    not job["error"]
                    and not job["cancel_requested"]
                    and job["attempts_used"] >= job["budget"]
                    and not all(
                        p in job["completed_phases"] for p in ("extraction", "individual", "global")
                    )
                ):
                    job["error"] = "request_budget_exhausted_partial_results_preserved"
                self.save(job)

        except Exception as exc:
            with self.lock:
                job = self.get(identity)
                job.update(
                    status="failed",
                    finished_at=datetime.now(UTC).isoformat(),
                    error=exc.code if isinstance(exc, DocumentError) else "analysis_failed",
                )
                self.save(job)

    def prepare_official(self):
        from app.integration.official_recovery import prepare

        with self.lock:
            with self.connection() as db:
                previous = [json.loads(r[0]) for r in db.execute("SELECT body FROM jobs")]
            for existing in reversed(previous):
                if existing.get("official_recovery"):
                    if existing["status"] == "prepared":
                        return self.public(existing)
                    if existing["status"] not in TERMINAL or not existing.get("run_id"):
                        raise DocumentError(
                            "official_checkpoint_review_required",
                            "Wait for a published checkpoint; no restart from original.",
                            409,
                        )
                    break
            else:
                existing = None
            parent = existing if existing and existing.get("official_recovery") else None
            bundle, recovery, plan = prepare(self.settings, parent)
            identity = "job_" + uuid.uuid4().hex
            now = datetime.now(UTC).isoformat()
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / (identity + ".json")).write_text(
                json.dumps(dict(recovery=recovery, plan=plan, parent_job=parent)), encoding="utf-8"
            )
            job = dict(
                job_id=identity,
                document_id=bundle.document.content.document_id,
                model="gemini-2.5-flash",
                official_recovery=True,
                parent_job_id=parent["job_id"] if parent else None,
                status="prepared",
                phase="official_recovery_prepared",
                completed_phases=["extraction"],
                budget=0,
                attempts_used=0,
                tokens=None,
                error=None,
                started_at=now,
                finished_at=now,
                cancel_requested=False,
                run_id=parent["run_id"] if parent else None,
                recovery_execution_id="official",
                historical_attempts=0,
                recovery=dict(
                    accepted_requirements=66,
                    accepted_assessments=len(bundle.analysis.assessments),
                    potential_findings=sum(
                        p.decision.status != "rejected_unsupported_claim" for p in bundle.passports
                    ),
                    target_aliases=plan["requests"][0]["requirement_aliases"],
                    unresolved_source_ids=[],
                    preserved_phases=["extraction"],
                    pending_phases=["individual", "global"],
                    quarantine_count=len(bundle.analysis.rejected),
                    blockers=[],
                    required_requests=2,
                    estimated_total_tokens=plan["estimated_total_tokens"],
                    reserved_total_tokens=plan["reserved_total_tokens"],
                ),
            )
            with self.connection() as db:
                db.execute(
                    "INSERT INTO jobs VALUES (?,?,?)", (identity, identity[4:], json.dumps(job))
                )
            return self.public(job)

    def run_official(self, job, output):
        from app.integration.official_recovery import execute

        identity = job["job_id"]
        try:
            job.update(status="running", phase="official_reference_recovery")
            self.save(job)
            prepared = json.loads((self.root / (identity + ".json")).read_text(encoding="utf-8"))
            storage = ROOT / "data/intelligence/stage13b-workspace" / output.name
            receipt, analysis = execute(
                ROOT,
                prepared,
                output,
                storage,
                self.settings,
                self.client_factory,
                cancelled=lambda: self.get(identity)["cancel_requested"],
            )
            job.update(
                status="cancelled" if self.get(identity)["cancel_requested"] else receipt["status"],
                phase="finished",
                attempts_used=receipt["actual_provider_attempts"],
                completed_phases=analysis.completed_steps,
                run_id=receipt["artifacts"]["report"][0],
            )
        except Exception as exc:
            job.update(
                status="failed",
                error=exc.code if isinstance(exc, DocumentError) else "official_recovery_failed",
            )
        job["finished_at"] = datetime.now(UTC).isoformat()
        self.save(job)

    def prepare_recovery(self, identity):
        from app.integration.recovery import prepare

        with self.lock:
            source_job = self.get(identity)
            if source_job.get("official_recovery"):
                raise DocumentError(
                    "official_recovery_prepare_again",
                    "Use Prepare official recovery for a new reviewed plan.",
                    409,
                )
            if source_job.get("model", "gemini-2.5-flash") != "gemini-2.5-flash":
                raise DocumentError(
                    "experimental_model_resume_unavailable",
                    "Hydrogen recovery is unvalidated; original artifacts remain available.",
                    409,
                )
            if source_job["status"] == "prepared":
                return self.public(source_job)
            if source_job["status"] not in TERMINAL:
                raise DocumentError(
                    "analysis_running", "Wait for the current analysis to stop.", 409
                )
            new_identity = "job_" + uuid.uuid4().hex
            state, summary = prepare(ROOT, source_job, new_identity, self.settings)
            now = datetime.now(UTC).isoformat()
            job = dict(
                job_id=new_identity,
                document_id=source_job["document_id"],
                parent_job_id=identity,
                status="prepared",
                phase="offline_recovery_prepared",
                completed_phases=summary["preserved_phases"],
                budget=0,
                attempts_used=0,
                tokens=None,
                error=None,
                started_at=now,
                finished_at=now,
                cancel_requested=False,
                run_id=source_job.get("run_id"),
                recovery_execution_id=state.execution_id,
                recovery=summary,
                historical_attempts=summary["historical_attempts"],
                historical_tokens=summary["historical_tokens"],
            )
            with self.connection() as db:
                db.execute(
                    "INSERT INTO jobs VALUES (?,?,?)",
                    (new_identity, new_identity[4:], json.dumps(job)),
                )
            return self.public(job)

    def resume(self, identity, request):
        if not self.settings.website_live_enabled or not request.authorize_live:
            raise DocumentError(
                "website_live_not_authorized", "Fresh live authorization required.", 403
            )
        if not self.settings.gemini_api_key.get_secret_value():
            raise DocumentError("credentials_missing", "Configure the backend Gemini API key.", 409)
        with self.lock, self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self.get(identity)
            if job["status"] != "prepared" or not job.get("recovery_execution_id"):
                raise DocumentError(
                    "recovery_preparation_required", "Prepare a new offline recovery first.", 409
                )
            if job.get("recovery", {}).get("blockers"):
                raise DocumentError(
                    "recovery_manual_review_required", "Resolve recovery blockers first.", 409
                )
            for row in db.execute("SELECT body FROM jobs"):
                other = json.loads(row[0])
                if other["status"] not in TERMINAL and other["job_id"] in self.threads:
                    raise DocumentError(
                        "analysis_already_running", "An analysis is already running.", 409
                    )
            source = (
                ROOT
                / "docs/artifacts/stage-13b"
                / ("web_" + identity[4:20])
                / "source-artifacts"
                / job["document_id"]
            )
            if job.get("official_recovery"):
                if request.max_requests != 2:
                    raise DocumentError(
                        "official_budget",
                        "Official recovery requires an exact two-attempt cap.",
                        409,
                    )
                source = None
            else:
                source = next(source.glob("original.*"))
            # Preserve filename-driven metadata when the coordinator reopens the parsed document.
            job.update(
                status="queued",
                phase="resume_queued",
                budget=request.max_requests,
                started_at=datetime.now(UTC).isoformat(),
                finished_at=None,
                run_id=None,
            )
            db.execute("UPDATE jobs SET body=? WHERE id=?", (json.dumps(job), identity))
            thread = threading.Thread(target=self.run, args=(identity, source), daemon=True)
            self.threads[identity] = thread
        thread.start()
        return self.public(job)

    def public(self, job):
        job = dict(job)
        if job["status"] in TERMINAL and job["status"] != "prepared":
            from app.integration.recovery import load_checkpoint, namespace

            try:
                state = load_checkpoint(namespace(ROOT, job["job_id"])[1])
                issues = []
                for rejected in state.analysis.rejected:
                    issue = dict(stage=rejected.stage, kind=rejected.kind, reason=rejected.reason)
                    if rejected.kind == "coverage" and isinstance(rejected.payload, dict):
                        payload = rejected.payload
                        expected = set(
                            next(
                                r
                                for r in state.source_plan["requests"]
                                if r["purpose"] == "extraction"
                            )["payload"]["assessment_target_source_ids"]
                        )
                        if state.recovery:
                            expected = set(
                                state.recovery.get("extraction_target_source_ids", expected)
                            )
                        classified = set(payload.get("descriptive_source_ids", [])) | {
                            s
                            for row in payload.get("requirements", [])
                            for s in row.get("source_ids", [])
                        }
                        issue.update(
                            missing=sorted(expected - classified),
                            unexpected=sorted(classified - expected),
                        )
                    issues.append(issue)
                job["validation_issues"] = issues
            except (DocumentError, OSError, ValueError, StopIteration):
                pass
        # Read the real admission ledger while a request is in flight; never expose raw responses.
        path = (
            ROOT
            / "data/intelligence/stage13b-workspace"
            / ("web_" + job["job_id"][4:20])
            / "intelligence.sqlite3"
        )
        if path.is_file():
            try:
                with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                    metrics = db.execute(
                        "SELECT metrics FROM usage WHERE provenance='live'"
                    ).fetchall()
                    try:
                        rows = db.execute(
                            "SELECT body,checksum FROM integration_artifacts "
                            "WHERE kind='execution' ORDER BY rowid DESC LIMIT 1"
                        ).fetchall()
                    except sqlite3.Error:
                        rows = []
                baseline = job.get("historical_attempts", 0)
                job["total_attempts_used"] = len(metrics)
                job["attempts_used"] = max(0, len(metrics) - baseline)
                tokens = [json.loads(m[0]).get("total_tokens") for m in metrics[baseline:] if m[0]]
                tokens = [t for t in tokens if t is not None]
                job["tokens"] = sum(tokens) if tokens else None
                if rows:
                    body, checksum = rows[0]
                    if hashlib.sha256(
                        body.encode()
                    ).hexdigest() == checksum and datetime.fromisoformat(
                        json.loads(body)["updated_at"]
                    ) >= datetime.fromisoformat(job["started_at"]):
                        phases = json.loads(body)["phases"]
                        job["downstream_phases"] = phases
                        running = next(
                            (p["name"] for p in phases if p["status"] == "running"), None
                        )
                        if running and job["status"] not in TERMINAL:
                            job["phase"] = running
                        job["completed_phases"] = list(
                            dict.fromkeys(
                                job["completed_phases"]
                                + [
                                    p["name"]
                                    for p in phases
                                    if p["status"] in {"completed", "cache_reused"}
                                ]
                            )
                        )
            except (sqlite3.Error, ValueError):
                pass
        end = (
            datetime.fromisoformat(job["finished_at"]) if job["finished_at"] else datetime.now(UTC)
        )
        job["elapsed_seconds"] = max(
            0, (end - datetime.fromisoformat(job["started_at"])).total_seconds()
        )
        return job


def website_router(settings, documents, *, client_factory=None):
    router = APIRouter(prefix="/api/v1/website", tags=["website"])
    jobs = WebsiteJobs(settings, documents, client_factory)

    def origin(request):
        value = request.headers.get("origin")
        if value:
            url = urlsplit(value)
            if (
                url.scheme != "http"
                or url.hostname not in {"127.0.0.1", "localhost"}
                or url.port not in {5173, 8000}
            ):
                raise DocumentError("origin_forbidden", "Use the local website.", 403)

    @router.get("/capabilities")
    def capabilities():
        return dict(
            live_enabled=settings.website_live_enabled,
            credentials_configured=bool(settings.gemini_api_key.get_secret_value()),
            model="gemini-2.5-flash",
            available_models=["gemini-2.5-flash", "gemini-4-hydrogen"],
            max_requests=30,
            cancellation="between_phases_only_inflight_request_finishes_no_retry",
        )

    @router.post("/analyses", status_code=202)
    def start(body: WebsiteStart, request: Request):
        origin(request)
        return jobs.start(body)

    @router.get("/analyses")
    def listing():
        with jobs.connection() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM jobs ORDER BY rowid DESC LIMIT 100")]
        return [jobs.public(jobs.get(i)) for i in ids]

    @router.post("/official-recovery", status_code=201)
    def official_recovery(request: Request):
        origin(request)
        return jobs.prepare_official()

    @router.get("/analyses/{identity}")
    def get(identity: str):
        return jobs.public(jobs.get(identity))

    @router.post("/analyses/{identity}/cancel")
    def cancel(identity: str, request: Request):
        origin(request)
        with jobs.lock:
            job = jobs.get(identity)
            if job["status"] not in TERMINAL:
                job["cancel_requested"] = True
                jobs.save(job)
        return jobs.public(job)

    @router.post("/analyses/{identity}/recovery", status_code=201)
    def prepare_recovery(identity: str, request: Request):
        origin(request)
        return jobs.prepare_recovery(identity)

    @router.post("/analyses/{identity}/resume", status_code=202)
    def resume(identity: str, body: WebsiteResume, request: Request):
        origin(request)
        return jobs.resume(identity, body)

    return router
