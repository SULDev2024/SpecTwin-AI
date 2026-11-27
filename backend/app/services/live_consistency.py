"""Stage 3E: explicit failed-phase-only execution with a durable one-attempt ceiling."""

import os
from contextlib import contextmanager
from datetime import UTC, datetime

from app.document_processing.common import DocumentError
from app.services.reliable_consistency import ReliablePilotConsistency


class SingleAttemptClient:
    """Claim before generate_content, independent of per-analysis admission or process state."""

    def __init__(self, root, factory):
        self.root, self.factory = root, factory

    @contextmanager
    def __call__(self, **kwargs):
        from types import SimpleNamespace

        options = kwargs["http_options"]
        if options.api_version != "v1beta" or options.retry_options.attempts != 1:
            raise DocumentError("unsafe_sdk_options", "Single-attempt SDK options required.", 409)
        with self.factory(**kwargs) as client:

            def generate(**arguments):
                if arguments["model"] != "gemini-2.5-flash":
                    raise DocumentError("model_mismatch", "Only Gemini 2.5 Flash is allowed.", 409)
                self.root.mkdir(parents=True, exist_ok=True)
                claim = self.root / "attempt-1.claim"
                with claim.open("xb") as stream:
                    stream.write(b"Stage 3E single provider attempt consumed; never retry.\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                return client.models.generate_content(**arguments)

            yield SimpleNamespace(models=SimpleNamespace(generate_content=generate))


class RestrictedAudit:
    """Prevent a second unbounded raw copy in the ordinary analysis SQLite store."""

    def capture(self, *args):
        return None


class LivePilotConsistency(ReliablePilotConsistency):
    def __init__(self, *args, authorize_single_attempt=False, diagnostics=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.authorize_single_attempt = authorize_single_attempt
        self.diagnostics = diagnostics
        self.audit = RestrictedAudit()

    def run(self, request):
        raise DocumentError(
            "failed_phase_only", "Use failed-phase resumption, never full run.", 403
        )

    def _resume_request(self, request):
        if not self.authorize_single_attempt:
            return super()._resume_request(request)
        return request.model_copy(
            update=dict(
                mode="live", authorize_live=True, max_requests=1, resume_id=None, bypass_cache=False
            )
        )

    def _authorize_consistency(self, result):
        if result.request.mode == "live" and (
            not self.authorize_single_attempt
            or not self.diagnostics
            or result.request.max_requests != 1
            or not result.request.authorize_live
        ):
            raise DocumentError(
                "live_not_authorized", "Explicit single-attempt gate required.", 403
            )

    def resume_failed_phase(self, source):
        if self.authorize_single_attempt:
            if datetime.now(UTC).date().isoformat() >= "2026-12-01":
                raise DocumentError("model_routing_cutoff", "Exclusive model routing expired.", 409)
            self.diagnostics.preflight()
        previous = self.gemini.candidate_sink
        prepared = self.prepare_consistency(
            self.documents.get(source.request.document_id).content, source
        )
        if self.diagnostics:
            self.gemini.candidate_sink = lambda stage, response, metric: self.diagnostics.capture(
                stage, response, metric, prepared["mapping"]
            )
        try:
            result = super().resume_failed_phase(source)
        finally:
            self.gemini.candidate_sink = previous
        if self.diagnostics:
            receipt = self.diagnostics.finalize(result.metrics.requests, self.validation_report)
            result.context_manifest["restricted_diagnostic_receipt"] = self.diagnostics.receipt(
                receipt
            )
        return self._finish(result)

    def replay_saved_partial(self, source):
        """Retain real accepted/rejected records when the partial response has no success cache."""
        if self.authorize_single_attempt:
            raise DocumentError("cache_only_required", "Partial replay cannot authorize live.", 403)
        result = self.resume_failed_phase(source)
        if not self.validation_report:
            result.rejected = [r.model_copy(deep=True) for r in source.rejected]
            result.context_manifest["partial_response_reuse"] = dict(
                source_analysis_id=source.analysis_id,
                method="persisted_actual_partial_records_not_success_cache",
                accepted_records_preserved=True,
                rejected_records_preserved=True,
            )
        return self._finish(result)
