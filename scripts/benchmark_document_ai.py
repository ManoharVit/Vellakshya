"""Evaluate prepared document QA against human-authored facts and source/page oracles.

This measures answer completeness and citation binding, not semantic hallucination immunity.
Run with DOCUMENT_AI_PROVIDER=ollama to exercise actual local inference.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pymupdf

from app.ai.grounded import CANNOT_ANSWER
from app.ai.prepared_pdf import PreparedPdf, answer_prepared, prepare_pdf, report_prepared


def normalized(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"(?<=\w)[‐‑-]\s+(?=\w)", "", text)
    return " ".join(text.split())


def citation_verified(citation, pdf, prepared) -> bool:
    if not 1 <= citation.page <= len(pdf):
        return False
    page = pdf[citation.page - 1]
    quote = normalized(citation.quote)
    if quote in normalized(page.get_text()):
        return True
    for passage in prepared.contexts + prepared.passages:
        if (
            passage.page != citation.page
            or quote not in normalized(passage.text)
            or not passage.cells
        ):
            continue
        if all(
            normalized(page.get_text(clip=pymupdf.Rect(cell.rect))) == normalized(cell.text)
            and normalized(page.get_text(clip=pymupdf.Rect(cell.header_rect)))
            == normalized(cell.header)
            for cell in passage.cells
        ):
            return True
    # OCR needs independently reviewed image/text ground truth, not a native-text assertion.
    return False


def evaluate(pdf_path: Path, cases: list[dict], summary: bool = False) -> dict:
    data = pdf_path.read_bytes()
    start = time.perf_counter()
    payload = prepare_pdf(data)
    prepared = PreparedPdf.model_validate_json(payload)
    result = dict(
        document=pdf_path.name,
        pages=prepared.page_count,
        model=prepared.embedding_model,
        index_seconds=round(time.perf_counter() - start, 3),
        index_bytes=len(payload.encode()),
        questions=[],
    )
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        for case in cases:
            start = time.perf_counter()
            answer = answer_prepared(payload, case["question"])
            binding = all(citation_verified(c, pdf, prepared) for c in answer.citations)
            checks = []
            for fact in case.get("facts", []):
                quoted = " ".join(c.quote for c in answer.citations if c.page == fact["page"])
                checks.append(
                    normalized(fact["answer_fragment"]) in normalized(answer.answer)
                    and normalized(fact["source_fragment"]) in normalized(quoted)
                )
            abstain = answer.answer == CANNOT_ANSWER and not answer.citations
            passed = (
                abstain if case.get("must_abstain") else bool(checks) and all(checks) and binding
            )
            result["questions"].append(
                dict(
                    question=case["question"],
                    answer=answer.answer,
                    citations=[c.model_dump() for c in answer.citations],
                    seconds=round(time.perf_counter() - start, 3),
                    facts_passed=sum(checks),
                    facts_total=len(checks),
                    citation_binding=binding,
                    passed=passed,
                )
            )
        if summary:
            start = time.perf_counter()
            report = report_prepared(payload, "all", "medium")
            result["summary"] = dict(
                seconds=round(time.perf_counter() - start, 3),
                report=report.model_dump(),
                requires_human_review=True,
                citation_binding=all(
                    citation_verified(c, pdf, prepared)
                    for finding in report.findings
                    for c in finding.citations
                ),
            )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--pdf-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summaries", action="store_true")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    results = []
    for entry in manifest["documents"]:
        try:
            result = evaluate(args.pdf_root / entry["file"], entry["cases"], args.summaries)
        except Exception as error:
            result = {"document": entry["file"], "error": type(error).__name__, "passed": False}
        results.append(result)
        args.output.write_text(
            json.dumps({"results": results, "human_summary_review_required": True}, indent=2)
        )
    return int(any("error" in r or any(not q["passed"] for q in r["questions"]) for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
