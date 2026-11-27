"""SQLite transactions coordinate local budgets, response cache and analysis checkpoints."""

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.document_processing.common import DocumentError
from app.schemas.intelligence import AnalysisResult, IntelligenceSettings


def canonical_hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class IntelligenceStore:
    def __init__(self, root: Path, limits: IntelligenceSettings, clock=time.time):
        self.root = Path(root).resolve()
        self.limits = limits
        self.clock = clock

    @contextmanager
    def connection(self):
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / "intelligence.sqlite3"
        if target.is_symlink() or target.resolve().parent != self.root:
            raise DocumentError("unsafe_storage", "Unsafe intelligence storage path.", 500)
        with sqlite3.connect(target, timeout=10) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE IF NOT EXISTS usage (
                  id TEXT PRIMARY KEY, analysis_id TEXT, at REAL, provenance TEXT, stage TEXT,
                  state TEXT, reserved_tokens INTEGER, metrics TEXT);
                CREATE TABLE IF NOT EXISTS cache (
                  key TEXT PRIMARY KEY, created REAL, body TEXT, checksum TEXT);
                CREATE TABLE IF NOT EXISTS runs (
                  id TEXT PRIMARY KEY, updated REAL, body TEXT);
                CREATE TABLE IF NOT EXISTS cooldown (id INTEGER PRIMARY KEY, until REAL);
            """)
            yield db

    def reserve(self, request_id, analysis_id, stage, estimate, budget):
        now = self.clock()
        day = (
            datetime.fromtimestamp(now, UTC)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # Crashed reservations remain consumed attempts, but cannot occupy concurrency forever.
            db.execute(
                "UPDATE usage SET state='abandoned' WHERE state='running' AND at < ?",
                (now - self.limits.timeout_seconds - 60,),
            )
            cooldown = db.execute("SELECT until FROM cooldown WHERE id=1").fetchone()
            live = db.execute("SELECT * FROM usage WHERE provenance='live'").fetchall()
            minute = [row for row in live if row["at"] > now - 60]
            reason = None
            if cooldown and cooldown["until"] > now:
                reason = "provider_cooldown"
            elif sum(row["analysis_id"] == analysis_id for row in live) >= min(
                budget, self.limits.max_requests_per_analysis
            ):
                reason = "analysis_request_budget"
            elif sum(row["at"] >= day for row in live) >= self.limits.requests_per_day:
                reason = "local_daily_limit"
            elif len(minute) >= self.limits.requests_per_minute:
                reason = "local_minute_limit"
            elif (
                sum(row["state"] == "running" for row in live)
                >= self.limits.max_concurrent_requests
            ):
                reason = "local_concurrency_limit"
            elif (
                sum(row["reserved_tokens"] for row in minute) + estimate
                > self.limits.tokens_per_minute
            ):
                reason = "local_estimated_token_limit"
            if reason:
                return reason
            db.execute(
                "INSERT INTO usage VALUES (?,?,?,?,?,?,?,?)",
                (request_id, analysis_id, now, "live", stage, "running", estimate, None),
            )
        return None

    def record(self, metrics, analysis_id):
        payload = metrics.model_dump_json()
        state = "completed" if metrics.status == "success" else "failed"
        with self.connection() as db:
            reserved = db.execute(
                "SELECT reserved_tokens FROM usage WHERE id=?", (metrics.request_id,)
            ).fetchone()
            tokens = (
                metrics.total_tokens
                if metrics.total_tokens is not None
                else (reserved[0] if reserved else 0)
            )
            db.execute(
                "INSERT OR REPLACE INTO usage VALUES (?,?,?,?,?,?,?,?)",
                (
                    metrics.request_id,
                    analysis_id,
                    metrics.timestamp.timestamp(),
                    metrics.provenance,
                    metrics.stage,
                    state,
                    tokens,
                    payload,
                ),
            )

    def set_cooldown(self, seconds):
        until = self.clock() + seconds
        with self.connection() as db:
            db.execute(
                "INSERT INTO cooldown VALUES (1,?) ON CONFLICT(id) DO UPDATE SET "
                "until=MAX(until,excluded.until)",
                (until,),
            )

    def get_cache(self, key):
        with self.connection() as db:
            row = db.execute("SELECT body,checksum FROM cache WHERE key=?", (key,)).fetchone()
            if row is None:
                return None
            if (
                not isinstance(row["body"], str)
                or len(row["body"].encode()) > self.limits.max_response_bytes
                or hashlib.sha256(row["body"].encode()).hexdigest() != row["checksum"]
            ):
                db.execute("DELETE FROM cache WHERE key=?", (key,))
                return None
            try:
                return json.loads(row["body"])
            except (ValueError, RecursionError):
                db.execute("DELETE FROM cache WHERE key=?", (key,))
                return None

    def put_cache(self, key, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        checksum = hashlib.sha256(body.encode()).hexdigest()
        with self.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (key, self.clock(), body, checksum)
            )

    def invalidate(self, key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise DocumentError("invalid_cache_key", "Invalid cache key.", 400)
        with self.connection() as db:
            db.execute("DELETE FROM cache WHERE key=?", (key,))

    def inspect_cache(self):
        with self.connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT key,created,length(body) AS size_characters FROM cache ORDER BY key"
                )
            ]

    def save(self, result: AnalysisResult):
        with self.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?,?,?)",
                (result.analysis_id, self.clock(), result.model_dump_json()),
            )

    def get(self, analysis_id):
        if not re.fullmatch(r"analysis_[a-f0-9]{32}", analysis_id):
            raise DocumentError("analysis_not_found", "Analysis not found.", 404)
        with self.connection() as db:
            row = db.execute("SELECT body FROM runs WHERE id=?", (analysis_id,)).fetchone()
        if row is None:
            raise DocumentError("analysis_not_found", "Analysis not found.", 404)
        try:
            return AnalysisResult.model_validate_json(row["body"])
        except ValueError:
            raise DocumentError("analysis_corrupt", "Stored analysis is invalid.", 500)

    def list(self, limit=50):
        with self.connection() as db:
            rows = db.execute(
                "SELECT id FROM runs ORDER BY updated DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "analysis_id": row["id"],
                "document_id": (run := self.get(row["id"])).request.document_id,
                "status": run.status,
                "provenance": run.execution_provenance,
            }
            for row in rows
        ]

    def usage(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM usage").fetchall()
        metrics = [json.loads(row["metrics"]) for row in rows if row["metrics"]]
        live = [row for row in rows if row["provenance"] == "live"]
        return {
            "scope": "local_application_only",
            "reset_timezone": "UTC",
            "requests_attempted": len(live),
            "requests_completed": sum(row["state"] == "completed" for row in live),
            "requests_failed": sum(row["state"] in {"failed", "abandoned"} for row in live),
            "requests_in_flight": sum(row["state"] == "running" for row in live),
            "cache_hits": sum(m["provenance"] == "cache" for m in metrics),
            "cache_misses": sum(m.get("cache_status") == "miss" for m in metrics),
            "cache_bypasses": sum(m.get("cache_status") == "bypass" for m in metrics),
            "reported_live_latency_seconds": round(
                sum(m["latency_seconds"] for m in metrics if m["provenance"] == "live"), 3
            ),
            "blocked_requests": sum(m["provenance"] == "blocked" for m in metrics),
            "fixture_replays": sum(m["provenance"] == "fixture_replay" for m in metrics),
            "reported_tokens": {
                name: sum(m.get(name) or 0 for m in metrics if m["provenance"] == "live")
                for name in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens")
            },
            "unknown_token_usage_requests": sum(
                m["provenance"] == "live" and m["total_tokens"] is None for m in metrics
            ),
            "error_categories": {
                category: sum(m.get("error_category") == category for m in metrics)
                for category in {m.get("error_category") for m in metrics}
                if category
            },
            "local_limits": self.limits.model_dump(mode="json"),
        }
