"""Bounded, local-only answer diagnostics. No SDK dumps, headers or thought parts."""

import hashlib
import json
import re
import time
import uuid
from pathlib import Path

from app.document_processing.common import DocumentError
from pydantic import BaseModel, Field

SENSITIVE = re.compile(
    r"(?i)(?:authorization\s*[:=]\s*(?:bearer|basic)\s+\S+|"
    r"x-goog-api-key\s*[:=]\s*\S+|AIza[A-Za-z0-9_-]{20,})"
)


class DiagnosticLimits(BaseModel):
    max_response_bytes: int = Field(default=2_000_000, ge=256, le=10_000_000)
    max_records: int = Field(default=32, ge=2, le=1000)
    retention_seconds: int = Field(default=604800, ge=60, le=31_536_000)


class ProviderDiagnostics:
    def __init__(self, root, limits=None, secrets=(), clock=time.time, allowed_stages=None):
        self.root = Path(root).absolute()
        self.limits = limits or DiagnosticLimits()
        self.secrets = tuple(s for s in secrets if s)
        self.clock = clock
        self.allowed_stages = frozenset(allowed_stages or {"compact_global"})
        if not self.allowed_stages <= {
            "compact_extraction",
            "compact_individual",
            "compact_global",
            "reference_individual",
            "reference_global",
            "reference_t_individual",
            "reference_t_global",
        }:
            raise DocumentError("diagnostic_phase", "Unsupported diagnostic phase.", 409)
        self.last_capture = None
        if self.root.name != "restricted-responses" or any(
            p.is_symlink() for p in (self.root, *self.root.parents)
        ):
            raise DocumentError("unsafe_diagnostic_path", "Unsafe diagnostic storage path.", 409)

    def preflight(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.purge_expired()
        # Reserve capacity for the candidate and its final outcome receipt.
        if len(list(self.root.glob("diagnostic_*.json"))) + 2 > self.limits.max_records:
            raise DocumentError(
                "diagnostic_capacity", "Diagnostic retention capacity reached.", 409
            )

    def purge_expired(self):
        for path in self.root.glob("diagnostic_*.json"):
            if path.is_symlink() or not re.fullmatch(r"diagnostic_[a-f0-9]{32}\.json", path.name):
                raise DocumentError("unsafe_diagnostic_path", "Unsafe diagnostic record.", 409)
            if path.stat().st_mtime < self.clock() - self.limits.retention_seconds:
                path.unlink()  # Only expired, validated children of this restricted directory.

    def _write(self, value):
        self.root.mkdir(parents=True, exist_ok=True)
        if len(list(self.root.glob("diagnostic_*.json"))) >= self.limits.max_records:
            raise DocumentError("diagnostic_capacity", "Diagnostic capacity reached.", 409)
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        for secret in self.secrets:
            body = body.replace(secret, "[REDACTED]")
        body = SENSITIVE.sub("[REDACTED]", body)
        if len(body.encode()) > self.limits.max_response_bytes + 200_000:
            raise DocumentError("diagnostic_size", "Diagnostic envelope exceeds limit.", 413)
        identity = "diagnostic_" + uuid.uuid4().hex
        path = self.root / (identity + ".json")
        with path.open("xb") as stream:
            stream.write(body.encode())
            stream.flush()
        return identity

    def capture(self, stage, response, metric, mapping):
        if stage not in self.allowed_stages:
            raise DocumentError("diagnostic_phase", "Only pilot consistency is eligible.", 409)
        candidates = []
        for candidate in response.candidates or []:
            parts = getattr(getattr(candidate, "content", None), "parts", None) or []
            text = "".join(p.text for p in parts if p.text and not p.thought)
            sensitive = any(s in text for s in self.secrets) or bool(SENSITIVE.search(text))
            oversized = len(text.encode()) > self.limits.max_response_bytes
            candidates.append(
                dict(
                    text=None if sensitive or oversized else text,
                    text_qualification=(
                        "withheld_sensitive_content"
                        if sensitive
                        else "withheld_size_limit"
                        if oversized
                        else "exact_provider_non_thought_text_parts"
                    ),
                    finish_reason=getattr(candidate.finish_reason, "value", None),
                )
            )
        usage = response.usage_metadata
        provider_id = getattr(response, "response_id", None)
        if not isinstance(provider_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,200}", provider_id
        ):
            provider_id = None
        self.last_capture = self._write(
            dict(
                version="3e.1",
                kind="candidate_before_application_validation",
                application_request_id=metric.request_id,
                provider_request_id=provider_id,
                model=response.model_version,
                api_version="v1beta",
                http_status=200,
                stage=stage,
                provenance=metric.provenance,
                mapping=mapping.model_dump(mode="json"),
                candidates=candidates,
                usage={
                    k: getattr(usage, k, None)
                    for k in (
                        "prompt_token_count",
                        "candidates_token_count",
                        "thoughts_token_count",
                        "total_token_count",
                    )
                },
                captured_at=self.clock(),
                retention_seconds=self.limits.retention_seconds,
            )
        )
        return self.last_capture

    def finalize(self, metrics, validation):
        return self._write(
            dict(
                version="3e.1",
                kind="final_validation_and_usage_receipt",
                candidate_capture=self.last_capture,
                metrics=[m.model_dump(mode="json") for m in metrics],
                validation=validation.model_dump(mode="json") if validation else None,
                captured_at=self.clock(),
                retention_seconds=self.limits.retention_seconds,
            )
        )

    def receipt(self, identity):
        path = self.root / (identity + ".json")
        return dict(
            record_id=identity,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            local_only=True,
            raw_content_exported=False,
        )
