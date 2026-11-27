import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from app.api.documents import UploadBodyLimit
from app.core.config import Settings
from app.document_processing.cli import main as cli
from app.document_processing.common import DocumentError, normalize
from app.document_processing.engine import parse_document
from app.document_processing.evidence import (
    all_references,
    retrieve_evidence,
    validate_reference,
)
from app.main import create_app
from app.schemas.documents import ParsingSettings
from app.storage.documents import DocumentRepository
from docx import Document
from fastapi.testclient import TestClient
from google import genai
from hypothesis import given
from hypothesis import strategies as st
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def no_gemini(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Document processing must never initialize a Gemini client")

    monkeypatch.setattr(genai, "Client", forbidden)


def pdf_bytes(
    pages=("REQ-001 The system must preserve customer data.",),
    *,
    columns=False,
    table=False,
    encrypt=False,
):
    buffer = io.BytesIO()
    pdfmetrics.registerFont(
        TTFont("Fixture", str(ROOT / "backend/app/reporting/fonts/NotoSans-Regular.ttf"))
    )
    canvas = Canvas(buffer, pagesize=(595, 842), bottomup=0)
    for text in pages:
        canvas.setFont("Fixture", 11)
        if text is None:
            canvas.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 40, 40, 460, 660)
        else:
            canvas.drawString(45, 60, text)
        if columns:
            for x, label in ((45, "LEFT"), (335, "RIGHT")):
                for i, y in enumerate((130, 190)):
                    canvas.drawString(x, y, f"{label} {i + 1} requirement body")
        if table:
            for x in (40, 180, 320):
                canvas.line(x, 250, x, 330)
            for y in (250, 290, 330):
                canvas.line(40, y, 320, y)
            for x, y, value in [
                (50, 275, "Identifier"),
                (190, 275, "Value"),
                (50, 315, "REQ-002"),
                (190, 315, "100 KZT"),
            ]:
                canvas.drawString(x, y, value)
        canvas.showPage()
    canvas.save()
    data = buffer.getvalue()
    if encrypt:
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
        writer.encrypt("synthetic-user", "synthetic-owner", algorithm="AES-256")
        result = io.BytesIO()
        writer.write(result)
        data = result.getvalue()
    return data


def docx_bytes(*, unsupported=False):
    document = Document()
    document.add_heading("Requirements / Требования", 1)
    document.add_paragraph("FR-001 The bank must preserve 1 000 KZT.")
    table = document.add_table(rows=2, cols=2)
    for cell, text in zip(
        [c for row in table.rows for c in row.cells],
        ["ID", "Rule", "BR-01", "Система должна сохранить 5,25 ₸."],
    ):
        cell.text = text
    document.add_paragraph("After the table.")
    document.add_paragraph("Customer requirement", style="List Bullet")
    if unsupported:
        document.sections[0].header.paragraphs[0].text = "Unextracted header requirement"
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def test_markdown_structure_multilingual_and_complete_source():
    text = (
        "# Требования\r\n\r\n## API\r\n- **Ф-1.** Система должна сохранить 5,25 ₸.\r\n"
        "  Пояснение без изменений.\r\n  - Nested must keep `GET /alerts`.\r\n\r\n"
        "| ID | Value |\r\n| --- | --- |\r\n| FR-002 | `A|B` |\r\n\r\n"
        '```json\r\n{"REQ-999": "must not be a requirement"}\r\n```\r\n'
    )
    document = parse_document(text.encode(), "mixed.md").content
    assert "".join(block.original_text for block in document.blocks) == text
    assert [section.title for section in document.sections] == ["Требования", "API"]
    assert document.sections[1].parent_id == document.sections[0].section_id
    assert {block.list_level for block in document.blocks if block.kind == "list_item"} == {1, 2}
    assert any("GET /alerts" in block.inline_code for block in document.blocks)
    assert [cell.text for cell in document.tables[0].rows[1].cells] == ["FR-002", "`A|B`"]
    assert {r.explicit_id for r in document.requirements if r.explicit_id} == {"Ф-1", "FR-002"}
    first = next(r for r in document.requirements if r.explicit_id == "Ф-1")
    assert "Пояснение без изменений." in first.original_text
    assert first.sources[0].location.line_start == 4
    assert "5,25 ₸" in first.normalized_text
    code = next(block for block in document.blocks if block.kind == "code")
    assert '{"REQ-999"' in code.normalized_text
    for ref in all_references(document):
        assert validate_reference(document, ref) == ref.quote


