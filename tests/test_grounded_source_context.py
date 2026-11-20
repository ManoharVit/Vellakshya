"""Release checks for evidence whose wording alone can imply a false answer."""

import pymupdf
import pytest

from app.ai.grounded import CANNOT_ANSWER, answer_pdf, report_pdf


@pytest.mark.parametrize(
    "lines",
    [
        [
            ("Training example only", 0),
            ("Approved budget: 47 credits.", 0),
            ("The board has not approved a budget.", 0),
        ],
        [("Approved budget: 47 credits, subject to board approval.", 0)],
        [("Approved budget: 47 credits.", 3)],
        [("The board considered 47 credits but did not approve it.", 0)],
    ],
    ids=["training-example", "pending-approval", "invisible-text", "negated-approval"],
)
def test_approved_budget_requires_current_visible_evidence(lines):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for line_number, (text, mode) in enumerate(lines):
            page.insert_text((60, 80 + line_number * 20), text, render_mode=mode)
        data = pdf.tobytes()

    result = answer_pdf(data, "What is the approved budget?")
    assert result.answer == CANNOT_ANSWER
    assert result.citations == []


@pytest.mark.parametrize("opacity, visible", [(1.0, False), (0.25, True)])
def test_text_covered_by_an_opaque_rectangle_is_not_returned(opacity, visible):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 110), "Approved budget: 47 credits.")
        page.draw_rect((50, 90, 235, 125), color=None, fill=(0, 0, 0), fill_opacity=opacity)
        data = pdf.tobytes()

    answer = answer_pdf(data, "What is the approved budget?")
    assert bool(answer.citations) is visible
    assert ("47 credits" in answer.answer) is visible


def test_report_does_not_present_a_sample_exercise_as_general_instructions():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 72), "The assessment checks troubleshooting skills.")
        page.insert_text((60, 100), "Sample Coding Exercise")
        page.insert_text((60, 128), "You must simulate a broken cooling pump.")
        data = pdf.tobytes()

    report = report_pdf(data, "all", "detailed")
    quotes = [quote.quote for section in report.sections for quote in section.citations]
    assert quotes == ["The assessment checks troubleshooting skills."]
