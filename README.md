# SpecTwin AI — public synthetic demonstration

Requirements intelligence for analysts, engineers and QA: **SpecCourt** investigation, **SpecTwin** conditional mathematical/behavioral verification and **SpecFlow** clarification, correction and revalidation.

This publication package contains **independently authored synthetic scenarios only**. Extraction, individual assessment and global-consistency demonstrations use explicitly hand-authored/mock model responses. Z3 and SimPy execute actual local models. These are not genuine Gemini analysis or confirmed defects in the organizer's document.

The organizer's source, quoted genuine analyses, databases, reports and screenshots are **not redistributed**. The team's private genuine demonstration and unchanged submission report remain separate. No contributor-wide license has been assigned by this packaging step.

## Implemented stack

React/TypeScript, Vite, TanStack Query, React Flow/Dagre and Recharts; FastAPI/Pydantic; official Google GenAI SDK restricted to Gemini 2.5 Flash; LangGraph orchestration; NetworkX; restricted validated rules with Z3; SimPy; local SQLite; ReportLab and python-docx reporting. PDF handling uses pypdf, pdfplumber/pdfminer.six and PDFium rendering through pypdfium2. No PyMuPDF runtime, local LLM or alternative model provider is required.

Six interactive studios cover knowledge graphs, investigations, mathematical verification, digital twins, Evidence Passports and SpecFlow. The UI supports Russian/English and light/dark themes. Genuine/private archive options are unavailable in this public demo. Local reviewer attribution is not production authentication.

```mermaid
flowchart TD
 UI[React: six studios] --> API[FastAPI]
 CLI[Input-to-report coordinator] --> Parse[PDF / MD / DOCX / TXT processing]
 API --> Parse
 Parse --> Sources[Versioned text / measured evidence references]
 Sources --> Court[LangGraph SpecCourt]
 Mock[Labeled synthetic mock responses] --> Court
 Court --> Graph[NetworkX graph]
 Court -. explicitly authorized live CLI only .-> Gemini[Gemini 2.5 Flash]
 Graph --> Rules[Optional compatible restricted rules]
 Rules --> Z3[Z3]
 Rules --> SimPy[Explicit compatible SimPy scenarios]
 Court --> Evidence[Evidence Passports]
 Z3 --> Evidence
 SimPy --> Evidence
 Evidence --> Flow[SpecFlow / explicit review / revalidation]
 Flow --> Store[Local versioned persistence]
 Store --> Report[Automatic Russian PDF / JSON / HTML / DOCX / MD]
 Report --> UI
```

Uploaded prose does not automatically become an executable model. No AI-generated Python is evaluated. Missing formal/scenario inputs remain unavailable.

## Install and start — Windows CPU only

Use Python 3.12, Node 22.12+ and, for browser tests, installed Chrome. From this checkout in Windows CMD:

```cmd
python -m venv .venv
.venv\Scripts\python -m pip install -r backend\requirements.txt
cd frontend
npm ci --no-fund --no-audit
npm run build
cd ..
.venv\Scripts\python -m pip check
scripts\start-final.cmd
```

Open `http://127.0.0.1:5173`. The default workspace is **Synthetic demonstration**, with separate banking simulation/correction, investigation and numerical cases. Existing dependencies are used at startup; no installation or inference occurs. Stop only these recorded servers with:

```cmd
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts\stop-final.ps1
```

## Reproduce the public report

Use a new/empty output directory:

```cmd
scripts\analyze.cmd --input data\samples\synthetic-rules.txt --output-dir tmp\synthetic-report --mode synthetic
```

This invokes the existing extraction, assessment, global, graph and compatible verification services using labeled fixture responses, then automatically writes Russian PDF/JSON/HTML/DOCX/Markdown and report/execution manifests. **Zero model requests.** Exit 2 is expected for an honestly qualified partial result; it does not mean PDF rendering failed. Exit 0 means complete, 1 failure and 3 an input/gate rejection. The synthetic mode accepts only its matching independently authored source, preventing accidental relabeling of another document as demo analysis.

For a user-held document without inference:

```cmd
scripts\analyze.cmd --input path\requirements.pdf --output-dir tmp\document-report --mode document-only
```

That mode parses and reports available structure only; it does not claim semantic review.

## Optional original source and live use

