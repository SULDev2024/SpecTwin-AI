# PDF compatibility record — 15B-R

Only this separately versioned publication tree uses the replacement stack. Historical development code and extraction artifacts are preserved separately.

| Former use | Replacement / disposition |
|---|---|
| document_processing/parsers.py: text, page metadata, layout, tables | pypdf structural validation; pdfplumber measured words and tables, backed by pdfminer.six |
| reporting/service.py: page count, page bounds, Cyrillic inspection | pypdf |
| reporting/renderers.py: coverage/timeline chart drawing | Existing ReportLab canvas; PDFium raster conversion |
| reporting/renderers.py: embedded chart dimensions | Existing Pillow |
| api/workbench.py: report page previews | pypdf bounds check; pypdfium2 PNG rendering |
| test_documents.py: input/encryption/layout fixtures | ReportLab, Pillow and pypdf writer |
| test_reporting.py: output inspection | pypdf |
| scripts/check_environment.py: PDF diagnostic | ReportLab and pypdf |
| Historical validate_stage02.py / validate_stage10.py / audit_final.py / scan_stage15a.py | Preserved privately; excluded from this public tree |

pypdf 7.2.0 (BSD-3-Clause), pdfplumber 0.11.11 (MIT), pdfminer.six 20260107 (MIT), pypdfium2 5.15.2 (BSD-3-Clause / Apache-2.0 wrapper, separate PDFium BSD and dependency notices) were installed and their supplied license files inspected. Reading alone cannot rasterize pages; PDFium is retained specifically for mandatory preview support. ReportLab remains the report generator. Dependency manifests contain no PyMuPDF/MuPDF dependency; clean environments cannot import fitz or pymupdf.

PDF parser version is now **2.1.0**. Raw-byte SHA-256 is unchanged for identical input bytes, while new PDF document IDs include the new parser/dependency identity. Historical parsed results are never replaced. Non-PDF parser version remains 2.0.0; its historical PyMuPDF version label is retained solely as hash data, without loading or installing that library, to preserve existing synthetic IDs and references.

The existing interfaces retain numbered pages, measured bounding boxes, evidence lookup, Unicode/Cyrillic, sections inferred from font size, supported tables, limits and explicit corrupt/encrypted/empty/image-only handling. Reading order, paragraph grouping, headings and complex/borderless tables remain heuristic. No OCR is installed. The new parser does not claim the former engine's repaired-file flag. Rendered output and extraction are engine-dependent. PDFium calls are serialized because PDFium is not thread-safe.

All 100 focused document/report regression cases passed. The complete private compatibility suite passed 878 tests without skips. Its organizer fixtures are not included publicly; see VALIDATION.md for the independent public suite.
