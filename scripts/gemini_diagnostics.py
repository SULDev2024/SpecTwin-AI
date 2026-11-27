"""Stage 1A diagnostics only: no production analysis or automatic retries."""

import hashlib
import os
import re
from importlib.metadata import version
from io import StringIO
from pathlib import Path
from time import perf_counter
from urllib.parse import quote

import httpx
import httpx2
from app.core.config import ROOT, Settings
from app.core.logging import configure_logging
from dotenv import dotenv_values
from dotenv.parser import parse_stream
from google import genai
from google.genai import errors, types

STATUSES = {
    "INVALID_ARGUMENT",
    "FAILED_PRECONDITION",
    "UNAUTHENTICATED",
    "PERMISSION_DENIED",
    "NOT_FOUND",
    "RESOURCE_EXHAUSTED",
    "INTERNAL",
    "UNAVAILABLE",
    "DEADLINE_EXCEEDED",
    "UNKNOWN",
    "OUT_OF_RANGE",
    "ABORTED",
    "CANCELLED",
    "UNIMPLEMENTED",
    "DATA_LOSS",
}
REASONS = {
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_ANDROID_APP_BLOCKED",
    "API_KEY_IOS_APP_BLOCKED",
    "SERVICE_DISABLED",
    "BILLING_DISABLED",
    "CONSUMER_INVALID",
    "RATE_LIMIT_EXCEEDED",
    "QUOTA_EXCEEDED",
    "MODEL_NOT_FOUND",
}


def sanitize_message(message, secrets=()):
    """Keep explanatory text, never headers, URLs, known secrets or token-like strings."""
    text = str(message) if isinstance(message, str) else ""
    sensitive = list(secrets) + [
        os.environ.get(name, "") for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    ]
    for secret in sensitive:
        if secret:
            for value in (secret, quote(secret, safe="")):
                text = text.replace(value, "[REDACTED]")
    text = re.sub(r"https?://\S+", "[URL REDACTED]", text, flags=re.I)
    text = re.sub(
        r"(?i)(authorization|x-goog-api-key|api[_ -]?key|access_token)"
        r"\s*[:=]\s*(?:bearer\s+)?[^\s,;]+",
        r"\1=[REDACTED]",
        text,
    )
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer [REDACTED]", text)
    text = re.sub(r"[A-Za-z0-9_.-]{32,}", "[TOKEN REDACTED]", text)
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return " ".join(text.split())[:1000]


def error_details(exc, secrets=()):
    """Only extract selected Google error fields, never str(exc), headers or raw details."""
    code = exc.code if isinstance(exc, errors.APIError) and isinstance(exc.code, int) else None
    status = exc.status if isinstance(exc, errors.APIError) and exc.status in STATUSES else None
    reason = None
    if isinstance(exc, errors.APIError) and isinstance(exc.details, dict):
        body = exc.details.get("error", exc.details)
        details = body.get("details", []) if isinstance(body, dict) else []
        for detail in details if isinstance(details, list) else []:
            if isinstance(detail, dict) and detail.get("reason") in REASONS:
                reason = detail["reason"]
                break
    message = sanitize_message(exc.message, secrets) if isinstance(exc, errors.APIError) else ""
    if reason in {"API_KEY_INVALID", "API_KEY_EXPIRED"} or code == 401:
        category = "invalid_credentials"
    elif code == 429 or status == "RESOURCE_EXHAUSTED":
        category = "rate_limit_or_quota"
    elif code == 403 or status == "PERMISSION_DENIED":
        category = "permission"
    elif code == 404 or reason == "MODEL_NOT_FOUND":
        category = "model_availability"
    elif code is not None and code >= 500:
        category = "server"
    elif code == 400:
        category = "invalid_request"
    elif isinstance(exc, (httpx.RequestError, httpx2.RequestError, ConnectionError, TimeoutError)):
        category = "network"
    else:
        category = "unexpected_error"
    return {
        "category": category,
        "code": code,
        "google_status": status,
        "google_reason": reason,
        "message": message
        or {
            "network": "Network connection or timeout failure; request details suppressed.",
            "unexpected_error": "Unexpected diagnostic failure; raw exception suppressed.",
        }.get(category, "Google returned an error without an explanatory message."),
        "authentication_verified": False,
        "automatic_retry": False,
    }


