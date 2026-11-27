import logging

import pytest
from app.core.config import Settings
from app.core.logging import SafeFormatter
from app.main import create_app
from fastapi.testclient import TestClient
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from scripts.check_environment import CHECKS


def test_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=synthetic-secret\nAPP_ENV=test\n")
    settings = Settings(_env_file=env)
    assert settings.app_env == "test"
    assert settings.gemini_api_key.get_secret_value() == "synthetic-secret"
    assert settings.gemini_model == "gemini-2.5-flash"


def test_missing_credentials(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = Settings(_env_file=None)
    assert not settings.gemini_api_key.get_secret_value()
    assert TestClient(create_app(settings)).get("/health").status_code == 200


@given(st.text(min_size=8, alphabet="abcdefghijklmnopqrstuvwxyz0123456789"))
def test_secret_protection(secret):
    secret = "synthetic-key-" + secret
    settings = Settings(_env_file=None, gemini_api_key=secret)
    assert "gemini_api_key" not in settings.model_dump()
    assert secret not in repr(settings)
    assert secret not in settings.model_dump_json()


def test_model_restriction():
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, gemini_model="forbidden", gemini_api_key="synthetic-secret")
    assert "synthetic-secret" not in str(error.value)


def test_safe_logging():
    record = logging.LogRecord("spectwin", 40, "", 1, "synthetic-secret", (), None)
    assert "synthetic-secret" not in SafeFormatter().format(record)


def test_health():
    client = TestClient(create_app(Settings(_env_file=None, gemini_api_key="")))
    assert client.get("/health").json() == {"status": "ok"}


def test_status():
    client = TestClient(create_app(Settings(_env_file=None, gemini_api_key="synthetic-secret")))
    response = client.get("/api/v1/system/status")
    assert response.status_code == 200
    assert response.json() == {
        "stage": 3,
        "version": "0.3.0",
        "environment": "development",
        "model": "gemini-2.5-flash",
        "credentials_configured": True,
        "analysis_available": True,
    }
    assert "synthetic-secret" not in response.text


def test_exception_safety():
    app = create_app(Settings(_env_file=None, gemini_api_key=""))

    @app.get("/synthetic-error")
    def fail():
        raise RuntimeError("synthetic-secret")

    response = TestClient(app, raise_server_exceptions=False).get("/synthetic-error")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}


@pytest.mark.parametrize("name", CHECKS)
def test_technology(name):
    assert CHECKS[name]()