def test_plain_text_lines_and_multiline_id():
    raw = "REQ-001\nThe system must not remove data.\n\nФ-2\nСистема должна сохранить данные.\n"
    document = parse_document(raw.encode(), "input.txt").content
    assert "".join(b.original_text for b in document.blocks) == raw
    assert [r.explicit_id for r in document.requirements] == ["REQ-001", "Ф-2"]
    assert document.requirements[1].sources[0].location.line_start == 4
    assert "must not" in document.requirements[0].normalized_text


@pytest.mark.parametrize(
    "encoding,bom", [("utf-8", False), ("utf-8", True), ("cp1251", False), ("koi8-r", False)]
)
def test_explicit_cyrillic_encodings(encoding, bom):
    text = "Ф-1 Система должна сохранить число 100,50."
    data = (b"\xef\xbb\xbf" if bom else b"") + text.encode(encoding)
    settings = ParsingSettings(text_encoding="auto" if encoding == "utf-8" else encoding)
    document = parse_document(data, "encoded.txt", settings).content
    assert document.blocks[0].original_text == text
    assert document.requirements[0].explicit_id == "Ф-1"


def test_decode_failure_no_silent_replacement():
    with pytest.raises(DocumentError, match="decoding failed"):
        parse_document("Требования".encode("cp1251"), "bad.txt")


@pytest.mark.parametrize(
    "name,data,code",
    [
        ("empty.txt", b"", "empty_file"),
        ("empty.md", b" \n\t", "empty_text"),
        ("input.exe", b"text", "unsupported_format"),
        ("input.pdf", b"not PDF", "format_mismatch"),
        ("input.docx", b"text", "format_mismatch"),
        ("input.txt", b"%PDF-1.7", "format_mismatch"),
        ("input.md", b"\x89PNG\r\n", "format_mismatch"),
        ("input.txt", b"abc\x00def", "binary_text"),
        ("broken.pdf", b"%PDF-1.7\ninvalid", "corrupt_pdf"),
        ("broken.docx", b"PK\x03\x04broken", "corrupt_docx"),
    ],
)
def test_reject_bad_documents(name, data, code):
    with pytest.raises(DocumentError) as error:
        parse_document(data, name)
    assert error.value.code == code


def test_encrypted_pdf_rejected():
    with pytest.raises(DocumentError) as error:
        parse_document(pdf_bytes(encrypt=True), "encrypted.pdf")
    assert error.value.code == "encrypted_pdf"


def test_encrypted_pdf_with_empty_user_password_is_also_rejected():
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf_bytes())))
    writer.encrypt("", "synthetic-owner", algorithm="AES-256")
    output = io.BytesIO()
    writer.write(output)
    data = output.getvalue()
    with pytest.raises(DocumentError) as error:
        parse_document(data, "encrypted.pdf")
    assert error.value.code == "encrypted_pdf"


def test_pdf_pages_text_and_bounding_boxes():
    data = pdf_bytes(("Ф-1 Система должна сохранить 100 KZT.", "REQ-002 Must preserve 25.50 KZT."))
    document = parse_document(data, "mixed.pdf").content
    assert document.status == "complete"
    assert [page.number for page in document.pages] == [1, 2]
    assert {r.explicit_id for r in document.requirements} == {"Ф-1", "REQ-002"}
    assert document.requirements[1].sources[0].location.page == 2
    for block in document.blocks:
        x0, y0, x1, y1 = block.source.location.bbox
        assert 0 <= x0 < x1 <= document.pages[0].width
        assert 0 <= y0 < y1 <= document.pages[0].height
    refs = [document.blocks[0].source, document.blocks[1].source]
    result = retrieve_evidence(document, refs)
    assert "Система" in result.original_text and "25.50" in result.original_text
    assert [ref.location.page for ref in result.sources] == [1, 2]


def test_pdf_column_order_is_explicitly_heuristic():
    document = parse_document(pdf_bytes(columns=True), "columns.pdf").content
    texts = [b.original_text for b in document.blocks]
    left = [i for i, text in enumerate(texts) if "LEFT" in text]
    right = [i for i, text in enumerate(texts) if "RIGHT" in text]
    assert len(left) == len(right) == 2
    assert max(left) < min(right)
    assert any(w.code == "PDF_COLUMN_ORDER_HEURISTIC" for w in document.warnings)


