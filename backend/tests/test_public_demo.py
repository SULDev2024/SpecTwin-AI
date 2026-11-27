"""Redistributable synthetic workflow and PDF compatibility checks without credentials."""

from app.api.workbench import archived
from app.core.config import Settings
from app.document_processing.engine import parse_document
from app.document_processing.pdf_support import reader, render_page
from app.integration.synthetic import run_synthetic
from app.storage.documents import DocumentRepository
from app.storage.intelligence import IntelligenceStore
from app.storage.reports import ReportStore


def test_public_synthetic_workflow_and_five_formats(tmp_path):
    settings = Settings(_env_file=None)
    documents = DocumentRepository(tmp_path / "documents", settings.document_limits)
    store = IntelligenceStore(tmp_path / "intelligence", settings.intelligence_limits)
    run = run_synthetic(documents, store, settings)
    assert run.live_requests == 0 and run.provenance == "synthetic_fixture"
    assert run.artifacts["analysis"] and run.artifacts["graph"] and run.artifacts["verification"]
    report = ReportStore(store.root / "reports").get(run.artifacts["report"][0])
    assert report.report.metadata.synthetic
    assert {f.format for f in report.manifest.output_files} == {"pdf", "json", "html", "md", "docx"}
    path = ReportStore(store.root / "reports").download(report.manifest.report_id, "pdf")
    assert len(reader(path).pages) > 0
    assert render_page(path).startswith(b"\x89PNG")


def test_independent_synthetic_archive_source():
    bundle = archived("synthetic")
    assert bundle.workspace.read_only and bundle.reports[0].metadata.synthetic
    assert bundle.verifications and bundle.simulations and bundle.passports and bundle.corrections


def test_new_pdf_version_and_measured_coordinates():
    from test_documents import pdf_bytes

    parsed = parse_document(pdf_bytes(), "synthetic.pdf")
    assert parsed.content.parser_version == "2.1.0"
    assert all(
        b.source.location.page == 1 and b.source.location.bbox for b in parsed.content.blocks
    )
