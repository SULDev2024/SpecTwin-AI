import os
import re
from urllib.parse import quote

import httpx
import httpx2
from google.genai import errors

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