def test_pdf_table_cells_retrievable():
    document = parse_document(pdf_bytes(table=True), "table.pdf").content
    assert len(document.tables) == 1
    table = document.tables[0]
    assert len(table.rows) == 2
    cell = table.rows[1].cells[1]
    assert cell.text == "100 KZT"
    assert cell.source.location.page == 1 and cell.source.location.row == 2
    assert cell.source.location.cell == 2 and cell.source.location.bbox is not None
    assert retrieve_evidence(document, [cell.source]).original_text == "100 KZT"


@pytest.mark.parametrize(
    "pages,status,count",
    [
        ((None,), "failed", 1),
        ((None, "REQ-1 Must preserve all records."), "partial", 1),
        ((None, None), "failed", 2),
    ],
)
def test_image_only_and_mixed_pdfs(pages, status, count):
    document = parse_document(pdf_bytes(pages), "scanned.pdf").content
    assert document.status == status
    assert len([w for w in document.warnings if w.code == "OCR_REQUIRED"]) == count
    assert sum(page.ocr_required for page in document.pages) == count
    assert all("OCR" not in b.original_text for b in document.blocks)
    if status == "failed":
        assert document.blocks == [] and document.chunks == []


def test_docx_order_and_true_references():
    document = parse_document(docx_bytes(), "input.docx").content
    assert [b.kind for b in document.blocks] == [
        "heading",
        "paragraph",
        "table",
        "paragraph",
        "list_item",
    ]
    assert document.blocks[3].source.location.paragraph == 3
    assert document.blocks[1].source.location.paragraph == 2
    assert all(ref.location.page is None for ref in all_references(document))
    assert document.sections[0].title == "Requirements / Требования"
    cell = document.tables[0].rows[1].cells[1]
    assert cell.source.location.table == 1 and cell.source.location.row == 2
    assert cell.source.location.cell == 2
    assert retrieve_evidence(document, [cell.source]).original_text == cell.text
    assert {r.explicit_id for r in document.requirements if r.explicit_id} == {"FR-001", "BR-01"}


def test_docx_unsupported_content_is_partial():
    document = parse_document(docx_bytes(unsupported=True), "header.docx").content
    assert document.status == "partial"
    assert any(w.code == "DOCX_UNSUPPORTED_CONTENT" for w in document.warnings)


def malicious_docx(member, payload=b"<xml/>", compression=zipfile.ZIP_STORED):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
        entry = zipfile.ZipInfo("placeholder.xml")
        entry.filename = member  # Preserve intentionally unsafe paths in the test ZIP.
        entry.compress_type = compression
        archive.writestr(entry, payload)
    return stream.getvalue()


@pytest.mark.parametrize(
    "member",
    [
        "../escape.xml",
        "/absolute.xml",
        "word/../../escape.xml",
        "C:/escape.xml",
        "word\\escape.xml",
    ],
)
def test_docx_archive_traversal(member):
    with pytest.raises(DocumentError) as error:
        parse_document(malicious_docx(member), "unsafe.docx")
    assert error.value.code == "unsafe_archive"


def test_docx_bomb_ratio():
    data = malicious_docx("word/padding.xml", b"A" * 100000, zipfile.ZIP_DEFLATED)
    with pytest.raises(DocumentError) as error:
        parse_document(data, "bomb.docx")
    assert error.value.code == "archive_ratio"


def test_docx_xml_entities():
    data = malicious_docx("word/evil.xml", b'<!DOCTYPE x [<!ENTITY e SYSTEM "file:///x">]><x/>')
    with pytest.raises(DocumentError) as error:
        parse_document(data, "entities.docx")
    assert error.value.code == "unsafe_xml"


@pytest.mark.parametrize(
    "settings,filename,data,code",
    [
        ({"max_file_bytes": 3}, "large.txt", b"text", "file_too_large"),
        ({"max_characters": 3}, "large.txt", b"text", "character_limit"),
        ({"max_blocks": 1}, "large.md", b"# Title\n\nBody\n", "block_limit"),
        ({"max_cells": 1}, "large.md", b"| A | B |\n| --- | --- |\n| 1 | 2 |\n", "cell_limit"),
    ],
)
def test_processing_limits(settings, filename, data, code):
    with pytest.raises(DocumentError) as error:
        parse_document(data, filename, ParsingSettings(**settings))
    assert error.value.code == code


