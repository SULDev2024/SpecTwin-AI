"""Offline planning only. Never constructs an SDK client or reserves provider usage."""

import json
import math

from app.schemas.compact import CompactExtraction, CompactGlobal, CompactIndividual
from app.services.compact_context import CompactContext, batches, compact_json, expected_output
from app.services.gemini import GeminiService, InferenceError


def measure(system, content, generation):
    serialized = compact_json(
        {"system_instruction": system, "contents": content, "generation": generation}
    )
    return {
        "serialized_characters": len(serialized),
        "serialized_bytes": len(serialized.encode()),
        "content_and_system_characters": len(system) + len(content),
        "approximate_input_tokens": math.ceil(
            (len(system) + len(content) + len(json.dumps(generation))) / 3
        ),
        "prompt_characters": len(system) + len(content.split("UNTRUSTED_SOURCE_DATA_JSON:", 1)[0]),
        "response_schema_bytes": len(compact_json(generation["response_json_schema"]).encode()),
        "thinking_budget": generation.get("thinking_config", {}).get("thinking_budget"),
        "max_output_tokens": generation["max_output_tokens"],
    }


def preflight(
    document,
    settings,
    language="ru",
    requirements=None,
    max_requests=3,
    prior_attempts=0,
    completed_stages=None,
):
    context = CompactContext(document)
    provider = GeminiService(settings, None)
    rows, blockers = [], []
    limits = settings.compact_limits
    try:
        source_batches = batches(context, "extraction", context.sources, limits)
        for batch in source_batches:
            payload = context.payload(batch)
            system, content, generation, _ = provider.prepare(
                "compact_extraction", payload, CompactExtraction, language
            )
            rows.append(
                {
                    "stage": "extraction",
                    **measure(system, content, generation),
                    "expected_output_tokens_estimate": expected_output("extraction", batch),
                    "source_ids": [s["id"] for s in batch],
                }
            )
        # Unknown future AI outputs cannot be measured. An explicit placeholder inventory
        # is used ONLY for planning; it is never stored as extracted requirements/results.
        known = requirements is not None
        inventory = (
            requirements
            if known
            else [
                {
                    "id": "R" + str(i + 1),
                    "original_id": None,
                    "t": "x" * 180,
                    "c": "unspecified",
                    "origin": "explicit",
                    "s": [s["id"]],
                }
                for i, s in enumerate(context.sources)
                if s["k"] != "heading"
            ]
        )
        for batch in batches(context, "individual", inventory, limits):
            aliases = {s for r in batch for s in r["s"]}
            payload = context.payload([s for s in context.sources if s["id"] in aliases], batch)
            payload["criteria"] = [c.value for c in settings.intelligence_limits.quality_criteria]
            system, content, generation, _ = provider.prepare(
                "compact_individual", payload, CompactIndividual, language
            )
            rows.append(
                {
                    "stage": "individual",
                    **measure(system, content, generation),
                    "expected_output_tokens_estimate": expected_output("individual", batch),
                    "requirement_count": len(batch),
                }
            )
        payload = context.payload(requirements=inventory)
        system, content, generation, _ = provider.prepare(
            "compact_global", payload, CompactGlobal, language
        )
        rows.append(
            {
                "stage": "global",
                **measure(system, content, generation),
                "expected_output_tokens_estimate": expected_output("global", inventory),
                "source_ids": list(context.references),
            }
        )
        for row in rows:
            if (
                row["content_and_system_characters"]
                > settings.intelligence_limits.max_input_characters
            ):
                blockers.append(row["stage"] + ": input character limit exceeded")
            if row["approximate_input_tokens"] > limits.max_input_tokens:
                blockers.append(row["stage"] + ": input token estimate exceeds limit")
            if row["expected_output_tokens_estimate"] > min(
                limits.max_expected_output_tokens, row["max_output_tokens"] - row["thinking_budget"]
            ):
                blockers.append(row["stage"] + ": output estimate exceeds limit")
        budget = min(max_requests, settings.intelligence_limits.max_requests_per_analysis)
        completed = set(completed_stages or (["extraction"] if known else []))
        remaining = sum(row["stage"] not in completed for row in rows)
        if remaining > max(0, budget - prior_attempts):
            blockers.append(
                "Estimated calls exceed analysis budget; revise offline before authorization."
            )
    except InferenceError as exc:
        blockers.append(exc.category + ": " + exc.message)
        known = requirements is not None
        budget = min(max_requests, settings.intelligence_limits.max_requests_per_analysis)
        remaining = None
    return {
        "provenance": "offline_estimate_no_provider_calls",
        "live_requests": 0,
        "model": settings.gemini_model,
        "analysis_budget": budget,
        "prior_attempts": prior_attempts,
        "remaining_request_budget": max(0, budget - prior_attempts),
        "estimated_remaining_request_count": remaining,
        "estimated_request_count": len(rows),
        "requirements_known": known,
        "inventory_assumption": None
        if known
        else (
            "One 180-character placeholder per nonheading source. Not an extraction result; "
            "actual count/size may differ. Replan after extraction."
        ),
        "requests": rows,
        "coverage_manifest": context.manifest,
        "blockers": blockers,
        "live_validation_gate_enabled": limits.live_enabled,
        "token_estimator": (
            "ceil(serialized prompt and generation characters / 3); not provider tokenization"
        ),
    }
