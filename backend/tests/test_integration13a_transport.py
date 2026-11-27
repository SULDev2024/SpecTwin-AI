"""Official SDK serialization intercepted by MockTransport: ZERO external traffic."""

import json

import httpx2
import pytest
from app.schemas.integration import FormalizationResponse
from app.services.gemini import InferenceError
from google import genai
from test_compact import compact as compact


@pytest.mark.parametrize("status", [400, 429, 503])
def test_formalization_sdk_error_has_one_intercepted_attempt_no_retry(compact, status):
    h = compact
    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        assert request.url.path.endswith("/models/gemini-2.5-flash:generateContent")
        return httpx2.Response(
            status,
            json={
                "error": {
                    "code": status,
                    "status": "UNAVAILABLE"
                    if status == 503
                    else "RESOURCE_EXHAUSTED"
                    if status == 429
                    else "INVALID_ARGUMENT",
                    "message": "SYNTHETIC intercepted failure",
                }
            },
        )

    def factory(**kwargs):
        assert kwargs["http_options"].retry_options.attempts == 1
        kwargs["http_options"].client_args = {"transport": httpx2.MockTransport(handle)}
        return genai.Client(**kwargs)

    h.gemini.client_factory = factory
    with pytest.raises(InferenceError) as caught:
        h.gemini.request(
            h.parsed.content,
            "formalization_candidates",
            {"requirements": []},
            FormalizationResponse,
            h.request,
            "formalization_" + "1" * 32,
            lambda response: True,
        )
    assert len(bodies) == 1
    assert caught.value.metric.http_status == status
    assert caught.value.metric.total_tokens is None
    assert not h.store.inspect_cache()


def test_missing_credentials_fail_before_client_construction(compact):
    from pydantic import SecretStr

    h = compact
    h.settings.gemini_api_key = SecretStr("")
    h.gemini.client_factory = lambda **kwargs: pytest.fail("provider constructed")
    with pytest.raises(InferenceError) as caught:
        h.gemini.request(
            h.parsed.content,
            "formalization_candidates",
            {},
            FormalizationResponse,
            h.request,
            "formalization_" + "2" * 32,
            lambda response: True,
        )
    assert caught.value.category == "missing_credentials"
    assert caught.value.metric.provenance == "blocked"


def test_truncated_formalization_is_not_admitted(compact):
    from unittest.mock import MagicMock

    from test_compact import response

    h = compact
    client = MagicMock()
    client.__enter__.return_value = client
    client.models.generate_content.return_value = response(
        {"rules": [], "unsupported": []}, finish="MAX_TOKENS"
    )
    h.gemini.client_factory = MagicMock(return_value=client)
    with pytest.raises(InferenceError) as caught:
        h.gemini.request(
            h.parsed.content,
            "formalization_candidates",
            {},
            FormalizationResponse,
            h.request,
            "formalization_" + "3" * 32,
            lambda response: pytest.fail("truncated response admitted"),
        )
    assert caught.value.category == "truncated_response"
    assert client.models.generate_content.call_count == 1
    assert not h.store.inspect_cache()
