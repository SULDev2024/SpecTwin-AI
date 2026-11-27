"""Layout-aware PDF 2.1 extraction using measured pdfplumber coordinates."""

import io
import re
import statistics
import time

import pdfplumber
from app.document_processing.common import DocumentError
from app.document_processing.parsers import (
    Extraction,
    RawBlock,
    enforce_limits,
    pdf_reading_order,
    table_block,
    warning,
)
from app.document_processing.pdf_support import reader
from app.schemas.documents import Page, SourceLocation


def contains(outer, inner):
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and outer[2] >= inner[2]
        and outer[3] >= inner[3]
    )


def parse_pdf_impl(data, settings):
    result = Extraction()
    started = time.perf_counter()
    try:
        structural = reader(data)
        if structural.is_encrypted:
            raise DocumentError("encrypted_pdf", "Encrypted PDFs are unsupported.")
        if len(structural.pages) > settings.max_pages:
            raise DocumentError("page_limit", "PDF exceeds the page limit.", 413)
        names = structural.trailer["/Root"].get("/Names", {})
        if hasattr(names, "get_object"):
            names = names.get_object()
        if "/EmbeddedFiles" in names:
            result.warnings.append(
                warning("PDF_ATTACHMENTS", "Embedded attachments are not processed.", partial=True)
            )
        with pdfplumber.open(io.BytesIO(data)) as document:
            for number, page in enumerate(document.pages, 1):
                location = SourceLocation(page=number)
                tables, boxes = [], []
                if settings.detect_pdf_tables:
                    try:
                        for index, table in enumerate(page.find_tables(), 1):
                            cells = [
                                [
                                    SourceLocation(page=number, bbox=tuple(c) if c else None)
                                    for c in row.cells
                                ]
                                for row in table.rows
                            ]
                            tables.append(
                                table_block(
                                    table.extract(),
                                    SourceLocation(
                                        page=number, bbox=tuple(table.bbox), table=index
                                    ),
                                    cells,
                                )
                            )
                            boxes.append(table.bbox)
                    except Exception:
                        result.warnings.append(
                            warning(
                                "PDF_TABLE_DETECTION_FAILED",
                                "Table detection failed; text retained.",
                                location,
                                True,
                            )
                        )
                words = page.extract_words(extra_attrs=["size"])
                sizes = [w["size"] for w in words]
                body = statistics.median(sizes) if sizes else None
                lines = []
                for word in sorted(words, key=lambda w: (round(w["top"], 1), w["x0"])):
                    if not lines or abs(lines[-1][0]["top"] - word["top"]) > 2:
                        lines.append([word])
                    else:
                        lines[-1].append(word)
                blocks = []
                for line in lines:
                    groups = [[]]
                    for word in sorted(line, key=lambda w: w["x0"]):
                        if groups[-1] and word["x0"] - groups[-1][-1]["x1"] > max(
                            25, word["size"] * 4
                        ):
                            groups.append([])
                        groups[-1].append(word)
                    for group in groups:
                        box = (
                            min(w["x0"] for w in group),
                            min(w["top"] for w in group),
                            max(w["x1"] for w in group),
                            max(w["bottom"] for w in group),
                        )
                        if any(contains(b, box) for b in boxes):
                            continue
                        text = " ".join(w["text"] for w in group) + "\n"
                        size = max(w["size"] for w in group)
                        heading = (
                            (1 if size >= body * 1.6 else 2)
                            if body and size >= body * 1.25 and len(text) < 160
                            else None
                        )
                        kind = (
                            "heading"
                            if heading
                            else "list_item"
                            if re.match(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", text)
                            else "paragraph"
                        )
                        blocks.append(
                            RawBlock(
                                text,
                                kind,
                                SourceLocation(page=number, bbox=box),
                                heading_level=heading,
                                heading_title=text.strip() if heading else None,
                                list_level=1 if kind == "list_item" else None,
                            )
                        )
                blocks.extend(tables)
                blocks, columns = pdf_reading_order(blocks, page.width)
                if columns:
                    result.warnings.append(
                        warning(
                            "PDF_COLUMN_ORDER_HEURISTIC",
                            "Column-first order is heuristic.",
                            location,
                        )
                    )
                if any(b.kind == "heading" for b in blocks):
                    result.warnings.append(
                        warning(
                            "PDF_HEADING_HEURISTIC",
                            "Heading levels inferred from relative font sizes.",
                            location,
                        )
                    )
                characters = sum(len(b.text.strip()) for b in blocks)
                ocr = characters < settings.pdf_min_text_characters
                if ocr:
                    result.warnings.append(
                        warning(
                            "OCR_REQUIRED",
                            "Insufficient extractable text; OCR is not installed.",
                            location,
                            True,
                        )
                    )
                if page.rotation:
                    result.warnings.append(
                        warning(
                            "PDF_ROTATION",
                            "Rotated page geometry; reading order is uncertain.",
                            location,
                        )
                    )
                result.pages.append(
                    Page(
                        number=number,
                        width=page.width,
                        height=page.height,
                        rotation=page.rotation,
                        extracted_characters=characters,
                        ocr_required=ocr,
                        block_ids=[],
                    )
                )
                result.blocks.extend(blocks)
                enforce_limits(result, settings, started)
        result.warnings.append(
            warning(
                "PDF_LAYOUT_LIMITATION",
                (
                    "Measured word/line geometry; "
                    "paragraph grouping and reading order are heuristic. "
                    "No OCR; complex/borderless tables may be unavailable."
                ),
            )
        )
        return result
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError("corrupt_pdf", "PDF structure could not be parsed reliably.") from exc
