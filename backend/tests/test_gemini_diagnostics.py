import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx2
import pytest
from app.core.config import Settings
from google import genai
from google.genai import errors, types

from scripts.gemini_diagnostics import (
    configuration_audit,
    error_details,
    run_gemini_probe,
    sanitize_message,
)

KEY = "synthetic-private-credential"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "GOOGLE_GENAI_API_VERSION",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def make_settings(key=KEY):
    return Settings(_env_file=None, gemini_api_key=key)


def sdk_factory(handler):
    def factory(**kwargs):
        kwargs["http_options"].client_args = {
            "transport": httpx2.MockTransport(handler),
            "trust_env": False,
        }
        return genai.Client(**kwargs)

    return factory


def test_successful_generation_and_minimal_wire_payload():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["x-goog-api-key"] == KEY
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path == "/v1/models/gemini-2.5-flash:generateContent"
        assert json.loads(request.content) == {
            "contents": [{"parts": [{"text": "Reply with OK."}], "role": "user"}]
        }
        return httpx2.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "OK"}], "role": "model"}}],
                "modelVersion": "gemini-2.5-flash",
                "usageMetadata": {
                    "promptTokenCount": 4,
                    "candidatesTokenCount": 1,
                    "totalTokenCount": 5,
                },
            },
        )

    result = run_gemini_probe(make_settings(), sdk_factory(handler))
    assert len(requests) == 1
    assert result["status"] == "PASS"
    assert result["authentication_verified"] is True
    assert result["returned_model"] == "gemini-2.5-flash"
    assert result["tokens"]["total_token_count"] == 5
    assert result["latency_seconds"] >= 0
    assert KEY not in json.dumps(result)


def test_missing_credentials_never_constructs_client():
    factory = MagicMock()
    result = run_gemini_probe(make_settings(""), factory)
    factory.assert_not_called()
    assert result["status"] == "FAIL"
    assert result["request_attempts"] == 0
    assert result["error"]["category"] == "configuration"


@pytest.mark.parametrize(
    "code,status,reason,category",
    [
        (400, "INVALID_ARGUMENT", None, "invalid_request"),
        (400, "INVALID_ARGUMENT", "API_KEY_INVALID", "invalid_credentials"),
        (401, "UNAUTHENTICATED", None, "invalid_credentials"),
        (403, "PERMISSION_DENIED", None, "permission"),
        (404, "NOT_FOUND", None, "model_availability"),
        (429, "RESOURCE_EXHAUSTED", "QUOTA_EXCEEDED", "rate_limit_or_quota"),
        (503, "UNAVAILABLE", None, "server"),
    ],
)
def test_google_errors_and_no_retries(code, status, reason, category):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(
            code,
            json={
                "error": {
                    "code": code,
                    "status": status,
                    "message": f"Request rejected. key={KEY}",
                    "details": [{"reason": reason, "metadata": {"secret": KEY}}],
                }
            },
        )

    result = run_gemini_probe(make_settings(), sdk_factory(handler))
    assert len(requests) == 1
    assert result["request_attempts"] == 1
    assert result["status"] == "FAIL"
    assert result["authentication_verified"] is False
    assert result["error"]["category"] == category
    assert result["error"]["code"] == code
    assert result["error"]["google_status"] == status
    assert result["error"]["google_reason"] == reason
    assert result["error"]["automatic_retry"] is False
    assert KEY not in json.dumps(result)


def test_network_error_does_not_leak_url_or_retry():
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx2.ConnectError("https://private.example/?key=" + KEY)

    result = run_gemini_probe(make_settings(), sdk_factory(handler))
    assert len(requests) == 1
    assert result["error"]["category"] == "network"
    assert KEY not in json.dumps(result)
    assert "private.example" not in json.dumps(result)


def test_secret_redaction(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "alternate-secret")
    message = (
        f"{KEY} https://example.test/?key={KEY} Authorization: Bearer private-header "
        "x-goog-api-key: other-header alternate-secret "
        "Unknown field thinking_config at generation_config."
    )
    exc = errors.ClientError(
        400,
        {
            "error": {
                "status": "INVALID_ARGUMENT",
                "message": message,
                "details": [{"metadata": {"headers": {"x-goog-api-key": KEY}}}],
            }
        },
    )
    result = error_details(exc, (KEY,))
    serialized = json.dumps(result)
    for secret in (KEY, "alternate-secret", "private-header", "other-header", "example.test"):
        assert secret not in serialized
    assert "Unknown field thinking_config" in result["message"]
    assert sanitize_message("a\nb\x00c") == "a b c"


