"""Actual archive reads and isolated local integration never invoke a provider."""

import hashlib
from pathlib import Path

import pytest
from app.core.config import Settings
from app.main import create_app
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(tmp_path):
    def forbidden(**kwargs):
        raise AssertionError("No provider in workbench validation")

    return TestClient(
        create_app(
            Settings(
                _env_file=None,
                document_storage_root=tmp_path / "documents",
                intelligence_storage_root=tmp_path / "intelligence",
            ),
            ai_client_factory=forbidden,
        )
    )


def test_pilot_read_only_actual_counts(client):
    env_path = ROOT / ".env"
    before = hashlib.sha256(env_path.read_bytes()).hexdigest() if env_path.exists() else None
    response = client.get("/api/v1/workbench/workspaces/pilot")
    assert response.status_code == 200
    data = response.json()
    assert data["workspace"]["read_only"]
    assert len(data["analysis"]["requirements"]) == 10
    assert len(data["analysis"]["assessments"]) == 10
    assert len(data["analysis"]["findings"]) == 7
    assert len(data["corrections"]) == 7
    assert all(not w["approval"] and not w["revision"] for w in data["corrections"])
    assert data["reports"][0]["coverage"]["supplied_source_blocks"] == 8
    assert not data["live_execution_enabled"]
    after = hashlib.sha256(env_path.read_bytes()).hexdigest() if env_path.exists() else None
    assert after == before


def test_archived_download_and_cross_workspace_rejection(client):
    data = client.get("/api/v1/workbench/workspaces/pilot").json()
    identity = data["reports"][0]["metadata"]["report_id"]
    path = f"/api/v1/workbench/workspaces/pilot/reports/{identity}/download"
    result = client.get(path + "?format=pdf")
    assert result.status_code == 200 and result.content.startswith(b"%PDF")
    preview = client.get(path.replace("/download", "/preview") + "?page=1")
    assert preview.status_code == 200 and preview.content.startswith(b"\x89PNG")
    assert client.get(path.replace("/download", "/preview") + "?page=999").status_code == 404
    assert client.get(path + "?format=exe").status_code == 422
    assert client.get(path.replace("/pilot/", "/synthetic/")).status_code == 404
    correction = data["corrections"][0]["correction_id"]
    assert (
        client.post(
            f"/api/v1/corrections/{correction}/apply", json={"expected_sequence": 1}
        ).status_code
        == 404
    )


def test_local_upload_scope_and_unknown_workspace(client):
    assert client.get("/api/v1/workbench/workspaces/unknown").status_code == 422
    assert client.get("/api/v1/workbench/workspaces/local").json()["documents"] == []
    uploaded = client.post(
        "/api/v1/documents/upload",
        files={
            "file": ("synthetic.txt", b"REQ-1: Store a test event within 5 seconds.", "text/plain")
        },
    ).json()["document"]
    identity = uploaded["content"]["document_id"]
    data = client.get("/api/v1/workbench/workspaces/local?document_id=" + identity).json()
    assert data["document"]["content"]["document_id"] == identity
    assert data["analysis"] is None and data["reports"] == []
    assert data["verifications"] == data["simulations"] == []


def test_synthetic_has_real_separate_execution_snapshots(client):
    data = client.get("/api/v1/workbench/workspaces/synthetic").json()
    assert data["workspace"]["provenance"] == "synthetic_fixture"
    assert len(data["simulations"]) == len(data["verifications"]) == 1
    assert data["reports"][0]["metadata"]["synthetic"]


def test_stage11_entry_rejects_live_before_provider_and_bounds_body():
    from app.workbench_main import app

    with TestClient(app) as local:
        response = local.post(
            "/api/v1/investigations", json={"mode": "live", "authorize_live": True}
        )
        assert response.status_code == 403
        assert response.json()["code"] == "stage11_live_disabled"
        assert local.post("/api/v1/analyses", content=b"x" * 1_000_001).status_code == 413


def test_unrelated_stale_evidence_does_not_block_other_documents(tmp_path):
    from app.corrections.fixtures import fixture

    settings = Settings(
        _env_file=None,
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "intelligence",
    )
    parsed, _, _, _ = fixture(settings.intelligence_storage_root, "ambiguity")
    directory = settings.document_storage_root / parsed.content.document_id
    directory.mkdir(parents=True)
    (directory / "parsed.json").write_text(parsed.model_dump_json(), encoding="utf-8")
    # Deliberately omit original bytes: freshness must fail only for this evidence context.
    with TestClient(create_app(settings)) as local:
        other = local.post(
            "/api/v1/documents/upload",
            files={"file": ("other.txt", b"REQ-OTHER: Store a synthetic event.", "text/plain")},
        ).json()["document"]["content"]["document_id"]
        assert (
            local.get("/api/v1/workbench/workspaces/local?document_id=" + other).status_code == 200
        )
        response = local.get(
            "/api/v1/workbench/workspaces/local?document_id=" + parsed.content.document_id
        )
        assert response.status_code == 200
        assert response.json()["passports"] == []
        assert any("source_bytes_mismatch" in s for s in response.json()["limitations"])
