"""Offline reporting contracts, real renderers and fail-closed retrieval."""

import json

import pytest
from app.cli import main
from app.core.config import Settings
from app.document_processing.common import DocumentError
from app.document_processing.pdf_support import reader
from app.reporting import renderers
from app.reporting.fixtures import seed_pilot, seed_synthetic
from app.reporting.security import sanitize
from app.reporting.service import ReportService
from app.schemas.reports import ReportConfiguration
from app.storage.intelligence import IntelligenceStore
from docx import Document
from fastapi.testclient import TestClient


@pytest.fixture
def pilot(tmp_path):
    store = IntelligenceStore(tmp_path / "working", Settings().intelligence_limits)
    documents, request = seed_pilot(store)
    return ReportService(documents, store, tmp_path / "reports"), request


def test_pilot_actual_counts_and_all_formats(pilot):
    service, request = pilot
    result = service.generate(request)
    r = result.report
    assert r.configuration == request.configuration
    assert len(r.requirements) == 10
    assert len(r.findings) == 7
    assert len(r.passports) == len(r.corrections) == 7
    assert r.coverage.supplied_source_blocks == 8
    assert r.coverage.total_source_blocks == 124
    assert not r.coverage.consistency_complete
    assert len(r.rejected) == 2
    assert result.manifest.actual_provider_attempts == 0
    assert {x.format for x in result.manifest.output_files} == {"pdf", "json", "html", "docx", "md"}
    identity = r.metadata.report_id
    data = json.loads(service.store.download(identity, "json").read_bytes())
    assert data["summary"] == r.summary.model_dump(mode="json")
    pdf = reader(service.store.download(identity, "pdf"))
    text = "\n".join(page.extract_text() for page in pdf.pages)
    assert "Отчет" in text and "Уточнения" in text
    assert len(pdf.pages) > 5
    assert all(page.mediabox.width < 600 and page.mediabox.height > 800 for page in pdf.pages)
    doc = Document(service.store.download(identity, "docx"))
    assert doc.tables and len(doc.paragraphs) > 20
    html = service.store.download(identity, "html").read_text(encoding="utf-8")
    assert 'lang="ru"' in html and "Content-Security-Policy" in html
    assert "<script" not in html and "https://cdn" not in html
    assert service.store.get(identity).report.summary == r.summary


def test_root_mismatch_fails_closed(pilot):
    service, request = pilot
    request.document_fingerprint = "0" * 64
    with pytest.raises(DocumentError):
        service.generate(request)


def test_optional_missing_and_document_only_are_explicit(pilot):
    service, request = pilot
    request.analysis_id = None
    request.graph_id = None
    request.verification_ids = []
    request.evidence_run_ids = []
    request.correction_ids = []
    request.simulation_ids = ["simulation_" + "0" * 32]
    request.configuration.formats = ["json"]
    r = service.generate(request).report
    assert r.coverage.semantic_requirements == 0
    assert r.coverage.individually_assessed == 0
    assert r.coverage.supplied_source_blocks == 0
    assert r.document.candidate_mapping
    assert r.limitations and not r.simulations


def test_immutable_generations_repeat_and_checksum(pilot):
    service, request = pilot
    request.configuration.formats = ["json"]
    first = service.generate(request)
    seed_pilot(service.intelligence)
    second = service.generate(request)
    assert first.report.metadata.report_id == second.report.metadata.report_id
    assert first.manifest.generation_id != second.manifest.generation_id
    identity = second.report.metadata.report_id
    with pytest.raises(DocumentError):
        service.store.download(identity, "../../.env")
    path = service.store.download(identity, "json")
    path.write_bytes(b"tampered")
    with pytest.raises(DocumentError):
        service.store.download(identity, "json")
    with pytest.raises(DocumentError):
        service.store.get("../.env")


def test_renderer_failure_keeps_other_formats(pilot, monkeypatch):
    service, request = pilot
    request.configuration.formats = ["pdf", "json"]

    def broken(*args):
        raise RuntimeError("private detail")

    monkeypatch.setattr(renderers, "pdf", broken)
    result = service.generate(request)
    assert result.manifest.report_status == "partial_render_failure"
    assert [x.format for x in result.manifest.output_files] == ["json"]
    assert "private detail" not in result.model_dump_json()


