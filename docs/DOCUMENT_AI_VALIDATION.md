# Document AI configuration and validation

The UI uploads each active PDF version to `/api/ai/workspace-documents`. An opaque workspace-session header scopes its index, answers and cached summary. Stages are queued, indexing, indexed, summarizing, ready, or an explicit failure. Indexing and summarization have separate bounded workers so chat does not wait for a summary. A shared PostgreSQL `DATABASE_URL` is required across API instances. SQLite is suitable for a local single-instance workstation. Database tables are additive and created at startup.

## Configure local semantic AI

The application does not train a model. `DOCUMENT_AI_PROVIDER=none` (the code default) provides extractive section/fact/table answers and source reports. It must not be described as learned semantic search. For semantic retrieval and model-assisted explanations, run the installed Ollama service with `nomic-embed-text:latest` and `qwen3:4b` available, then start the API with:

```bash
DOCUMENT_AI_PROVIDER=ollama \
DOCUMENT_AI_URL=http://127.0.0.1:11434 \
DOCUMENT_EMBED_MODEL=nomic-embed-text:latest \
DOCUMENT_CHAT_MODEL=qwen3:4b \
./.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Changing embedding weights requires rebuilding the document indexes. Use pinned model tags for repeatable deployments. For long reports, an extractive map ranks candidates across contiguous document regions before bounded model batches. This limits inference cost and can omit low-ranked details. The report exposes candidate-page and final citation-page coverage. A short summary is not an exhaustive audit.

The configurable cosine floor `DOCUMENT_RETRIEVAL_MIN_COSINE` defaults to 0.60 and needs calibration against independent documents when the embedding model changes. A provider failure is surfaced as a retryable preparation/search error. No web search is performed by the pipeline.

The CPU Docker image installs Tesseract English. Set `DOCUMENT_OCR_LANGUAGES` and install matching traineddata for other languages. `VELLAKSHYA_SUMMARY_TESSDATA` can specify a traineddata directory. Unreadable or over-budget pages remain explicit in the report. Pixel, document-size and stage-time limits still apply.

The API image does not include an inference server or model weights. A Cloud Run deployment needs an appropriately provisioned model sidecar/service, shared database and stable signing keys before semantic AI can be enabled. The existing GPU/PaddleOCR and worker-pool manifests are infrastructure templates and are not evidence of provisioned resources. This change does not provision a GPU or claim a functioning Adobe cloud conversion integration.

The conversion queue uses `JOB_ARTIFACTS_DIR` for input and output bytes. API and standalone workers must share that volume and a real Redis/Valkey broker. Start a standalone conversion consumer with `python -m app.worker.queue_runner`. Fakeredis is a single-process development fallback. Leases prevent simultaneous execution and recover interrupted work after expiry. Job input files are retained until a terminal state and purged with their retention policy.

## Automated checks

```bash
./.venv/bin/pytest tests/ -q
./.venv/bin/ruff check app/ scripts/ tests/
./.venv/bin/mypy app/ai
npm run test:unit
npx playwright test
```

`tests/test_pipeline_regressions.py` checks arbitrary section names and cross-page continuation, missing information, header-only refusal, actual embedding provenance, form flattening, shared worker inputs, fabricated-answer rejection and truthful benchmark statuses. The existing draft `tests/test_document_ai_regressions.py` is preserved.

Run actual-model evaluation using locally supplied PDFs and independently authored answer/source/page facts:

```bash
DOCUMENT_AI_PROVIDER=ollama ./.venv/bin/python scripts/benchmark_document_ai.py \
  --manifest tests/evals/document_ai_cases.json \
  --pdf-root /path/to/your/PDFs \
  --output /tmp/document-ai-results.json \
  --summaries
```

The included manifest is a regression set used during development. It is not a frozen held-out assessment. The harness requires all declared facts and correct page evidence, records timings and source-binding checks, returns a failing exit code when cases fail, and marks model summaries for human review. Source-binding checks cannot establish semantic entailment or promise zero hallucinations. OCR evaluations require independently reviewed scan ground truth.

## Manual acceptance cases

Run in Firefox and record the PDF name, question/action, answer, citation pages, latency, and whether it fully answers the request.

| ID | Action | Expected result |
| --- | --- | --- |
| M01 | Upload an unrelated, previously unused PDF. Wait for preparation, then ask a factual question. | No example-specific setup. The answer is supported by the active PDF and its citations. |
| M02 | Ask for a named list or section continued across pages. | All relevant items appear, including continuation pages; the next section is excluded. A heading alone fails this case. |
| M03 | Ask a paraphrased question using different wording from the source. | Correct evidence is retrieved, the answer addresses the requested relationship, and unrelated passages are excluded. Record false refusals. |
| M04 | Ask about a fee, date or fact that is absent. | The assistant states it cannot answer from the document and shows no citations. |
| M05 | Ask for every item in a numbered table. | Complete, correctly ordered values with correct page references and no mixing of columns. |
| M06 | Generate short, medium and detailed reports on the same PDF. | Concise default, meaningful added detail, source quotations and explicit unreadable-page/summary-evidence coverage. Manually check names, numbers, scope, conditions and negation. |
| M07 | Upload a large real PDF, then ask about facts near the beginning, middle and end. | Upload is acknowledged before background preparation completes. Chat becomes ready independently of summary generation. No artificial answer-stream delays. Record preparation, first-answer and repeat-answer times separately. |
| M08 | Upload a scanned or mixed PDF. | OCR contributes to both QA and reports. Missing traineddata or unreadable pages are exposed; no invented text. |
| M09 | Switch documents while a question/report is running, then ask the same question. | Old results do not replace the current document's result. Citations cannot navigate a different version. |
| M10 | Retry a failed preparation, restart the worker during preparation, then repeat. | A lease permits recovery and there is no duplicate successful result. |
| M11 | Use another workspace session, or delete/expire the document after caching an answer. | Other sessions cannot access it. Cached answers and late worker results cannot resurrect it. |
| M12 | Stop the local model service after upload and ask a semantic question. | A clear temporary failure replaces any fabricated answer or success message. Restore the service and retry. |
| M13 | Replace equal-length text and copy the exported paragraph. | Old text is removed; the new line has coherent spacing and preserves its baseline. Check Chrome and Acrobat as well as Firefox. |
| M14 | Insert `₹500 — café, naïve`, then export and copy it. | Glyphs render and extract correctly with an embedded covering font. Configure `PDF_UNICODE_FONT` on platforms without a suitable system font. |
| M15 | Replace a complete line with a longer paragraph; insert lines near a footer. | Simple text wraps and following text moves safely; inserted overflow uses free space on subsequent pages. Graphics/table layouts needing reconstruction return an explicit error instead of clipping. Full Word-style repagination is not implemented. |
| M16 | Fill a PDF form with flattening enabled. | Values remain visible and no interactive widgets remain. |

Human review is required for summary factuality and ambiguous document layouts. Send a failing PDF/question and the correct source page; preserve it as an independent regression before changing the implementation.