Obtain the supplied document directly from the [official organizer repository](https://github.com/BCC-HUB/ai-requirements-validator-task). A separately invoked, pinned-revision download verifies SHA-256 **before saving** into an ignored private input directory:

```cmd
.venv\Scripts\python scripts\download_official_document.py
```

Setup and startup never run this downloader. It sends nothing to Gemini. Redistribution permission is not inferred from the download. Do not add downloaded source or derived results to the public repository.

For separately authorized live use only, configure a private root `.env` from the key-free `.env.example`, using a key from Google AI Studio and model `gemini-2.5-flash`. Never overwrite an existing `.env` or put credentials in frontend variables.

```cmd
scripts\analyze.cmd --input private-input\requirements.md --output-dir docs\artifacts\stage-13b\new-authorized-run --mode live --authorize-live --max-live-requests 8
```

This example is not authorization. The cap is bounded, failed attempts count, retries are disabled and incomplete phases stop further inference. Eight calls do not guarantee acceptance. Fresh integrated real-provider execution remains unverified. Stage 3B remains unresolved. Do not run historical live-probe helpers merely because their source is included for regression tests.

## Validation and PDF compatibility

The preserved private historical analysis extracted 66 semantic requirements: 62 have complete individual assessments (93.94%) and four remain incomplete. Its global acceptance is partial. The 38 retained potential findings passed 38/38 deterministic source-integrity checks; those checks establish reference integrity, not semantic correctness. One rejected register record is separate. The genuine report and quoted source are private and are not included here. Public PDF parser 2.1.0 did not generate that historical private report.

Public validation passed **840 backend tests**, with **41 explicit private-fixture skips**, **66 frontend tests** and **three real Chrome workflows**. These counts are separate from the complete private compatibility suite below.

The complete private compatibility suite passed **878 tests** with the replacement libraries. Those organizer-dependent fixtures stay outside this package. Public tests explicitly skip cases requiring that missing private dataset; independent synthetic/PDF tests remain runnable. See [VALIDATION.md](VALIDATION.md) for public-suite and frontend/browser results, and [PDF_MIGRATION.md](PDF_MIGRATION.md) for compatibility limits.

PDF input supports measured page/word/table coordinates, page numbers, Unicode/Cyrillic, explicit encryption rejection and source evidence reconstruction. New PDF parsing is **2.1.0**; old parsed results are never overwritten. Non-PDF identity hashes retain a historical dependency label as data only, preserving synthetic artifact compatibility without loading that library. Reading order, paragraph grouping/headings and complex/borderless tables remain heuristic; no OCR or invented boxes are provided. PDFium rendering is serialized because the engine is not thread-safe.

## Independent synthetic screenshots

![Synthetic numerical verification](docs/images/formal-numerical-unsat-core.png)
![Synthetic digital twin policy comparison](docs/images/simulation-policy-comparison.png)
![Synthetic correction and revalidation](docs/images/synthetic-specflow-applied.png)

These are actual application captures of independently authored fixtures. No organizer-content screenshot is included.

## Licensing and limits

[Third-party notices](THIRD_PARTY_NOTICES.md) and the [dependency inventory](licenses/inventory.json) preserve supplied license/copyright texts. Fonts retain SIL OFL notices. The PDF replacement uses BSD/MIT/Apache components with PDFium's relevant third-party notices retained. No commercial license was purchased and no AGPL project relicensing was imposed. This is evidence of the dependency review, not a blanket legal opinion or a new contributor license.

Synthetic outcomes are not semantic accuracy measurements. Precision/recall/F1/accuracy are not measured; independent semantic verification and fresh genuine automatic formalization remain incomplete. The private genuine run remains partial, with no claim of complete acceptance. No publication or hackathon form submission occurs automatically.


## Website integration update

The Local workspace supports saved analysis selection, document upload, bounded explicitly authorized jobs and incomplete-phase recovery. Run `scripts\start-website.cmd` after installing the dependencies above; stop with `scripts\stop-website.cmd`. Startup and uploads make no model requests. Keep Gemini 2.5 Flash as the default. Every live job requires explicit consent and a request budget; optional model availability is not a reliability guarantee.

Historical graph requests are scoped to the selected document and report run. Document options load independently, navigation preserves the selection, and request deadlines are distinguished from obsolete request cancellation. Compatible saved solver rules, witnesses and simulation timelines appear in their studios. Executive and full technical report PDFs are generated from available evidence.

This public repository still excludes all genuine organizer documents, analysis stores, generated reports and screenshots. A clean checkout opens the synthetic demonstration; it does not contain the private official run. "Latest official analysis" and "Official pilot" require a separately retained compatible private archive. No missing result is replaced by demonstration data. Public PDF processing continues to use pypdf/pdfplumber/PDFium; no PyMuPDF dependency was added.

The private integration was verified across eleven sidebar pages in actual Chrome, including six saved Z3 rules, two conditional witnesses, four saved SimPy scenarios, graph impact, historical selection persistence and both unchanged report downloads. Those are private historical results, not results reproduced by this public checkout. Semantic analysis remains partial; source quotation validity does not establish semantic correctness.
