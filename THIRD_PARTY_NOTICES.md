# Third-party notices — Stage 15B-R

No project-wide license is assigned here. Contributor authorization is required for a future project licensing choice. The owner expressly requested inclusion of independently authored synthetic scenarios in this public package; that does not grant rights in the excluded organizer material.

PDF replacements installed and inspected:

| Distribution | Version | Verified terms / role |
|---|---|---|
| pypdf | 7.2.0 | BSD-3-Clause; structural reading, text inspection, encrypted-file detection |
| pdfplumber | 0.11.11 | MIT, from installed LICENSE.txt; measured text/layout/table extraction |
| pdfminer.six | 20260107 | MIT; pdfplumber's pinned extraction dependency |
| pypdfium2 | 5.15.2 | BSD-3-Clause / Apache-2.0 wrapper, PDFium and relevant dependency notices; raster preview |
| ReportLab | 5.1.2 | BSD; existing report and chart PDF generation |

PDFium is a separate engine, not a renamed MuPDF. Neither `fitz` nor `pymupdf` is imported, and no PyMuPDF distribution is installed in the clean environments. A literal legacy version label remains only in non-PDF identity hashing to preserve earlier synthetic IDs; it is not an installed dependency.

The unmodified installed license/notice texts are copied under `licenses/`, with exact versions in `licenses/inventory.json`. PDFium's distributed notice catalog includes platform/build-conditional notices; retain it rather than treating the wrapper's SPDX labels as the entire engine's obligations. No assertion that all 77 dependencies share a single license is made. Python dependencies and frontend packages are installed from manifests/lockfiles, not bundled as runtime directories.

Noto Sans Regular/Bold retain the Noto Project Authors' copyright and SIL Open Font License 1.1 alongside the unchanged font files. UI icons/components remain subject to their installed package licenses. Screenshots depict this project's independently authored synthetic fixtures only.

The official organizer source, genuine parsed/analysis/model databases, reports, quoted test/demo artifacts and screenshots are excluded unless independently established permissions become available. Downloading directly from the organizer into ignored private storage does not grant a public redistribution license. Original private copies and the unchanged submission report remain preserved outside this package.

This review records observed license evidence and preserved notices. It does not claim legal certainty for every possible deployment or replace contributor/rights-holder decisions.

Frontend inventory: `licenses/frontend-inventory.json` records 380 installed packages (including development/platform packages), versions and declared licenses. Supplied notice files are retained. Fourteen distributions ship no separate license file; their package metadata and available READMEs are retained as evidence, explicitly distinguished from full license texts. Runtime node_modules and compiled binaries are not redistributed. Recheck notices for a future bundled binary or deployment.