def configuration_audit(settings=None, env_path=None):
    """Return only booleans and names, never raw environment values or credentials."""
    env_path = Path(env_path) if env_path else ROOT / ".env"
    raw = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    parsed = dotenv_values(stream=StringIO(raw))
    bindings = list(parse_stream(StringIO(raw)))
    settings = settings if settings is not None else Settings()
    key = settings.gemini_api_key.get_secret_value()
    file_key = parsed.get("GEMINI_API_KEY") or ""
    process = {name.upper(): value for name, value in os.environ.items()}
    conflicts = [
        name
        for name, intended in (("GEMINI_API_KEY", file_key), ("GEMINI_MODEL", "gemini-2.5-flash"))
        if name in process and process[name] != intended
    ]
    sdk_overrides = [
        name
        for name in (
            "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_GENAI_USE_ENTERPRISE",
            "GOOGLE_GENAI_API_VERSION",
            "GOOGLE_GEMINI_BASE_URL",
            "GOOGLE_VERTEX_BASE_URL",
        )
        if process.get(name)
    ]
    valid_key = bool(key) and not any(char.isspace() for char in key)
    audit = {
        "env_file_is_project_root": env_path.resolve() == (ROOT / ".env").resolve(),
        "env_file_exists": env_path.is_file(),
        "env_parse_errors": any(item.error for item in bindings),
        "duplicate_key_entries": sum(item.key == "GEMINI_API_KEY" for item in bindings) > 1,
        "credentials_present": bool(key),
        "credentials_have_whitespace": bool(key) and not valid_key,
        "loaded_credential_matches_dotenv": bool(key) and key == file_key,
        "model": settings.gemini_model,
        "conflicting_process_variables": conflicts,
        "sdk_override_variables": sdk_overrides,
        "alternate_google_key_present": bool(process.get("GOOGLE_API_KEY")),
        "sdk_version": version("google-genai"),
    }
    audit["ready_for_probe"] = (
        valid_key
        and key == file_key
        and not conflicts
        and not sdk_overrides
        and not audit["env_parse_errors"]
        and not audit["duplicate_key_entries"]
        and settings.gemini_model == "gemini-2.5-flash"
    )
    return audit


def run_gemini_probe(settings=None, client_factory=None):
    """Exactly one generate_content call; transport attempts=1, no generation config."""
    started = perf_counter()
    settings = settings if settings is not None else Settings()
    key = settings.gemini_api_key.get_secret_value()
    result = {
        "status": "FAIL",
        "model": settings.gemini_model,
        "authentication_verified": False,
        "request_attempts": 0,
    }
    if not key or any(char.isspace() for char in key):
        result["error"] = {
            "category": "configuration",
            "code": None,
            "google_status": None,
            "message": "API credential is missing or contains whitespace; no request made.",
        }
    else:
        configure_logging(settings.log_level)
        try:
            factory = client_factory or genai.Client
            # Only transport safeguards differ from Client(api_key=key). No payload options.
            with factory(
                api_key=key,
                http_options=types.HttpOptions(
                    timeout=30000, retry_options=types.HttpRetryOptions(attempts=1)
                ),
            ) as client:
                result["request_attempts"] = 1
                response = client.models.generate_content(
                    model=settings.gemini_model, contents="Reply with OK."
                )
            result["http_status"] = 200
            result["authentication_verified"] = True
            result["nonempty_response"] = bool(response.text and response.text.strip())
            returned_model = response.model_version
            result["returned_model"] = (
                returned_model
                if isinstance(returned_model, str)
                and re.fullmatch(r"gemini-2\.5-flash(?:-[a-zA-Z0-9.-]+)?", returned_model)
                else None
            )
            usage = response.usage_metadata
            result["tokens"] = (
                {
                    name: getattr(usage, name)
                    for name in (
                        "prompt_token_count",
                        "candidates_token_count",
                        "thoughts_token_count",
                        "total_token_count",
                        "cached_content_token_count",
                    )
                    if isinstance(getattr(usage, name, None), int)
                }
                if usage
                else None
            )
            if result["nonempty_response"] and result["returned_model"]:
                result["status"] = "PASS"
            else:
                result["error"] = {
                    "category": "response_validation",
                    "message": (
                        "Successful HTTP response lacked text or expected model identification."
                    ),
                }
        except Exception as exc:
            result["error"] = error_details(exc, (key,))
    result["latency_seconds"] = round(perf_counter() - started, 3)
    return result


def audited_gemini_probe():
    path = ROOT / ".env"
    before = hashlib.sha256(path.read_bytes()).digest() if path.exists() else None
    settings = Settings()
    audit = configuration_audit(settings)
    if audit["ready_for_probe"]:
        result = run_gemini_probe(settings)
    else:
        result = {
            "status": "FAIL",
            "request_attempts": 0,
            "authentication_verified": False,
            "error": {"category": "configuration", "message": "Secure configuration audit failed."},
        }
    after = hashlib.sha256(path.read_bytes()).digest() if path.exists() else None
    result["configuration"] = audit
    result["env_file_unchanged"] = before == after
    return result
