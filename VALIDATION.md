# Validation record — 15B-R

Windows CPU-only, Python 3.12, Node 22+, installed Chrome. Two fresh Python environments installed the updated pinned requirements; the public frontend installed from its unchanged lockfile with npm ci. Runtime environments, node_modules and generated test diagnostics are excluded from publication.

| Check | Actual result |
|---|---|
| Focused PDF/document/report compatibility | 100 passed |
| Complete private compatibility regression | 878 passed, zero skipped |
| Clean organizer-free backend suite | 840 passed, 41 explicitly skipped private-fixture cases |
| Frontend unit suite | 66 passed |
| TypeScript / ESLint / production build | Passed |
| Ruff / pip check | Passed |
| Real Chrome public workflows | 3 passed, 28 seconds |
| Public backend/frontend startup | Both ready; temporary servers subsequently stopped |
| New public synthetic CLI report | Five formats plus manifests; 12-page Russian PDF; zero provider attempts |
| Explicit pinned organizer downloader | Verified upstream bytes, saved only outside publication |

Chrome exercised all eleven foundation pages, synthetic-only workspace selection, unavailable private archive endpoints, numerical UNSAT, simulation playback/policy comparison, investigation graph, Evidence Passport dimensions, correction diff, actual PDF raster preview and five report downloads. These tests do not establish semantic accuracy.

The full private suite ran separately with preserved organizer fixtures and without the public skip hook. Public tests explicitly identify missing private-fixture cases rather than fabricating replacement genuine data. The public test total includes three additional synthetic/PDF tests. An initial installation/test overlap caused missing-import errors; subsequent completed-install runs were used for the results above. Three missing private-fixture cases and browser selector/image-load timing issues were corrected before the final passing runs. No application failure is silently reported as a pass.

Run from Windows CMD after installation:

```cmd
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check backend scripts
.venv\Scripts\python -m pip check
cd frontend
npm run typecheck
npm run lint
npm test
npm run build
rem Start the documented servers before browser validation.
npm run test:browser
```

Extraction, individual assessment and global consistency use explicitly mocked independently authored fixtures. Local LangGraph orchestration, graph/evidence/correction/report services, Z3 and SimPy execute real code. Genuine provider execution is not claimed. No live Gemini request was made. Stage 3B remains unresolved.


## Website integration publication update

Five focused offline tests passed in the isolated publication checkout: existing public synthetic five-format report, public PDF parsing/rendering, immutable synthetic source, source-only website gates, and selected-run graph scoping. The public PDF dependency migration was retained. No live provider was invoked. Private archive-dependent tests were not copied into this update. The development website separately passed eleven actual Chrome sidebar workflows, graph export/impact, selection persistence and both preserved PDF downloads; its private artifacts are excluded from this repository. Existing full-suite validation below/above is historical, not a new full-suite run.
