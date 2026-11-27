"""Public source-only website gates: no provider and no private fixtures."""

from app.core.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient


def test_public_website_stays_offline_without_explicit_configuration(tmp_path):
    def forbidden(**kwargs):
        raise AssertionError("No provider may be constructed")

    settings = Settings(
        _env_file=None,
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "intelligence",
        website_submission_discovery=True,
    )
    client = TestClient(create_app(settings, ai_client_factory=forbidden))
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/workbench/local-runs").json() == []
    response = client.get(
        "/api/v1/workbench/workspaces/local",
        params={"run_id": "report_" + "a" * 32},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "run_not_found"
