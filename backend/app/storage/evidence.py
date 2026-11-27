"""Append-only passport revisions and run snapshots in the existing SQLite store."""

import hashlib
import re
from time import perf_counter

from app.document_processing.common import DocumentError, stable_id
from app.evidence_verification.artifacts import hashes
from app.evidence_verification.engine import run
from app.schemas.evidence import EvidenceVerificationRun
from app.storage.graphs import GraphStore
from app.storage.investigations import InvestigationStore
from app.storage.simulations import SimulationStore
from app.storage.verifications import VerificationStore


class EvidenceStore:
    def __init__(self, intelligence, documents, gemini=None, *, live_enabled=False):
        self.intelligence, self.documents, self.gemini = intelligence, documents, gemini
        self.live_enabled = live_enabled

    def context(self, request):
        document = self.documents.get(request.document_id).content
        if hasattr(self.documents, "root"):
            directory = self.documents.root / document.document_id
            original = directory / ("original." + document.file_format)
            if (
                original.is_symlink()
                or original.resolve().parent != directory.resolve()
                or not original.is_file()
                or hashlib.sha256(original.read_bytes()).hexdigest() != document.fingerprint
            ):
                raise DocumentError(
                    "source_bytes_mismatch", "Original source bytes unavailable or changed.", 409
                )
        if document.fingerprint != request.document_fingerprint:
            raise DocumentError("stale_document", "Document fingerprint differs.", 409)
        analysis = self.intelligence.get(request.analysis_id) if request.analysis_id else None
        investigation = (
            InvestigationStore(self.intelligence).get(request.investigation_id)
            if request.investigation_id
            else None
        )
        if investigation:
            if analysis and analysis != investigation.analysis:
                raise DocumentError(
                    "incompatible_analysis", "Investigation and analysis differ.", 409
                )
            analysis = investigation.analysis
        if analysis and (
            analysis.request.document_id != request.document_id
            or analysis.document_fingerprint != request.document_fingerprint
        ):
            raise DocumentError("incompatible_analysis", "Analysis document differs.", 409)
        graph = (
            GraphStore(self.intelligence, self.documents).get(request.graph_id)
            if request.graph_id
            else None
        )
        diagnostics, verifications, simulations = [], [], []
        for identities, service, target, kind in (
            (
                request.verification_ids,
                VerificationStore(self.intelligence, self.documents),
                verifications,
                "formal",
            ),
            (
                request.simulation_ids,
                SimulationStore(self.intelligence, self.documents),
                simulations,
                "simulation",
            ),
        ):
            for identity in identities:
                try:
                    target.append(service.get(identity))
                except DocumentError as exc:
                    diagnostics.append(
                        "unavailable_or_stale_" + kind + ":" + identity + ":" + exc.code
                    )
        return document, dict(
            graph=graph,
            analysis=analysis,
            investigation=investigation,
            verifications=verifications,
            simulations=simulations,
            diagnostics=diagnostics,
        )

    def run(self, request):
        document, context = self.context(request)
        return run(
            request,
            document,
            **context,
            gemini=self.gemini,
            live_enabled=self.live_enabled,
            persist=self.save,
        )

    @staticmethod
    def tables(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS evidence_runs (
                id TEXT PRIMARY KEY, body TEXT, checksum TEXT);
            CREATE TABLE IF NOT EXISTS evidence_passport_revisions (
                passport_id TEXT, run_id TEXT, finding_id TEXT, document_id TEXT,
                body TEXT, checksum TEXT, PRIMARY KEY(passport_id, run_id));
            CREATE TABLE IF NOT EXISTS evidence_overlays (
                passport_id TEXT, run_id TEXT, graph_id TEXT, body TEXT,
                PRIMARY KEY(passport_id,run_id));
            CREATE TABLE IF NOT EXISTS evidence_timings (run_id TEXT PRIMARY KEY, seconds REAL);
        """)

    def save(self, result):
        started = perf_counter()
        EvidenceVerificationRun.model_validate(result.model_dump(mode="json"))
        snapshot = result.model_copy(deep=True)
        snapshot.metrics.persistence_seconds = 0
        body = snapshot.model_dump_json()
        if len(body.encode()) > 20_000_000:
            raise DocumentError("evidence_size", "Evidence run exceeds storage/export limit.", 413)
        with self.intelligence.connection() as db:
            self.tables(db)
            existing = db.execute(
                "SELECT checksum FROM evidence_runs WHERE id=?", (result.run_id,)
            ).fetchone()
            checksum = hashlib.sha256(body.encode()).hexdigest()
            if existing:
                if existing[0] != checksum:
                    raise DocumentError(
                        "immutable_evidence_run", "Prior run cannot be overwritten.", 409
                    )
                return result
            db.execute("INSERT INTO evidence_runs VALUES (?,?,?)", (result.run_id, body, checksum))
            for passport in result.passports:
                value = passport.model_dump_json()
                db.execute(
                    "INSERT INTO evidence_passport_revisions VALUES (?,?,?,?,?,?)",
                    (
                        passport.passport_id,
                        result.run_id,
                        passport.finding_id,
                        passport.document_id,
                        value,
                        hashlib.sha256(value.encode()).hexdigest(),
                    ),
                )
                if passport.graph_id:
                    import json

                    db.execute(
                        "INSERT INTO evidence_overlays VALUES (?,?,?,?)",
                        (
                            passport.passport_id,
                            result.run_id,
                            passport.graph_id,
                            json.dumps(
                                dict(
                                    version="8.0.0",
                                    relationship="ASSESSED_BY_EVIDENCE_PASSPORT",
                                    passport_id=passport.passport_id,
                                    finding_id=passport.finding_id,
                                    requirement_ids=passport.finding.requirement_ids,
                                    node_ids=passport.related_graph_nodes,
                                    evidence_paths=passport.evidence_paths,
                                    formal_ids=[
                                        e.artifact_id for e in passport.evidence if e.method == "z3"
                                    ],
                                    simulation_ids=[
                                        e.artifact_id
                                        for e in passport.evidence
                                        if e.method == "simpy"
                                    ],
                                    review_ids=[r.review_id for r in passport.human_review],
                                    original_provenance_preserved=True,
                                    real_world_defect_proven=False,
                                )
                            ),
                        ),
                    )
        elapsed = perf_counter() - started
        # Timing is append-only execution metadata; the checksummed body is never rewritten.
        with self.intelligence.connection() as db:
            db.execute("INSERT INTO evidence_timings VALUES (?,?)", (result.run_id, elapsed))
        result.metrics.persistence_seconds = elapsed
        return result

    def get(self, identity, *, fresh=True):
        if not re.fullmatch(r"evidence_run_[a-f0-9]{32}", identity):
            raise DocumentError("evidence_not_found", "Evidence run not found.", 404)
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT body,checksum FROM evidence_runs WHERE id=?", (identity,)
            ).fetchone()
            timing = db.execute(
                "SELECT seconds FROM evidence_timings WHERE run_id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("evidence_not_found", "Evidence run not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            result = EvidenceVerificationRun.model_validate_json(row[0])
            if result.input_identity != stable_id(
                "evidence_input", result.request.model_dump(mode="json"), result.context_hashes
            ) or any(
                p.passport_id != stable_id("passport", p.finding_id, result.input_identity)
                for p in result.passports
            ):
                raise ValueError("Input/passport identity mismatch")
            if result.run_id != identity or any(
                p.run_id != identity or p.input_identity != result.input_identity
                for p in result.passports
            ):
                raise ValueError("Run ownership mismatch")
            if fresh:
                document, context = self.context(result.request)
                if result.context_hashes != hashes(document, **context):
                    raise DocumentError(
                        "stale_passport",
                        "Relevant source/finding/model artifacts changed; history is preserved.",
                        409,
                    )
            if timing:
                result.metrics.persistence_seconds = timing[0]
            return result
        except (ValueError, TypeError):
            raise DocumentError(
                "invalid_evidence_run", "Stored evidence failed schema/checksum checks.", 409
            ) from None

    def passport(self, identity, *, fresh=True):
        if not re.fullmatch(r"passport_[a-f0-9]{32}", identity):
            raise DocumentError("passport_not_found", "Passport not found.", 404)
        with self.intelligence.connection() as db:
            self.tables(db)
            row = db.execute(
                "SELECT run_id,body,checksum FROM evidence_passport_revisions "
                "WHERE passport_id=? ORDER BY rowid DESC LIMIT 1",
                (identity,),
            ).fetchone()
        if not row:
            raise DocumentError("passport_not_found", "Passport not found.", 404)
        result = self.get(row[0], fresh=fresh)
        if hashlib.sha256(row[1].encode()).hexdigest() != row[2]:
            raise DocumentError("invalid_passport", "Passport checksum differs.", 409)
        passport = next((p for p in result.passports if p.passport_id == identity), None)
        if not passport or passport.model_dump_json() != row[1]:
            raise DocumentError("invalid_passport", "Passport ownership/content differs.", 409)
        return passport

    def history(self, identity):
        passport = self.passport(identity, fresh=False)
        with self.intelligence.connection() as db:
            self.tables(db)
            rows = db.execute(
                "SELECT passport_id,run_id FROM evidence_passport_revisions "
                "WHERE finding_id=? AND document_id=? ORDER BY rowid",
                (passport.finding_id, passport.document_id),
            ).fetchall()
        history = []
        for row in rows:
            result = self.get(row[1], fresh=False)
            p = next(p for p in result.passports if p.passport_id == row[0])
            history.append(
                dict(
                    passport_id=p.passport_id,
                    run_id=p.run_id,
                    status=p.decision.status,
                    at=p.created_at,
                    input_identity=p.input_identity,
                    freshness="historical_not_revalidated",
                )
            )
        return history

    def list(self, offset=0, limit=50):
        with self.intelligence.connection() as db:
            self.tables(db)
            rows = db.execute(
                "SELECT id FROM evidence_runs ORDER BY rowid DESC LIMIT ? OFFSET ?", (limit, offset)
            ).fetchall()
        return [
            dict(
                run_id=(r := self.get(row[0], fresh=False)).run_id,
                status=r.status,
                finding_count=r.metrics.finding_count,
                freshness="not_revalidated",
            )
            for row in rows
        ]

    def overlays(self, graph_id):
        import json

        GraphStore(self.intelligence, self.documents).get(graph_id)
        with self.intelligence.connection() as db:
            self.tables(db)
            rows = db.execute(
                "SELECT passport_id,run_id,body FROM evidence_overlays WHERE graph_id=?",
                (graph_id,),
            ).fetchall()
        for row in rows:
            result = self.get(row[1])
            passport = next((p for p in result.passports if p.passport_id == row[0]), None)
            try:
                overlay = json.loads(row[2])
                expected = dict(
                    version="8.0.0",
                    relationship="ASSESSED_BY_EVIDENCE_PASSPORT",
                    passport_id=passport.passport_id,
                    finding_id=passport.finding_id,
                    requirement_ids=passport.finding.requirement_ids,
                    node_ids=passport.related_graph_nodes,
                    evidence_paths=passport.evidence_paths,
                    formal_ids=[e.artifact_id for e in passport.evidence if e.method == "z3"],
                    simulation_ids=[
                        e.artifact_id for e in passport.evidence if e.method == "simpy"
                    ],
                    review_ids=[r.review_id for r in passport.human_review],
                    original_provenance_preserved=True,
                    real_world_defect_proven=False,
                )
                if overlay != expected:
                    raise ValueError("Overlay content differs")
            except (ValueError, TypeError, AttributeError):
                raise DocumentError(
                    "invalid_evidence_overlay", "Overlay failed source reconstruction.", 409
                ) from None
        return [json.loads(row[2]) for row in rows]