def test_pdf_page_limit():
    with pytest.raises(DocumentError) as error:
        parse_document(
            pdf_bytes(("First page requirement.", "Second page requirement.")),
            "pages.pdf",
            ParsingSettings(max_pages=1),
        )
    assert error.value.code == "page_limit"


def test_docx_archive_size_and_member_limits():
    for settings in (ParsingSettings(max_archive_members=2), ParsingSettings(max_archive_bytes=2)):
        with pytest.raises(DocumentError) as error:
            parse_document(docx_bytes(), "large.docx", settings)
        assert error.value.code == "archive_limit"


def test_evidence_exact_normalized_and_tampering():
    document = parse_document("REQ-1 Не\u00a0удалять 5,25 ₸.\r\n".encode(), "evidence.txt").content
    source = document.blocks[0].source
    assert retrieve_evidence(document, [source], source.quote).match == "exact"
    normalized = normalize(source.quote)
    assert (
        retrieve_evidence(document, [source], normalized, normalized_match=True).match
        == "normalized"
    )
    with pytest.raises(DocumentError, match="does not match"):
        retrieve_evidence(document, [source], normalized)
    for changes in (
        {"quote": "invented"},
        {"document_id": "wrong"},
        {"source_id": "wrong"},
        {"end": 99999},
        {"location": source.location.model_copy(update={"page": 999})},
    ):
        with pytest.raises(DocumentError):
            validate_reference(document, source.model_copy(update=changes))


def test_cross_block_id_association():
    document = parse_document(b"REQ-001\n\nThe bank must preserve data.\n", "id.md").content
    requirement = document.requirements[0]
    assert len(requirement.sources) == 2
    result = retrieve_evidence(document, requirement.sources, requirement.original_text)
    assert result.match == "exact"
    assert "The bank must preserve data." in result.original_text


@pytest.mark.parametrize(
    "identifier", ["F-1", "F-2", "FR-001", "NFR-001", "REQ-001", "BR-01", "AC-01", "Ф-1", "НФТ-01"]
)
def test_explicit_identifiers(identifier):
    content = parse_document(
        (identifier + " The system must keep text.").encode(), "id.txt"
    ).content
    assert len(content.requirements) == 1
    candidate = content.requirements[0]
    assert candidate.classification == "explicit_identifier" and candidate.explicit_id == identifier


def test_duplicates_and_heuristics_not_confirmed_requirements():
    raw = (
        "# Requirements\n- Must preserve history.\n- Настройки должны сохраняться.\n\n"
        "FR-1 First rule.\n\nFR-1 Duplicate rule.\n\n# Installation\n"
        "1. Open directory.\n2. Copy file.\n\n```text\nREQ-999 Must not be extracted.\n```\n"
    )
    content = parse_document(raw.encode(), "requirements.md").content
    assert [r.explicit_id for r in content.requirements if r.explicit_id] == ["FR-1", "FR-1"]
    assert content.statistics.unique_explicit_ids == 1
    assert content.statistics.heuristic_candidates == 2
    assert any(w.code == "DUPLICATE_REQUIREMENT_ID" for w in content.warnings)
    assert all("Open directory" not in r.original_text for r in content.requirements)
    assert all("REQ-999" not in r.original_text for r in content.requirements)
    assert content.statistics.unclassified_blocks > 0


@given(st.text(alphabet="АБВабв0123.,₸$€!=<>/:- \t\n\r", min_size=1, max_size=100))
def test_normalization_preserves_nonwhitespace_symbols(text):
    assert "".join(normalize(text).split()) == "".join(text.split())


def test_normalization_unicode_negation_json():
    text = "Не\u00a0удалять 1 000,25 ₸ до 2026-11-26 23:58; GET /alerts >= 5; е\u0308."
    result = normalize(text)
    for part in ["Не удалять", "1 000,25 ₸", "2026-11-26", "23:58", "GET /alerts >= 5", "ё"]:
        assert part in result
    assert normalize(' {\n  "not": false, "x": 1.25\n}', code=True).startswith(' {\n  "not"')


