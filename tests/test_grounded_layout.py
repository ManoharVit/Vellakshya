from __future__ import annotations

import pymupdf as fitz
import pytest

from app.ai.grounded import CANNOT_ANSWER, answer_pdf, report_pdf


@pytest.fixture
def maintenance_brief() -> bytes:
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((52, 48), "Facility maintenance brief", fontsize=18)
        lines = [
            "You must submit the inspection log within 7 days of",
            "receiving the repair notice.",
            "Inspections typically last 45 minutes.",
            "Q: What if the main switch fails?",
            "Call the on-duty technician.",
            "The vendor may provide an estimate for",
        ]
        for index, line in enumerate(lines):
            y = (83, 99, 145, 180, 196, 247)[index]
            page.insert_text((52, y), line, fontsize=11)

        for row, values in enumerate(
            [
                ("Activity", "Duration", "Scope"),
                ("Filter maintenance", "30-45 min", "Check pressure and mounting brackets"),
            ]
        ):
            for column, value in enumerate(values):
                x = (52, 207, 309, 550)[column]
                right = (207, 309, 550)[column]
                top = 320 + row * 22
                page.draw_rect(fitz.Rect(x, top, right, top + 22), width=1)
                page.insert_text((x + 4, top + 15), value, fontsize=10)
        return doc.tobytes()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (
            "How many days after receiving the repair notice must I submit the inspection log?",
            "within 7 days of receiving the repair notice.",
        ),
        ("How long does an inspection typically last?", "45 minutes"),
        ("How long is filter maintenance?", "Duration: 30-45 min"),
        ("What should I do if the main switch fails?", "Call the on-duty technician."),
    ],
)
def test_unseen_document_questions_use_cited_evidence(
    maintenance_brief: bytes, question: str, expected: str
) -> None:
    answer = answer_pdf(maintenance_brief, question)
    assert expected in answer.answer
    assert answer.citations[0].page == 1


@pytest.mark.parametrize(
    "question",
    [
        "How long is filter replacement?",
        "How many days after approving the repair notice must I submit the inspection log?",
        "What should I do if the backup switch fails?",
        "How long does an inspection last for a new facility?",
    ],
)
def test_related_but_different_questions_are_declined(
    maintenance_brief: bytes, question: str
) -> None:
    answer = answer_pdf(maintenance_brief, question)
    assert answer.answer == CANNOT_ANSWER
    assert answer.citations == []


def test_report_preserves_complete_deadline_and_labeled_cells(maintenance_brief: bytes) -> None:
    report = report_pdf(maintenance_brief, "all", "detailed")
    quotes = [quote.quote for section in report.sections for quote in section.citations]
    assert (
        "You must submit the inspection log within 7 days of receiving the repair notice." in quotes
    )
    assert any("Activity: Filter maintenance | Duration: 30-45 min" in quote for quote in quotes)
    assert not any("The vendor may provide an estimate for" in quote for quote in quotes)


def test_clipped_late_background_keeps_visible_text_and_excludes_covered_text() -> None:
    from app.ai.grounded_layout import page_passages

    with fitz.open() as pdf:
        page = pdf.new_page(width=595, height=842)
        page.insert_text((72, 100), "Visible cargo leaves on Tuesday.")
        page.insert_text((72, 200), "Clipped cover conceals this text.")
        page.insert_text((72, 350), "Unclipped cover conceals this text.")
        page.draw_rect(page.rect, color=None, fill=(1, 1, 1))
        xref = page.get_contents()[-1]
        pdf.update_stream(xref, b"q 50 632 450 40 re W n\n" + pdf.xref_stream(xref) + b"\nQ")
        page.draw_rect((50, 330, 550, 365), color=None, fill=(1, 1, 1))
        assert "Clipped cover" in page.get_text()
        quotes = " ".join(item.text for item in page_passages(page))
        assert "Visible cargo leaves on Tuesday." in quotes
        assert "Clipped cover" not in quotes
        assert "Unclipped cover" not in quotes
