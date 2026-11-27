"""Budgeted single-attempt Gemini requests; validated results only enter the response cache."""

import json
import math
import os
import re
import uuid
from datetime import UTC, datetime
from time import perf_counter

import httpx
import httpx2
from app.core.ai_errors import error_details
from app.core.logging import configure_logging
from app.schemas.intelligence import SCHEMA_VERSION, GeminiRequestMetrics
from app.services.prompts import SYSTEM, make_prompt, prompt_metadata
from app.storage.intelligence import canonical_hash
from google import genai
from google.genai import types


class InferenceError(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category, self.message = category, message


def serving_schema(schema):
    """Keep JSON shape/enums/required fields; enforce costly bounds locally after generation."""
    costly = {"minItems", "maxItems", "minLength", "maxLength", "title"}

    def simplify(value):
        if isinstance(value, dict):
            return {key: simplify(child) for key, child in value.items() if key not in costly}
        if isinstance(value, list):
            return [simplify(child) for child in value]
        return value

    return simplify(schema.model_json_schema())


def cache_identity(document, stage, payload, language, schema, model, generation):
    if stage in {"reference_t_individual", "reference_t_global"}:
        from app.services.final_reference import metadata

        return canonical_hash(
            dict(
                document_id=document.document_id,
                fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                prompt=metadata(stage),
                payload=payload,
                schema=schema.model_json_schema(),
                model=model,
                generation=generation,
                language=language,
                stage=stage,
            )
        )
    if stage in {"reference_individual", "reference_global"}:
        from app.services.reference_evidence import metadata

        return canonical_hash(
            dict(
                document_id=document.document_id,
                fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                prompt=metadata(stage),
                payload=payload,
                schema=schema.model_json_schema(),
                model=model,
                generation=generation,
                language=language,
                stage=stage,
            )
        )
    if stage == "formalization_candidates":
        from app.integration.formalization_prompts import metadata

        return canonical_hash(
            dict(
                document_id=document.document_id,
                fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                prompt=metadata(),
                payload=payload,
                schema=schema.model_json_schema(),
                model=model,
                generation=generation,
                language=language,
            )
        )
    if stage == "correction_generation":
        from app.services.correction_prompts import metadata

        return canonical_hash(
            dict(
                document_id=document.document_id,
                fingerprint=document.fingerprint,
                parser_version=document.parser_version,
                prompt=metadata(),
                payload=payload,
                schema=schema.model_json_schema(),
                model=model,
                generation=generation,
                language=language,
                stage=stage,
            )
        )
    if stage == "evidence_semantic_review":
        from app.services.evidence_prompts import metadata

        return canonical_hash(
            {
                "document_id": document.document_id,
                "fingerprint": document.fingerprint,
                "parser_version": document.parser_version,
                "prompt": metadata(),
                "schema": schema.model_json_schema(),
                "payload": payload,
                "model": model,
                "generation": generation,
                "language": language,
            }
        )
    if stage.startswith("compact_"):
        from app.services.compact_context import VERSION as context_version
        from app.services.compact_prompts import metadata

        return canonical_hash(
            {
                "fingerprint": document.fingerprint,
                "document_id": document.document_id,
                "parser_version": document.parser_version,
                "context_version": context_version,
                "transport_version": "3a.1",
                "prompt": metadata(stage),
                "payload": payload,
                "schema": schema.model_json_schema(),
                "model": model,
                "generation": generation,
                "stage": stage,
                "language": language,
            }
        )
    return canonical_hash(
        {
            "document_fingerprint": document.fingerprint,
            "document_id": document.document_id,
            "parser_version": document.parser_version,
            "canonical_payload": payload,
            "model": model,
            "prompt": prompt_metadata(stage),
            "schema_version": SCHEMA_VERSION,
            "schema": schema.model_json_schema(),
            "analysis_type": stage,
            "generation": generation,
            "language": language,
        }
    )


def provider_error(exc, key):
    safe = error_details(exc, (key,))
    category = safe["category"]
    retry = None
    if isinstance(exc, (httpx.TimeoutException, httpx2.TimeoutException, TimeoutError)):
        category = "network_timeout"
    if safe["code"] == 429:
        category = "rate_limit"
        body = exc.details.get("error", exc.details) if isinstance(exc.details, dict) else {}
        details = body.get("details", []) if isinstance(body, dict) else []
        for item in details if isinstance(details, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("@type", "").endswith("RetryInfo"):
                try:
                    retry = min(86400, max(0, math.ceil(float(item["retryDelay"].rstrip("s")))))
                except (KeyError, ValueError, TypeError):
                    pass
            if item.get("@type", "").endswith("QuotaFailure"):
                category = "quota_exhaustion"
        if safe["google_reason"] == "QUOTA_EXCEEDED":
            category = "quota_exhaustion"
        # Use only for control flow; never expose raw provider details/headers.
        raw = json.dumps(body).lower()
        if any(term in raw for term in ("perday", "per_day", "daily")):
            category = "daily_quota_exhaustion"
            now = datetime.now(UTC)
            retry = math.ceil(86400 - (now.hour * 3600 + now.minute * 60 + now.second))
        if retry is None and getattr(exc, "response", None) is not None:
            try:
                retry = min(86400, max(0, math.ceil(float(exc.response.headers["retry-after"]))))
            except (KeyError, ValueError, TypeError):
                pass
    return safe, category, retry


class GeminiService:
    def __init__(
        self,
        settings,
        store,
        client_factory=None,
        fixtures=None,
        response_sink=None,
        candidate_sink=None,
    ):
        self.settings, self.store = settings, store
        self.limits = settings.intelligence_limits
        self.client_factory = client_factory or genai.Client
        self.fixtures = fixtures
        self.response_sink = response_sink
        self.candidate_sink = candidate_sink

    def prepare(self, stage, payload, schema, language):
        """Pure offline construction, shared by preflight and execution. No client or secret."""
        system = SYSTEM
        if stage in {"reference_t_individual", "reference_t_global"}:
            from app.services.final_reference import SYSTEM as final_system
            from app.services.final_reference import prompt

            system, content = final_system, prompt(stage, payload, language)
        elif stage in {"reference_individual", "reference_global"}:
            from app.services.reference_evidence import SYSTEM as reference_system
            from app.services.reference_evidence import prompt

            system, content = reference_system, prompt(stage, payload, language)
        elif stage == "formalization_candidates":
            from app.integration.formalization_prompts import SYSTEM as formal_system
            from app.integration.formalization_prompts import prompt

            system, content = formal_system, prompt(payload, language)
        elif stage == "correction_generation":
            from app.services.correction_prompts import SYSTEM as correction_system
            from app.services.correction_prompts import prompt

            system, content = correction_system, prompt(payload, language)
        elif stage == "evidence_semantic_review":
            from app.services.evidence_prompts import SYSTEM as evidence_system
            from app.services.evidence_prompts import prompt

            system, content = evidence_system, prompt(payload, language)
        else:
            content = (
                make_prompt(stage, payload, language) if not stage.startswith("compact_") else None
            )
        generation = {
            "response_mime_type": "application/json",
            "response_json_schema": serving_schema(schema),
            "max_output_tokens": self.limits.max_output_tokens,
        }
        if self.limits.thinking_budget is not None:
            generation["thinking_config"] = {"thinking_budget": self.limits.thinking_budget}
        if stage == "formalization_candidates":
            generation["max_output_tokens"] = min(self.limits.max_output_tokens, 8192)
            generation["thinking_config"] = {
                "thinking_budget": self.limits.thinking_budget
                if self.limits.thinking_budget is not None
                else 512
            }
        if stage.startswith("compact_"):
            from app.services.compact_prompts import SYSTEM as compact_system
            from app.services.compact_prompts import make_prompt as compact_prompt

            task = stage.removeprefix("compact_")
            limits = self.settings.compact_limits
            system, content = compact_system, compact_prompt(stage, payload, language)
            generation["max_output_tokens"] = min(
                self.limits.max_output_tokens, getattr(limits, task + "_output_tokens")
            )
            generation["thinking_config"] = {"thinking_budget": getattr(limits, task + "_thinking")}
        if stage in {"reference_individual", "reference_global"}:
            task = stage.removeprefix("reference_")
            generation["max_output_tokens"] = min(self.limits.max_output_tokens, 12288)
            generation["thinking_config"] = {
                "thinking_budget": getattr(self.settings.compact_limits, task + "_thinking")
            }
        if stage in {"reference_t_individual", "reference_t_global"}:
            task = stage.rsplit("_", 1)[-1]
            generation["max_output_tokens"] = min(
                self.limits.max_output_tokens, 16384 if task == "individual" else 24000
            )
            generation["thinking_config"] = {
                "thinking_budget": 512 if task == "individual" else 1024
            }
        estimate = math.ceil((len(system) + len(content) + len(json.dumps(generation))) / 3)
        return system, content, generation, estimate

    def request(self, document, stage, payload, schema, request, analysis_id, validate):
        system, content, generation, estimate = self.prepare(
            stage, payload, schema, request.output_language
        )
        key = cache_identity(
            document,
            stage,
            payload,
            request.output_language,
            schema,
            self.settings.gemini_model,
            {"api_version": "v1beta", "parameters": generation},
        )
        metric = GeminiRequestMetrics(
            model=self.settings.gemini_model,
            request_id=uuid.uuid4().hex,
            stage=stage,
            provenance="blocked",
            cache_key=key,
            status="blocked",
            estimated_input_tokens=0,
            timestamp=datetime.fromtimestamp(self.store.clock(), UTC),
        )
        started = perf_counter()
        metric.cache_status = "bypass" if request.bypass_cache else "miss"
        metric.estimated_input_tokens = estimate

        def fail(category, message):
            metric.error_category, metric.message = category, message
            metric.status = "failed" if metric.provenance == "live" else "blocked"
            raise InferenceError(category, message)

        try:
            reference_stage = stage in {
                "reference_individual",
                "reference_global",
                "reference_t_individual",
                "reference_t_global",
            }
            if stage.startswith("compact_"):
                from app.services.compact_context import expected_output

                task = stage.removeprefix("compact_")
                items = (
                    payload.get("sources", [])
                    if task == "extraction"
                    else payload.get("requirements", [])
                )
                room = (
                    generation["max_output_tokens"]
                    - generation["thinking_config"]["thinking_budget"]
                )
                if expected_output(task, items) > min(
                    room, self.settings.compact_limits.max_expected_output_tokens
                ):
                    fail(
                        "output_budget",
                        "Expected structured output exceeds the configured planning budget.",
                    )
            if request.mode != "fixture" and not request.bypass_cache:
                cached = self.store.get_cache(key)
                if cached is not None:
                    try:
                        parsed = schema.model_validate_json(json.dumps(cached), strict=True)
                        if not validate(parsed):
                            raise ValueError("grounding failed")
                    except (ValueError, InferenceError):
                        self.invalidate(key)
                    else:
                        metric.provenance, metric.status = "cache", "success"
                        metric.cache_status = "hit"
                        return parsed, metric
            if request.mode == "cache_only":
                fail(
                    "cache_miss", "No validated cached response is available; no live request made."
                )
            if (
                stage.startswith("compact_") or reference_stage
            ) and estimate > self.settings.compact_limits.max_input_tokens:
                fail("input_budget", "Compact request exceeds approximate input-token budget.")
            if len(content) + len(system) > self.limits.max_input_characters:
                fail("input_budget", "Request exceeds the configured input-character budget.")
            if request.mode == "fixture":
                if self.fixtures is None:
                    fail("fixture_missing", "A labeled matching fixture set is required.")
                metric.provenance = "fixture_replay"
                metric.cache_status = "not_applicable"
                raw = json.dumps(self.fixtures(stage, payload), ensure_ascii=False)
            else:
                if (
                    stage.startswith("compact_") or reference_stage
                ) and not self.settings.compact_limits.live_enabled:
                    fail(
                        "live_validation_gate",
                        "Compact live validation is disabled pending explicit authorization.",
                    )
                if not request.authorize_live:
                    fail(
                        "live_not_authorized",
                        "Live inference requires explicit request authorization.",
                    )
                secret = self.settings.gemini_api_key.get_secret_value()
                if not secret or any(char.isspace() for char in secret):
                    fail(
                        "missing_credentials",
                        "A nonempty validly configured Gemini credential is required.",
                    )
                if any(
                    os.getenv(name)
                    for name in (
                        "GOOGLE_GEMINI_BASE_URL",
                        "GOOGLE_GENAI_USE_ENTERPRISE",
                        "GOOGLE_GENAI_USE_VERTEXAI",
                    )
                ):
                    fail(
                        "configuration_conflict",
                        "Conflicting SDK endpoint/backend overrides are set.",
                    )
                reason = self.store.reserve(
                    metric.request_id,
                    analysis_id,
                    stage,
                    metric.estimated_input_tokens + generation["max_output_tokens"],
                    request.max_requests,
                )
                if reason:
                    fail(
                        reason,
                        "Local admission control blocked this request; no provider call made.",
                    )
                metric.provenance = "live"
                configure_logging(self.settings.log_level)
                try:
                    with self.client_factory(
                        api_key=secret,
                        http_options=types.HttpOptions(
                            api_version="v1beta",
                            timeout=self.limits.timeout_seconds * 1000,
                            retry_options=types.HttpRetryOptions(attempts=1),
                        ),
                    ) as client:
                        response = client.models.generate_content(
                            model=self.settings.gemini_model,
                            contents=content,
                            config=types.GenerateContentConfig(
                                system_instruction=system, **generation
                            ),
                        )
                    metric.http_status = 200
                    # Stage 3E restricted diagnostic hook. Do not serialize the SDK response:
                    # only actual non-thought answer parts are eligible for bounded storage.
                    if self.candidate_sink is not None:
                        self.candidate_sink(stage, response, metric)
                    returned_model = response.model_version
                    if isinstance(returned_model, str) and re.fullmatch(
                        re.escape(self.settings.gemini_model) + r"(?:-\d{3})?", returned_model
                    ):
                        metric.returned_model = returned_model
                    usage = response.usage_metadata
                    for target, source in (
                        ("input_tokens", "prompt_token_count"),
                        ("output_tokens", "candidates_token_count"),
                        ("thinking_tokens", "thoughts_token_count"),
                        ("total_tokens", "total_token_count"),
                    ):
                        value = getattr(usage, source, None)
                        if isinstance(value, int) and value >= 0:
                            setattr(metric, target, value)
                    if returned_model and metric.returned_model is None:
                        fail(
                            "model_mismatch",
                            "Provider returned an unapproved model identity; response rejected.",
                        )
                    if (
                        stage.startswith("compact_") or reference_stage
                    ) and not metric.returned_model:
                        fail(
                            "model_identity_missing",
                            "Compact validation requires a verified Gemini 2.5 Flash "
                            "response identity.",
                        )
                    finishes = [
                        getattr(candidate.finish_reason, "value", str(candidate.finish_reason))
                        for candidate in response.candidates or []
                    ]
                    metric.finish_reasons = finishes
                    if any("MAX_TOKENS" in value for value in finishes):
                        fail(
                            "truncated_response",
                            "Provider output reached its token limit; not accepted.",
                        )
                    if (stage.startswith("compact_") or reference_stage) and (
                        len(finishes) != 1 or not finishes[0].endswith("STOP")
                    ):
                        fail(
                            "incomplete_response",
                            "Provider did not report one completed STOP candidate.",
                        )
                    if not response.text:
                        fail("empty_response", "Provider returned no usable text.")
                    raw = response.text
                except InferenceError:
                    raise
                except Exception as exc:
                    safe, category, retry = provider_error(exc, secret)
                    metric.http_status, metric.provider_status = safe["code"], safe["google_status"]
                    metric.retry_after_seconds = retry
                    if safe["code"] == 429:
                        self.store.set_cooldown(retry if retry is not None else 60)
                    fail(category, safe["message"])
            if len(raw.encode()) > self.limits.max_response_bytes:
                fail("response_size", "Structured response exceeds the configured byte limit.")
            try:
                parsed = schema.model_validate_json(raw, strict=True)
            except ValueError:
                fail(
                    "invalid_structured_response",
                    "Response JSON does not satisfy the required schema.",
                )
            if self.response_sink is not None:
                # Trusted optional audit hook: only complete, size/schema-checked JSON.
                # Truncated/malformed responses never reach this record-level recovery path.
                self.response_sink(stage, raw, metric)
            grounded = validate(parsed)
            metric.status = "success" if grounded else "partially_rejected"
            if grounded and metric.provenance == "live":
                self.store.put_cache(key, parsed.model_dump(mode="json"))
            return parsed, metric
        except InferenceError as exc:
            metric.error_category = metric.error_category or exc.category
            metric.message = metric.message or exc.message
            metric.status = "failed" if metric.provenance != "blocked" else "blocked"
            exc.metric = metric
            raise
        finally:
            metric.latency_seconds = round(perf_counter() - started, 3)
            self.store.record(metric, analysis_id)

    def invalidate(self, key):
        with self.store.connection() as db:
            db.execute("DELETE FROM cache WHERE key=?", (key,))