def test_escaping_redaction_and_limits(pilot):
    service, request = pilot
    request.configuration.formats = ["json"]
    r = service.generate(request).report
    r.sections[0].paragraphs.append('<script>alert("x")</script>')
    assert "&lt;script&gt;" in renderers.html(r, None)
    clean, count = sanitize({"secret-key": "secret-key C:\\Users\\Private\\file"}, ("secret-key",))
    assert count > 0 and "secret-key" not in json.dumps(clean)
    with pytest.raises(ValueError):
        ReportConfiguration(max_export_bytes=100_000_001)


def test_synthetic_separation_real_engines(tmp_path):
    store = IntelligenceStore(tmp_path / "working", Settings().intelligence_limits)
    documents, request = seed_synthetic(store)
    request.configuration = ReportConfiguration(synthetic_demo=True, formats=["json"])
    r = ReportService(documents, store, tmp_path / "reports").generate(request).report
    assert r.metadata.synthetic
    assert len(r.formal) == len(r.simulations) == len(r.corrections) == 1
    assert r.corrections[0].workspace.revalidation is not None
    request.analysis_id = None
    request.configuration.synthetic_demo = False
    request.correction_ids = []
    request.evidence_run_ids = []
    genuine = ReportService(documents, store, tmp_path / "genuine").generate(request).report
    assert not genuine.metadata.synthetic
    assert not genuine.simulations
    assert not genuine.formal


def test_cli_forbids_live_and_reports_failed_input(tmp_path):
    assert main(["analyze", "--live", "--output-dir", str(tmp_path)]) == 3
    assert (
        main(["analyze", str(tmp_path / "absent.txt"), "--output-dir", str(tmp_path / "out")]) == 1
    )


def test_reports_api_crud_download_and_validation(tmp_path):
    from app.main import create_app

    settings = Settings(
        document_storage_root=tmp_path / "documents",
        intelligence_storage_root=tmp_path / "intelligence",
    )
    with TestClient(create_app(settings)) as client:
        upload = client.post(
            "/api/v1/documents/upload",
            files={"file": ("test.txt", "REQ-1: Система сохраняет запись.".encode(), "text/plain")},
        )
        assert upload.status_code == 201
        document = upload.json()["document"]["content"]
        response = client.post(
            "/api/v1/reports",
            json={
                "document_id": document["document_id"],
                "document_fingerprint": document["fingerprint"],
                "configuration": {"formats": ["json", "html"]},
            },
        )
        assert response.status_code == 201, response.text
        identity = response.json()["report"]["metadata"]["report_id"]
        for suffix in ("", "/manifest", "/summary", "/download?format=json"):
            assert client.get("/api/v1/reports/" + identity + suffix).status_code == 200
        assert client.get("/api/v1/reports").status_code == 200
        assert client.get(f"/api/v1/reports/{identity}/download?format=exe").status_code == 422
        assert client.get(f"/api/v1/reports/{identity}/download?format=pdf").status_code == 404


def test_cli_cache_miss_and_future_plan_never_call_provider(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("REQ-1: Система должна сохранять запись.", encoding="utf-8")
    for mode in ("--cache-only", "--prepare-live"):
        output = tmp_path / mode.removeprefix("--")
        flags = ["--authorize-live", "--max-live-requests", "1"] if mode == "--prepare-live" else []
        code = main(
            ["analyze", str(source), mode, "--output-dir", str(output), "--formats", "json", *flags]
        )
        assert code == 2
        manifest = json.loads(next(output.glob("report_*/generation_*/manifest.json")).read_bytes())
        assert manifest["actual_provider_attempts"] == 0
        if mode == "--prepare-live":
            plan = json.loads(next(output.glob("future-live-plan-*.json")).read_bytes())
            assert not plan["effective_live_authorization"]
        else:
            report = json.loads(next(output.glob("report_*/generation_*/report.json")).read_bytes())
            assert (
                main(
                    [
                        "analyze",
                        str(source),
                        "--resume",
                        report["metadata"]["analysis_id"],
                        "--output-dir",
                        str(output),
                        "--formats",
                        "json",
                    ]
                )
                == 2
            )
