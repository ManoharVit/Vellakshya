from __future__ import annotations

import pymupdf
import pytest

from app.ai.prepared_pdf import answer_prepared, prepare_pdf, report_prepared


def table_pdf(header: str, values: list[str]) -> bytes:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        x = [50, 90, 295, 540]
        y = [100 + i * 28 for i in range(len(values) + 2)]
        for horizontal in y:
            page.draw_line((x[0], horizontal), (x[-1], horizontal))
        for vertical in x:
            page.draw_line((vertical, y[0]), (vertical, y[-1]))
        for i, row in enumerate(
            [
                ["#", header, "Details"],
                *[[str(n), value, "Additional information"] for n, value in enumerate(values, 1)],
            ]
        ):
            for j, text in enumerate(row):
                page.insert_text((x[j] + 5, y[i] + 18), text, fontsize=10)
        return pdf.tobytes()


@pytest.mark.parametrize(
    ("header", "values"),
    [
        ("HARBOR", ["Selwick", "Orin Cove", "Tarn Quay"]),
        ("SPECIMEN", ["A-3 moss", "B-8 lichen", "C-4 fern", "D-7 reed"]),
        ("PHASE", ["Mobilization", "Sampling", "Review"]),
    ],
)
def test_lists_unknown_table_values_with_verified_pages(header, values):
    payload = prepare_pdf(table_pdf(header, values))
    result = answer_prepared(payload, f"What are the {len(values)} {header.lower()}s?")
    assert result.answer.splitlines() == [f"{i}. {v}" for i, v in enumerate(values, 1)]
    assert len(result.citations) == len(values)
    assert {c.page for c in result.citations} == {1}
    assert not answer_prepared(payload, f"What are the 99 {header.lower()}s?").citations
    assert not answer_prepared(payload, "What are the fees?").citations
    report = report_prepared(payload, "all", "medium")
    assert report.findings
    assert all(value in report.findings[0].text for value in values)


def test_document_switch_does_not_return_another_table():
    first = prepare_pdf(table_pdf("HARBOR", ["Selwick", "Orin", "Tarn"]))
    second = prepare_pdf(table_pdf("PHASE", ["Build", "Review", "Close"]))
    assert "Selwick" in answer_prepared(first, "List the harbors").answer
    assert not answer_prepared(second, "List the harbors").citations