def test_chunk_determinism_coverage_and_oversized_blocks():
    text = "# A\nREQ-1 " + ("The system must preserve 25.50 KZT. " * 30) + "\n\n# B\nEnd.\n"
    settings = ParsingSettings(chunk_characters=160, overlap_characters=25)
    first = parse_document(text.encode(), "same.md", settings)
    second = parse_document(text.encode(), "alias.md", settings)
    assert first.content == second.content
    assert first.metadata.original_filename != second.metadata.original_filename
    assert len(first.content.chunks) > 2
    assert all(len(chunk.original_text) <= 160 for chunk in first.content.chunks)
    for block in first.content.blocks:
        intervals = [
            (ref.start, ref.end)
            for chunk in first.content.chunks
            for ref in chunk.sources
            if ref.block_id == block.block_id
        ]
        covered = set(i for a, b in intervals for i in range(a, b))
        assert covered == set(range(len(block.original_text)))
    for chunk in first.content.chunks:
        assert chunk.original_text == "\n".join(ref.quote for ref in chunk.sources)
        assert chunk.approximate_tokens > 0
        for ref in chunk.sources:
            validate_reference(first.content, ref)
    assert first.content.fingerprint == hashlib.sha256(text.encode()).hexdigest()
    different = parse_document(
        text.encode(), "same.md", ParsingSettings(chunk_characters=160, overlap_characters=0)
    ).content
    assert different.document_id != first.content.document_id


def test_overlap_without_duplicate_only_chunks():
    text = "\n\n".join("Paragraph " + str(i) + " must retain context." for i in range(10))
    document = parse_document(
        text.encode(), "overlap.txt", ParsingSettings(chunk_characters=120, overlap_characters=30)
    ).content
    assert any(chunk.overlap_characters > 0 for chunk in document.chunks[1:])
    assert all(chunk.overlap_characters < len(chunk.original_text) for chunk in document.chunks)


@pytest.mark.parametrize(
    "filename",
    [
        "../escape.txt",
        "..\\escape.txt",
        "C:\\escape.txt",
        "/escape.txt",
        "name:stream.txt",
        "bad\x00.txt",
    ],
)
def test_storage_filename_traversal(tmp_path, filename):
    repository = DocumentRepository(tmp_path / "repository")
    with pytest.raises(DocumentError) as error:
        repository.ingest(b"Public synthetic text", filename)
    assert error.value.code == "unsafe_filename"
    assert not (tmp_path / "repository").exists()


def test_duplicate_uploads_and_filename_collisions(tmp_path):
    repository = DocumentRepository(tmp_path)
    first = repository.ingest(b"REQ-1 Synthetic content.", "same.txt")
    second = repository.ingest(b"REQ-1 Synthetic content.", "alias.txt")
    other = repository.ingest(b"REQ-2 Other synthetic content.", "same.txt")
    assert first.reused is False and second.reused is True
    assert second.document.content == first.document.content
    assert second.submitted_filename == "alias.txt"
    assert other.document.content.document_id != first.document.content.document_id
    assert len(repository.list()) == 2
    for doc in (first.document, other.document):
        directory = tmp_path / doc.content.document_id
        assert (directory / "original.txt").is_file() and (directory / "parsed.json").is_file()
    ref = first.document.content.blocks[0].source
    assert (
        repository.evidence(first.document.content.document_id, ref.source_id).original_text
        == ref.quote
    )


def test_atomic_storage_failure_has_no_partial_document(tmp_path, monkeypatch):
    repository = DocumentRepository(tmp_path)

    def fail(*args):
        raise OSError("Synthetic rename failure")

    monkeypatch.setattr("app.storage.documents.os.rename", fail)
    with pytest.raises(OSError):
        repository.ingest(b"REQ-1 Synthetic data.", "input.txt")
    assert list(tmp_path.iterdir()) == []


def test_concurrent_duplicate_ingestion(tmp_path):
    repository = DocumentRepository(tmp_path)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(
            pool.map(lambda _: repository.ingest(b"REQ-1 Same data.", "same.txt"), range(3))
        )
    assert sum(not result.reused for result in results) == 1
    assert len(repository.list()) == 1


@pytest.fixture
def client(tmp_path):
    return TestClient(
        create_app(
            Settings(
                _env_file=None, gemini_api_key="", document_storage_root=tmp_path / "repository"
            )
        )
    )


