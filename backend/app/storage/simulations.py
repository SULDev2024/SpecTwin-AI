"""Append-only execution/replay/comparison snapshots in the existing SQLite namespace."""

import hashlib
import re
import uuid

import simpy
from app.document_processing.common import DocumentError, stable_id
from app.schemas.simulations import VERSION, ReplayResult, ScenarioComparison, SimulationResult
from app.simulation.engine import context_version, input_identity, run
from app.simulation.integration import from_witness
from app.simulation.scenarios import compare, content_matches
from app.storage.graphs import GraphStore
from app.storage.verifications import VerificationStore


class SimulationStore:
    def __init__(self, intelligence, documents):
        self.intelligence, self.documents = intelligence, documents

    def context(self, scenario):
        document, graph, analysis, investigation = VerificationStore(
            self.intelligence, self.documents
        ).context(scenario.rule_request)
        verification = (
            VerificationStore(self.intelligence, self.documents).get(scenario.verification_id)
            if scenario.verification_id
            else None
        )
        return document, dict(
            graph=graph, analysis=analysis, investigation=investigation, verification=verification
        )

    def _tables(self, db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS simulations "
            "(id TEXT PRIMARY KEY, scenario_id TEXT, body TEXT, checksum TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS simulation_overlays "
            "(id TEXT PRIMARY KEY, graph_id TEXT, simulation_id TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS simulation_replays "
            "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS simulation_comparisons "
            "(id TEXT PRIMARY KEY, body TEXT, checksum TEXT)"
        )

    def run(self, scenario, *, replay_of=None):
        document, context = self.context(scenario)
        result = run(scenario, document, **context)
        result.replay_of = replay_of
        return self.save(result)

    def save(self, result):
        SimulationResult.model_validate(result.model_dump(mode="json"))
        if not content_matches(result):
            raise DocumentError(
                "invalid_simulation", "Simulation content hash is inconsistent.", 409
            )
        body = result.model_dump_json()
        if len(body.encode()) > result.scenario.configuration.max_export_bytes:
            raise DocumentError(
                "simulation_size", "Simulation export exceeds configured limit.", 413
            )
        checksum = hashlib.sha256(body.encode()).hexdigest()
        with self.intelligence.connection() as db:
            self._tables(db)
            existing = db.execute(
                "SELECT checksum FROM simulations WHERE id=?", (result.simulation_id,)
            ).fetchone()
            if existing:
                if existing[0] != checksum:
                    raise DocumentError(
                        "simulation_immutable", "Existing execution cannot be overwritten.", 409
                    )
                return result
            db.execute(
                "INSERT INTO simulations VALUES (?,?,?,?)",
                (result.simulation_id, result.scenario.scenario_id, body, checksum),
            )
            if result.graph_overlay:
                db.execute(
                    "INSERT INTO simulation_overlays VALUES (?,?,?)",
                    (
                        stable_id("simulation_overlay", result.simulation_id),
                        result.graph_overlay["graph_id"],
                        result.simulation_id,
                    ),
                )
        return result

    def get(self, identity):
        if not re.fullmatch(r"simulation_[a-f0-9]{32}", identity):
            raise DocumentError("simulation_not_found", "Simulation not found.", 404)
        with self.intelligence.connection() as db:
            self._tables(db)
            row = db.execute(
                "SELECT body,checksum FROM simulations WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("simulation_not_found", "Simulation not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            result = SimulationResult.model_validate_json(row[0])
            document, context = self.context(result.scenario)
            version = context_version(**context)
            if (
                result.simulation_id != identity
                or result.scenario.scenario_id
                != stable_id(
                    "scenario", result.scenario.model_dump(mode="json", exclude={"scenario_id"})
                )
                or result.engine_version != VERSION
                or result.scenario.engine_version != VERSION
                or result.simpy_version != simpy.__version__
                or version != result.context_version
                or not content_matches(result)
                or result.input_identity != input_identity(result.scenario, document, version)
            ):
                raise ValueError("Incompatible simulation source or version")
            return result
        except (ValueError, TypeError, KeyError, DocumentError) as exc:
            raise DocumentError(
                "invalid_simulation", "Stored simulation failed integrity/version checks.", 409
            ) from exc

    def list(self, offset=0, limit=50):
        with self.intelligence.connection() as db:
            self._tables(db)
            rows = db.execute(
                "SELECT id FROM simulations ORDER BY id LIMIT ? OFFSET ?", (limit, offset)
            ).fetchall()
        values = [self.get(row[0]) for row in rows]
        return [
            {
                "simulation_id": r.simulation_id,
                "scenario_id": r.scenario.scenario_id,
                "status": r.status,
                "executed_events": r.metrics.executed_events,
                "graph_id": r.scenario.rule_request.graph_id,
            }
            for r in values
        ]

    def replay(self, identity):
        from time import perf_counter

        started = perf_counter()
        original = self.get(identity)
        if original.status in {
            "invalid_scenario",
            "insufficient_information",
            "unsupported_formalization",
            "execution_failed",
            "resource_limit_reached",
        }:
            raise DocumentError(
                "unsupported_replay", "This incomplete/invalid run is not replayable.", 409
            )
        replayed = self.run(original.scenario, replay_of=identity)
        record = ReplayResult(
            original_simulation_id=identity,
            replay=replayed,
            substantive_match=original.substantive_hash == replayed.substantive_hash,
            replay_seconds=perf_counter() - started,
        )
        self._save_extra("replay", stable_id("replay", uuid.uuid4().hex), record.model_dump_json())
        return record

    def compare(self, original, alternative):
        result = compare(original, alternative, self.run)
        self._save_extra("comparison", result.comparison_id, result.model_dump_json())
        return result

    def _save_extra(self, kind, identity, body):
        table = {"comparison": "simulation_comparisons", "replay": "simulation_replays"}[kind]
        if len(body.encode()) > 20_000_000:
            raise DocumentError(
                "simulation_size", "Comparison/replay export exceeds size limit.", 413
            )
        with self.intelligence.connection() as db:
            self._tables(db)
            db.execute(
                f"INSERT INTO {table} VALUES (?,?,?)",
                (identity, body, hashlib.sha256(body.encode()).hexdigest()),
            )

    def comparison(self, identity):
        if not re.fullmatch(r"comparison_[a-f0-9]{32}", identity):
            raise DocumentError("comparison_not_found", "Comparison not found.", 404)
        with self.intelligence.connection() as db:
            self._tables(db)
            row = db.execute(
                "SELECT body,checksum FROM simulation_comparisons WHERE id=?", (identity,)
            ).fetchone()
        if not row:
            raise DocumentError("comparison_not_found", "Comparison not found.", 404)
        try:
            if hashlib.sha256(row[0].encode()).hexdigest() != row[1]:
                raise ValueError("Checksum mismatch")
            value = ScenarioComparison.model_validate_json(row[0])
            if (
                value.comparison_id != identity
                or self.get(value.original.simulation_id) != value.original
                or (self.get(value.alternative.simulation_id) != value.alternative)
            ):
                raise ValueError("Comparison version mismatch")
            return value
        except (ValueError, DocumentError) as exc:
            raise DocumentError(
                "invalid_simulation", "Stored comparison failed integrity checks.", 409
            ) from exc

    def witness(self, request):
        verification = VerificationStore(self.intelligence, self.documents).get(
            request.verification_id
        )
        return from_witness(verification, request.witness_index, request.supplied_state)

    def for_graph(self, graph_id, offset=0, limit=50):
        GraphStore(self.intelligence, self.documents).get(graph_id)
        with self.intelligence.connection() as db:
            self._tables(db)
            rows = db.execute(
                "SELECT simulation_id FROM simulation_overlays WHERE graph_id=? "
                "ORDER BY simulation_id LIMIT ? OFFSET ?",
                (graph_id, limit, offset),
            ).fetchall()
        result = [self.get(row[0]).graph_overlay for row in rows]
        if any(r is None or r["graph_id"] != graph_id for r in result):
            raise DocumentError("invalid_simulation", "Overlay ownership mismatch.", 409)
        return result
