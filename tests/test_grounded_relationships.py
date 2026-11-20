from __future__ import annotations

from pathlib import Path

import pymupdf as fitz
import pytest

from app.ai.grounded import CANNOT_ANSWER, answer_pdf, report_pdf

_DATA = Path(__file__).resolve().parents[1] / "test-data"


@pytest.fixture
def scoring_guide() -> bytes:
    with fitz.open() as pdf:
        page = pdf.new_page()
        for y, line in (
            (55, "The inspections are conducted by the on-duty technicians."),
            (75, "Once we publish the exam scores, applicants scoring at least 65%"),
            (91, "will be notified of their placement result."),
            (118, "Integrity carries the highest weight at 60%."),
        ):
            page.insert_text((52, y), line, fontsize=11)

        for top, rows in (
            (165, [("Dimension", "Weight"), ("Integrity", "60%"), ("Access", "40%")]),
            (
                310,
                [
                    ("Activity", "Scoring"),
                    ("Inspection", "Reference help gets 70%."),
                    ("Calibration", "Reference help gets 15% penalty."),
                ],
            ),
        ):
            for row, columns in enumerate(rows):
                for column, value in enumerate(columns):
                    left, right = (52, 225) if column == 0 else (225, 500)
                    y = top + row * 21
                    page.draw_rect((left, y, right, y + 21), width=1)
                    page.insert_text((left + 5, y + 15), value, fontsize=10)
        return pdf.tobytes()


@pytest.mark.parametrize(
    ("question", "evidence"),
    [
        ("Who conducts the inspections?", "on-duty technicians"),
        ("What exam score triggers placement-result notification?", "at least 65%"),
        ("Which dimension has the highest weight?", "Integrity carries the highest weight at 60%"),
        ("What score can I get if I use reference tools during inspection?", "gets 70%"),
        ("What exam score guarantees placement?", None),
        ("Who conducts the audits?", None),
        ("What score can I get if I use reference tools during calibration?", None),
        ("What score can I get if I use online reference tools during inspection?", None),
    ],
)
def test_answers_preserve_requested_relationship(
    scoring_guide: bytes, question: str, evidence: str | None
) -> None:
    result = answer_pdf(scoring_guide, question)
    if evidence is None:
        assert result.answer == CANNOT_ANSWER
        assert not result.citations
    else:
        assert evidence in result.answer
        assert result.citations[0].page == 1


@pytest.mark.parametrize(
    ("question", "match"),
    [
        ("What is the budget for Security & Cryptographic Audit?", "Budget (USD): $480,000"),
        ("What is the actual for Core Infrastructure Engineering?", "Actual (USD): $1,380,000"),
        ("What is the budget in EUR for Security & Cryptographic Audit?", CANNOT_ANSWER),
        ("What is the budget for Human Resources?", CANNOT_ANSWER),
    ],
)
def test_existing_table_with_horizontal_rules(question: str, match: str) -> None:
    data = (_DATA / "synthetic" / "synthetic_table.pdf").read_bytes()
    answer = answer_pdf(data, question)
    assert match in answer.answer
    assert bool(answer.citations) is (match != CANNOT_ANSWER)


def test_existing_two_column_pdf_keeps_each_column_separate() -> None:
    data = (_DATA / "sample-pdfs" / "multicolumn.pdf").read_bytes()
    report = report_pdf(data, "all", "detailed")
    assertions = {quote.quote for section in report.sections for quote in section.citations}
    assert "Col 1: Growth exceeded 15% across European regions." in assertions
    assert "Col 2: Domestic markets retained strong stability." in assertions
    assert not any("Col 1:" in text and "Col 2:" in text for text in assertions)
