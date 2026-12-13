# Vellakshya PDF Workstation

[Vellakshya production app](https://vellakshya-gcp.web.app)

Vellakshya is a browser-based workstation for editing, organizing, converting, and reviewing PDFs. It brings page previews, text editing, document protection, and export into one workspace. Its PDF Analysis panel answers questions from the active document, cites source pages, and builds extractive reports.

## Getting started

1. Open a PDF or load a synthetic sample invoice first. Uploads are limited to **30 MiB per file**. Each PDF can contain up to **25 pages**. For a longer document, split it into smaller PDFs before uploading. The hosting platform can impose a separate request-wide limit when you upload several files together.
2. Use the page rail to select a page. Choose an editing, organization, conversion, or protection tool from the sidebar and review its output in the preview.
3. Open **PDF Analysis** to ask about the current PDF or summarize a page range. Questions become available after indexing, while the default summary may still be processing. Check the cited passage before relying on an answer.
4. Open **Offline Language Tools** to apply a curated glossary and compare source and result side by side. Export the document when you finish editing.

### How document processing works

Supported browser operations can use the PDF already loaded into the workspace. Server-backed tools send the necessary PDF or text to the Vellakshya API. On the hosted app, that API runs on Google Cloud Run. A local installation can run the same server on your machine.

Document analysis, summarization, and glossary matching use deterministic code in the application. They do not use OpenAI, Gemini, Ollama, or any other model provider. API requests that opt in to external AI with `allow_external_ai=true` are rejected. The glossary’s **Offline** label describes its rules and resources. In the hosted app, the glossary request still goes to the Vellakshya server.

The PDF Analysis workspace uses an opaque session identifier to scope uploaded documents, prepared evidence, and cached answers. The analysis worker clears its stored PDF bytes after preparing the evidence. Workspace records have a one-hour expiry and can also be deleted through the workspace API. These retention details apply to PDF Analysis, while versioned documents have a separate storage path.

## Platform capabilities

### Convert and export

- **PDF to HTML.** Fixed layout uses PDF coordinates to reproduce the source page. Semantic mode reconstructs headings, paragraphs, and lists into a reflowable HTML layout. Choose fixed layout for positioning and semantic mode when reading flow matters more than page coordinates.
- **PDF to Word.** The DOCX converter supports reconstruction with `pdf2docx` and an optional Pandoc path when available. Tables, columns, and complex page layouts can require review after conversion.
- **Markdown and images.** Extract Markdown with the available conversion engine, or export page images in a ZIP archive. The app can also assemble images into a PDF.

### Organize and edit

- **Page organization.** Merge PDFs, split by page range, extract or delete selected pages, reorder pages, rotate in 90° increments, and crop page margins.
- **Find & Replace.** The browser can perform supported replacements. Precise style-preserving edits use the server’s font resolver. They can move following text on the same line to account for the replacement’s width when the surrounding layout allows.
- **Text and annotations.** Insert text boxes, add text or image watermarks, generate page or Bates numbers, add headers and footers, and highlight keywords. Use the removal tool intended for the material when preparing a confidential export.

### Analyze and apply glossaries

- **PDF Analysis.** Ask questions about the active PDF, follow page citations, and ask for reports over specific pages. Answers are assembled from source evidence. The panel abstains when it cannot find sufficient support.
- **Extractive reports.** Choose a depth or page range to review cited findings and page coverage. Reports can identify pages with insufficient readable text. Local Tesseract OCR can recover evidence from some scanned pages when the language data is installed.
- **Document analytics.** Inspect page, word, character, sentence, and paragraph counts. The app estimates reading time at 225 words per minute, reports common keywords and two- and three-word phrases, and calculates Flesch Reading Ease and Flesch–Kincaid Grade Level.
- **Offline glossary.** Apply curated General, Legal, Financial, Medical, or Technical terminology to the full document or custom text. The bilingual view supports synchronized scrolling. Hindi and Telugu include phrase rules for common checklist language and page references. Unmatched text is retained. Coverage is the percentage of segments changed, and the API reports `complete_translation: false`.

### Protect, sign, and collaborate

- **Redaction and sanitization.** Apply physical redactions to selected regions or to reviewed PII detections. The PII workflow uses local patterns for identifiers including PAN, Aadhaar, passport and voter IDs, vehicle registrations, email addresses, phone numbers, SSNs, and card numbers. The application removes PDF text, image pixels, and graphics in approved regions and performs additional scrubbing. Review the output before sharing it, particularly with scanned or unusual PDFs.
- **Encryption and forms.** Apply AES-256 PDF password protection and selected permission flags. Inspect and fill supported PDF form fields, inspect document metadata, or remove metadata.
- **PDF signature badges.** The signature panel stamps a visible badge and embeds a SHA-256 content digest for the app’s verification tool. Versioned document integrity uses a separate Ed25519 manifest.
- **Version history and auditing.** The versioned API stores document versions, records operations, and verifies stored content against hashes and signed manifests. It also supports sharing, threaded comments, and audit history. The workspace exposes undo and redo for supported edits.
- **Collaboration.** WebSocket rooms provide presence and editing-related events. Managed-document collaboration requires an authenticated actor and document permission. Viewers can see presence, reviewers can reconcile comments, and editors can replay offline edits.

## System architecture

The production app serves its static workspace through Firebase Hosting. Hosting rewrites send API requests to the `vellakshya` Cloud Run service in `us-central1`. The browser connects to that service directly for collaboration WebSockets. A local Uvicorn server serves both the workspace and the API.

```mermaid
flowchart TD
    Browser["Browser workspace<br/>PDF.js preview, editor, page rail"]
    Local["In-browser operations<br/>pdf-lib where supported"]
    Hosting["Firebase Hosting<br/>Static assets and request rewrites"]
    API["FastAPI on Cloud Run<br/>Upload checks and API routes"]
    PDF["PDF services<br/>PyMuPDF, conversion, editing, OCR"]
    Analysis["PDF Analysis workers<br/>Prepare evidence, answer, summarize"]
    Glossary["Glossary and document analytics<br/>Deterministic rules"]
    Jobs["Asynchronous conversion jobs<br/>Queue and subprocess workers"]
    Data["SQLAlchemy<br/>SQLite default or configured PostgreSQL"]
    Objects["File-backed document versions<br/>SHA-256 and signed manifests"]

    Browser --> Local
    Browser --> Hosting
    Hosting --> API
    Browser -->|Collaboration WebSocket| API
    API --> PDF
    API --> Analysis
    API --> Glossary
    API --> Jobs
    Jobs --> PDF
    Analysis --> Data
    API --> Data
    API --> Objects
```

### Browser and PDF processing

The workspace uses bundled JavaScript, PDF.js, and a PDF rendering worker to display pages. The page rail, preview, tool forms, and analysis drawer share the active document. Document controls, collapsible sidebar sections, search, dark and light themes, visible focus indicators, and keyboard navigation are covered by the UI and accessibility test suite. Toggle the sidebar with `Ctrl+B` / `Cmd+B` or `Ctrl+\` / `Cmd+\`. Interface fonts are served with the app.

[FastAPI routes](app/main.py) handle uploads and dispatch conversion, editing, organization, and protection operations. [Queue-backed HTML and image exports](app/services/queue.py) can run in [bounded subprocesses](app/services/sandbox.py) with timeout and resource controls. Native PDF processing also runs in worker processes for the PDF Analysis workflow.

### Evidence preparation and search

1. [The workspace API](app/ai/workspace_documents.py) accepts the active PDF and returns a status that the browser polls. The index worker extracts text and, where possible, runs local OCR on textless pages.
2. [Evidence preparation](app/ai/prepared_pdf.py) checks extracted passages against their source, removes repeated margin boilerplate, and builds searchable contexts with page attribution. It stores token counts and deterministic hash vectors. No embedding model is downloaded or run.
3. For questions, the prepared-document path combines BM25-style lexical ranking and hash-vector ranking through reciprocal rank fusion with `k = 60`. It also looks for supporting sentences and checks selected evidence before returning quotes with page numbers.
4. The summary worker builds the default extractive report independently of indexing, so questions can become available first. Summary concurrency defaults to three workers per application process and is bounded to two through four using `DOCUMENT_SUMMARY_CONCURRENCY`. [Stage telemetry](app/ai/telemetry.py) records timings for extraction, vector creation, retrieval, response assembly, and verification.

### Persistence and integrity

[SQLAlchemy](app/models/db.py) uses a file-backed SQLite database by default. Set `DATABASE_URL` to a shared PostgreSQL database for persistent accounts, sessions, and workspace state across Cloud Run instances. Accounts and sessions previously held only in memory disappear on restart. Users of those accounts must register again and sign in. The development Compose stack and backend CI use PostgreSQL with the `pgvector` extension available. The prepared PDF workspace stores its evidence and deterministic vectors with the document record.

The conversion queue uses Valkey or Redis when configured and reachable, and otherwise falls back to in-process Fakeredis. [Versioned document bytes](app/services/storage.py) are stored separately from relational metadata in a file-backed object store. Version manifests use Ed25519 signatures; audit events use a hash chain; time-limited storage links use HMAC-SHA256. See [the signing implementation](app/services/signatures.py) and [versioned document service](app/services/document_service.py).

### Offline PDF font resolution

Style-preserving replacement first checks the selected text run and its embedded font. If it needs an installed face, it searches administrator-configured `PDF_FONT_DIRS`, [bundled fonts](app/assets/pdf-fonts/), and platform font directories, in that order. It verifies glyph coverage and checks face identity before editing. Fonts are resolved without request-time downloads. Malformed, ambiguous, unsupported, or oversized fonts can cause the edit to be rejected.

The bundled families include DejaVu 2.37, Liberation 2.1.5, Carlito 20220224, and Caladea 20200211, with their own license records. The [production container](Dockerfile) also installs Noto, Open Sans, and Roboto for broader coverage.

Exact style preservation is the default. The separate metric-compatible fallback is off by default and reports a warning when used.

| Requested family | Approved compatible family |
| --- | --- |
| Arial | Liberation Sans |
| Times New Roman | Liberation Serif |
| Courier New | Liberation Mono |
| Calibri | Carlito |
| Cambria | Caladea |

## API reference

The FastAPI server exposes interactive OpenAPI documentation at `/docs`. The following routes are relative to the app or the local development server.

| Method | Route | Short alias | Purpose |
| --- | --- | --- | --- |
| `GET` | `/api/health` | `/health` | Check the application response and version |
| `GET` | `/api/sample/invoice` | `/sample/invoice` | Download a synthetic sample PDF |
| `POST` | `/api/convert/html` | `/convert` | Convert to fixed or semantic HTML |
| `POST` | `/api/convert/docx` | `/docx` | Convert to Word |
| `POST` | `/api/convert/markdown` | `/markdown` | Extract Markdown |
| `POST` | `/api/convert/images` | `/images` | Export page images as a ZIP archive |
| `POST` | `/api/edit/replace-text` | | Replace PDF text and select style options |
| `POST` | `/api/ai/workspace-documents` | | Submit a PDF for background preparation (`202 Accepted`) |
| `GET` | `/api/ai/workspace-documents/{doc_id}` | | Read the preparation status |
| `POST` | `/api/ai/workspace-documents/{doc_id}/ask` | | Ask a source-backed question |
| `POST` | `/api/ai/workspace-documents/{doc_id}/report` | | Request an extractive report |
| `POST` | `/api/ai/workspace-documents/{doc_id}/retry` | | Retry failed preparation |
| `DELETE` | `/api/ai/workspace-documents/{doc_id}` | | Remove the workspace document |
| `POST` | `/api/ai/analytics/file` | | Compute document metrics from an upload |
| `GET` | `/api/ai/translate/glossaries` | | List available glossary targets and domains |
| `POST` | `/api/ai/translate` | | Apply a glossary to text |
| `POST` | `/api/ai/translate/file` | | Apply a glossary to an uploaded document |

Workspace request headers include `X-Workspace-Session`. Glossary responses identify the operation as `offline_glossary` and return changed and unchanged segment counts.

## Local development

Start from the root of a Vellakshya checkout. The project declares Python 3.12 through 3.14. Python 3.12 matches the container and CI. Node.js 20 matches frontend CI.

### Docker Compose

```bash
docker compose up --build
```

The workstation listens on `localhost:8000`. PostgreSQL with `pgvector` is exposed on `localhost:5432`. To also start Valkey on `localhost:6379`, run `docker compose --profile with-valkey up --build`. The container includes Tesseract and its English language data.

### Python virtual environment

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open `localhost:8000`. The server starts with SQLite unless `DATABASE_URL` is set. For local OCR, install Tesseract and the language data your PDFs need. Set `DOCUMENT_OCR_LANGUAGES` to select installed language packs and `VELLAKSHYA_SUMMARY_TESSDATA` if a custom Tesseract data directory is required.

## Tests and reproducible evaluation

From the project root with the Python development environment active:

```bash
python -m pip install -r requirements-dev.txt
npm ci
npx playwright install chromium

# Backend tests and targeted deterministic evaluation
python -m pytest tests/ -v
python -m pytest tests/evals/test_deterministic_evals.py -v

# Frontend unit tests, desktop and mobile E2E, API, and accessibility checks
npm run test:unit
npx playwright test

# Lint, formatting, and analysis-package type checks
ruff check .
ruff format --check .
mypy app/ai
```

[GitHub CI](.github/workflows/ci-full.yml) runs the backend with PostgreSQL, runs Ruff and Mypy, scans dependency licenses and vulnerabilities, and runs Vitest plus the Playwright browser suite. The Playwright job installs the Python development requirements because its PDF font fixture uses `pytest`.

The deterministic evaluation suite checks explicit fixture thresholds and behaviors:

| Check | What the fixture verifies |
| --- | --- |
| Retrieval Hit Rate@3 | At least 80% on the 25-question golden set, requiring the answer evidence on the expected page |
| PII detector recall | At least 90% on the mock PII documents |
| Page coordinates and citation schema | Rotation transforms and source-rectangle validation |
| Redaction | Sensitive fixture strings are absent from extracted text and decompressed bytes, and tested metadata is scrubbed |
| Untrusted document instructions | The fixture’s document instructions do not override the evidence query |

These are regression checks. Scores and latency from a specific run should be interpreted with its corpus, environment, and evaluation method.

## Production deployment

The [deployment workflow](.github/workflows/deploy-cloud-run.yml) uses GitHub OIDC and Google Cloud Workload Identity Federation. It runs on pushes to `main` and can also be started manually. It first verifies access to Cloud Run and Firebase Hosting in the `vellakshya-gcp` project.

1. Confirm the [CI workflow](.github/workflows/ci-full.yml) passed for the commit intended for release. CI and deployment are separate GitHub Actions workflows.
2. Enable the repository variable `GCP_DEPLOY_ENABLED` for the release. A push to `main` can deploy while it is enabled. For a manual run, choose `main` and uncheck `verify_only`.
3. Verify that both the `vellakshya` Cloud Run deployment and the Firebase Hosting deployment completed, then check `/api/health` and smoke-test the affected feature.
4. Return `GCP_DEPLOY_ENABLED` to `false` after a one-time release. Runs can still verify access while production deployment is disabled.

For setup and deeper release checks, see the [OIDC configuration guide](docs/GITHUB_OIDC_SETUP.md), [Cloud Run deployment checklist](docs/CLOUD_RUN_DEPLOYMENT_CHECKLIST.md), and [QA and release checklist](docs/QA_TEST_PLAN_AND_RELEASE_CHECKLIST.md).

## Architecture and validation references

The [architecture decision records](docs/adr/) document the evolution of the system. Some describe past model-backed designs, assumptions, or alternatives. The current PDF Analysis and glossary flows are governed by the deterministic runtime described above.

| Record | Subject |
| --- | --- |
| [ADR 0001](docs/adr/0001-hybrid-search-over-pure-vector.md) | Hybrid retrieval and reciprocal rank fusion |
| [ADR 0002](docs/adr/0002-postgresql-pgvector-vs-specialized-vector-dbs.md) | PostgreSQL and pgvector design rationale |
| [ADR 0003](docs/adr/0003-citations-by-chunk-id.md) | Server-resolved citations |
| [ADR 0004](docs/adr/0004-local-first-pii-detection.md) | Local statutory PII detection |
| [ADR 0005](docs/adr/0005-one-embedding-model-with-generation-only-fallback.md) | Historical model and fallback design |
| [ADR 0006](docs/adr/0006-pdf-work-in-process-pool.md) | Native PDF work in a process pool |
| [ADR 0007](docs/adr/0007-pymupdf-licensing-and-engine-abstraction.md) | PDF engine abstraction and browser fallback |
| [ADR 0008](docs/adr/0008-crdt-collaboration-and-yjs-sync.md) | Collaboration and synchronization design |

The [document analysis validation guide](docs/DOCUMENT_AI_VALIDATION.md) also records broader test scenarios and earlier implementation context.

---

## License and credits

Vellakshya is licensed under the [Apache License 2.0](LICENSE). Bundled dependencies and fonts retain their respective licenses.

**Author, lead architect, and engineering contributor:** Giri Manohar Vemula

[LinkedIn](https://www.linkedin.com/in/manoharv511) · [GitHub](https://github.com/ManoharVit)