def test_api_all_endpoints_and_evidence(client):
    response = client.post(
        "/api/v1/documents/upload",
        files={"file": ("api.md", b"# API\n\nREQ-1 Must preserve history.\n", "text/markdown")},
    )
    assert response.status_code == 201, response.text
    document = response.json()["document"]["content"]
    doc_id = document["document_id"]
    assert client.get("/api/v1/documents").json()[0]["document_id"] == doc_id
    assert client.get("/api/v1/documents/" + doc_id).json()["content"] == document
    for endpoint in ("sections", "requirements", "chunks"):
        assert client.get(f"/api/v1/documents/{doc_id}/{endpoint}").json() == document[endpoint]
    source = document["requirements"][0]["sources"][0]
    evidence = client.get(f"/api/v1/documents/{doc_id}/evidence/" + source["source_id"])
    assert evidence.status_code == 200 and evidence.json()["original_text"] == source["quote"]
    assert evidence.json()["match"] == "exact"
    assert "C:\\" not in response.text
    assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "path", ["/bad", "/doc_" + "0" * 32, "/bad/sections", "/doc_" + "0" * 32 + "/evidence/bad"]
)
def test_api_invalid_ids(client, path):
    response = client.get("/api/v1/documents" + path)
    assert response.status_code == 404
    assert response.json()["processing_status"] == "failed"


def test_api_invalid_source_for_existing_document(client):
    response = client.post("/api/v1/documents/upload", files={"file": ("ok.txt", b"Public data")})
    doc_id = response.json()["document"]["content"]["document_id"]
    response = client.get(f"/api/v1/documents/{doc_id}/evidence/src_" + "0" * 32)
    assert response.status_code == 404


def test_api_graceful_failure_and_failed_ocr_result(client):
    rejected = client.post("/api/v1/documents/upload", files={"file": ("fake.pdf", b"garbage")})
    assert rejected.status_code == 422 and rejected.json()["code"] == "format_mismatch"
    failed = client.post(
        "/api/v1/documents/upload", files={"file": ("scan.pdf", pdf_bytes((None,)))}
    )
    assert failed.status_code == 201
    assert failed.json()["document"]["content"]["status"] == "failed"
    partial = client.post(
        "/api/v1/documents/upload",
        files={"file": ("partial.pdf", pdf_bytes((None, "REQ-1 Must preserve data.")))},
    )
    assert partial.json()["document"]["content"]["status"] == "partial"


def test_upload_limits_and_request_validation(tmp_path):
    client = TestClient(
        create_app(
            Settings(
                _env_file=None,
                gemini_api_key="",
                document_storage_root=tmp_path,
                document_limits=ParsingSettings(max_file_bytes=10),
            )
        )
    )
    response = client.post("/api/v1/documents/upload", files={"file": ("big.txt", b"x" * 11)})
    assert response.status_code == 413
    response = client.post(
        "/api/v1/documents/upload",
        content=b"x" * 70000,
        headers={"content-type": "multipart/form-data; boundary=synthetic"},
    )
    assert response.status_code == 413
    assert client.get("/api/v1/documents?limit=-1").status_code == 422
    assert client.post("/api/v1/documents/upload").status_code == 422


def test_streamed_body_limit_without_content_length():
    messages = []
    chunks = iter(
        [
            {"type": "http.request", "body": b"a" * 5, "more_body": True},
            {"type": "http.request", "body": b"b" * 6, "more_body": False},
        ]
    )

    async def receive():
        return next(chunks)

    async def send(message):
        messages.append(message)

    async def forbidden(*args):
        raise AssertionError("Oversized body must not reach multipart parsing")

    middleware = UploadBodyLimit(forbidden, 10)
    asyncio.run(
        middleware(
            {"type": "http", "method": "POST", "path": "/api/v1/documents/upload", "headers": []},
            receive,
            send,
        )
    )
    assert messages[0]["status"] == 413