def test_configuration_loading_from_another_working_directory(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"GEMINI_API_KEY={KEY}\nGEMINI_MODEL=gemini-2.5-flash\n")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    settings = Settings(_env_file=env)
    audit = configuration_audit(settings, env)
    assert audit["loaded_credential_matches_dotenv"] is True
    assert audit["credentials_have_whitespace"] is False
    assert audit["ready_for_probe"] is True
    assert KEY not in json.dumps(audit)


def test_configuration_conflicting_process_key(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"GEMINI_API_KEY={KEY}\n")
    monkeypatch.setenv("GEMINI_API_KEY", "different-private-key")
    audit = configuration_audit(Settings(_env_file=env), env)
    assert audit["ready_for_probe"] is False
    assert audit["conflicting_process_variables"] == ["GEMINI_API_KEY"]
    assert audit["loaded_credential_matches_dotenv"] is False
    assert "different-private-key" not in json.dumps(audit)


@pytest.mark.parametrize(
    "content",
    [
        'GEMINI_API_KEY=" synthetic key "\n',
        f"GEMINI_API_KEY={KEY}\nGEMINI_API_KEY={KEY}\n",
        'GEMINI_API_KEY="unterminated\n',
    ],
)
def test_configuration_rejects_malformed_key(tmp_path, content):
    env = tmp_path / ".env"
    env.write_text(content)
    assert configuration_audit(Settings(_env_file=env), env)["ready_for_probe"] is False


def test_original_optional_generation_parameters_are_serialized():
    """Offline evidence only; does not claim the server accepts/rejects the old payload."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}})

    with genai.Client(
        api_key=KEY,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1),
            client_args={"transport": httpx2.MockTransport(handler), "trust_env": False},
        ),
    ) as client:
        with pytest.raises(errors.ClientError):
            client.models.generate_content(
                model="gemini-2.5-flash",
                contents="Reply with OK.",
                config=types.GenerateContentConfig(
                    max_output_tokens=16, thinking_config=types.ThinkingConfig(thinking_budget=0)
                ),
            )
    payload = json.loads(seen[0].content)
    # Observed SDK 3.6.1 wire encoding; preserve this evidence, not an assumed casing.
    assert payload["generationConfig"]["thinkingConfig"] == {"thinking_budget": 0}
    assert payload["generationConfig"]["maxOutputTokens"] == 16


def test_empty_response_is_not_reported_as_success():
    client = MagicMock()
    client.__enter__.return_value = client
    client.models.generate_content.return_value = SimpleNamespace(
        text="",
        model_version="gemini-2.5-flash",
        usage_metadata=None,
    )
    result = run_gemini_probe(make_settings(), MagicMock(return_value=client))
    assert result["status"] == "FAIL"
    assert result["error"]["category"] == "response_validation"


def test_missing_credentials_never_initializes_sdk():
    factory = MagicMock()
    result = run_gemini_probe(make_settings(""), factory)
    factory.assert_not_called()
    assert result["status"] == "FAIL"
    assert result["request_attempts"] == 0
    assert result["error"]["category"] == "configuration"


@pytest.mark.parametrize(
    "code,status,reason,category",
    [
        (400, "INVALID_ARGUMENT", "API_KEY_INVALID", "invalid_credentials"),
        (401, "UNAUTHENTICATED", None, "invalid_credentials"),
        (403, "PERMISSION_DENIED", None, "permission"),
        (404, "NOT_FOUND", None, "model_availability"),
        (429, "RESOURCE_EXHAUSTED", "QUOTA_EXCEEDED", "rate_limit_or_quota"),
        (503, "UNAVAILABLE", None, "server"),
    ],
)
def test_error_categories(code, status, reason, category):
    exc = errors.APIError(
        code,
        {
            "error": {
                "status": status,
                "message": "Synthetic explanation",
                "details": [{"reason": reason}],
            }
        },
    )
    details = error_details(exc)
    assert details["category"] == category
    assert details["google_reason"] == reason
    assert details["google_status"] == status
    assert details["code"] == code