def test_cli_without_credentials(tmp_path):
    source = tmp_path / "input.md"
    output = tmp_path / "parsed.json"
    source.write_text("# API\n\nREQ-1 Must preserve data.\n", encoding="utf-8")
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "backend"),
        PYTHONIOENCODING="utf-8",
        GEMINI_API_KEY="",
        GOOGLE_API_KEY="",
    )
    command = [sys.executable, "-m", "app.document_processing.cli"]
    result = subprocess.run(
        command + ["parse", str(source), "--output", str(output)],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert json.loads(result.stdout)["statistics"]["explicit_candidates"] == 1
    source_id = payload["content"]["requirements"][0]["sources"][0]["source_id"]
    result = subprocess.run(
        command + ["evidence", str(output), source_id],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0 and "Must preserve data." in result.stdout
    assert "GEMINI" not in result.stdout


def test_cli_protects_input_and_reports_invalid_source(tmp_path, capsys):
    source = tmp_path / "same.txt"
    source.write_bytes(b"REQ-1 Public text.")
    assert cli(["parse", str(source), "--output", str(source)]) == 1
    assert source.read_bytes() == b"REQ-1 Public text."
    output = tmp_path / "output.json"
    assert cli(["parse", str(source), "--output", str(output)]) == 0
    assert cli(["evidence", str(output), "invalid"]) == 1
    assert "source_not_found" in capsys.readouterr().err


def test_official_sample_generic_engine_preserves_bytes_and_all_text():
    source = ROOT / "data/samples/requirements.md"
    data = source.read_bytes()
    document = parse_document(data, source.name).content
    assert (
        document.fingerprint == "8c2b35d617f1629bef0871ec058658b51b2dc093b75eadb3cb59487f4e7da6b5"
    )
    assert "".join(block.original_text for block in document.blocks) == data.decode("utf-8")
    assert document.tables and any(block.kind == "code" for block in document.blocks)
    assert all(validate_reference(document, ref) == ref.quote for ref in all_references(document))
    assert source.read_bytes() == data


def test_duplicates_heuristics_and_unrelated_numbered_lists():
    text = (
        "# Setup\n1. Open the editor.\n2. Select a file.\n\n"
        "# Requirements\n- Preserve the displayed currency.\n"
        "- The system must not delete records.\n\n"
        "FR-001 First text.\n\nFR-001 Duplicate text.\n\n"
        "```text\nREQ-999 The system must pretend.\n```\n"
    )
    content = parse_document(text.encode(), "candidates.md").content
    assert [r.explicit_id for r in content.requirements if r.explicit_id] == ["FR-001", "FR-001"]
    heuristics = [r for r in content.requirements if r.classification == "heuristic_candidate"]
    assert len(heuristics) == 2
    assert all(
        "editor" not in r.original_text and "Select" not in r.original_text
        for r in content.requirements
    )
    assert any(w.code == "DUPLICATE_REQUIREMENT_ID" for w in content.warnings)
    assert all("REQ-999" not in r.original_text for r in content.requirements)


def test_recoverable_pdf_headings():
    output = io.BytesIO()
    canvas = Canvas(output, pagesize=(595, 842), bottomup=0)
    canvas.setFont("Helvetica", 22)
    canvas.drawString(40, 50, "Requirements")
    canvas.setFont("Helvetica", 11)
    canvas.drawString(40, 100, "REQ-1 The system must preserve customer balances.")
    canvas.showPage()
    canvas.save()
    parsed = parse_document(output.getvalue(), "headings.pdf").content
    assert parsed.sections[0].title == "Requirements"
    assert parsed.requirements[0].sources[0].location.heading_path == ["Requirements"]
    assert any(w.code == "PDF_HEADING_HEURISTIC" for w in parsed.warnings)


def test_chunk_keeps_complete_small_requirement_and_code():
    text = '# A\n\nREQ-1 Must keep a complete block.\n\n```json\n{\n  "not": false\n}\n```\n'
    document = parse_document(text.encode(), "whole.md").content
    for block in document.blocks:
        if block.kind in {"code", "paragraph"}:
            refs = [
                ref
                for chunk in document.chunks
                for ref in chunk.sources
                if ref.block_id == block.block_id
            ]
            assert any(ref.start == 0 and ref.end == len(block.original_text) for ref in refs)
    assert '  "not": false' in document.chunks[0].normalized_text


def test_processing_time_budget(monkeypatch):
    from app.document_processing.parsers import Extraction, enforce_limits

    monkeypatch.setattr("app.document_processing.parsers.time.perf_counter", lambda: 100)
    with pytest.raises(DocumentError) as error:
        enforce_limits(Extraction(), ParsingSettings(max_processing_seconds=10), 0)
    assert error.value.code == "processing_timeout"


def test_docx_compression_ratio_rejected():
    data = malicious_docx("word/padding.xml", b"a" * 100000, zipfile.ZIP_DEFLATED)
    with pytest.raises(DocumentError) as error:
        parse_document(data, "compressed.docx", ParsingSettings(max_compression_ratio=10))
    assert error.value.code == "archive_ratio"


@given(st.text(alphabet="abcXYZ0123 АБВабв.,₸$€<>/=!-\n\r\t", max_size=600))
def test_arbitrary_multilingual_text_chunk_coverage(text):
    raw = "REQ-1 Must preserve " + text
    content = parse_document(
        raw.encode(), "property.txt", ParsingSettings(chunk_characters=80, overlap_characters=12)
    ).content
    assert "".join(block.original_text for block in content.blocks) == raw
    for block in content.blocks:
        ranges = [
            ref
            for chunk in content.chunks
            for ref in chunk.sources
            if ref.block_id == block.block_id
        ]
        assert {index for ref in ranges for index in range(ref.start, ref.end)} == set(
            range(len(block.original_text))
        )
    assert all(len(chunk.original_text) <= 80 for chunk in content.chunks)


def test_cli_pdf_stdout_is_json(tmp_path, capsys, monkeypatch):
    source = tmp_path / "input.pdf"
    source.write_bytes(pdf_bytes())
    assert cli(["parse", str(source), "--output", str(tmp_path / "parsed.json")]) == 0
    assert json.loads(capsys.readouterr().out)["statistics"]["pages"] == 1


def test_cli_cannot_overwrite_environment_file(tmp_path, capsys):
    source = tmp_path / "input.txt"
    source.write_text("REQ-1 Synthetic evidence.", encoding="utf-8")
    env = tmp_path / ".env"
    env.write_bytes(b"SYNTHETIC=private-value")
    assert cli(["parse", str(source), "--output", str(env)]) == 1
    assert env.read_bytes() == b"SYNTHETIC=private-value"
    assert "unsafe_output" in capsys.readouterr().err


def test_parser_has_no_filename_specific_branch():
    content = b"# Requirements\n\nREQ-1 The system must preserve data.\n"
    assert (
        parse_document(content, "requirements.md").content
        == parse_document(content, "unrelated.md").content
    )


def test_checklist_options_are_not_requirement_statements():
    text = "# Review\n\n| Option | State |\n| --- | --- |\n| A | Да / Нет / Не требуется |\n"
    content = parse_document(text.encode(), "choices.md").content
    assert content.requirements == []
    assert content.tables[0].rows[1].cells[1].text == "Да / Нет / Не требуется"


def test_contextual_paragraph_is_only_a_heuristic():
    text = "# Требования к данным\n\nХранить сумму и месяц операции.\n"
    content = parse_document(text.encode(), "context.md").content
    assert len(content.requirements) == 1
    assert content.requirements[0].classification == "heuristic_candidate"
    assert content.requirements[0].detection_rule == "paragraph_in_requirement_section"


def test_normalization_preserves_semantic_symbols_and_source():
    text = "Не\u00a0удалять 1 000,50 ₸ <= 2.5; GET /alerts; 2026-11-26 23:58; е\u0308."
    content = parse_document(text.encode(), "unicode.txt").content
    assert content.blocks[0].original_text == text
    assert content.blocks[0].normalized_text == (
        "Не удалять 1 000,50 ₸ <= 2.5; GET /alerts; 2026-11-26 23:58; ё."
    )


def test_cli_evidence_works_with_windows_ascii_console(tmp_path):
    source = tmp_path / "ru.txt"
    output = tmp_path / "parsed.json"
    source.write_text("Ф-1 Система должна сохранить данные.", encoding="utf-8")
    assert cli(["parse", str(source), "--output", str(output)]) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    source_id = payload["content"]["requirements"][0]["sources"][0]["source_id"]
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "backend"),
        PYTHONIOENCODING="ascii",
        GEMINI_API_KEY="",
        GOOGLE_API_KEY="",
    )
    result = subprocess.run(
        [sys.executable, "-m", "app.document_processing.cli", "evidence", str(output), source_id],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["original_text"] == "Ф-1 Система должна сохранить данные."
