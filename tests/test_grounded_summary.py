from __future__ import annotations

import json

import httpx
import pymupdf
import pytest

from app.ai.grounded_layout import Passage, page_passages, summary_passages
from app.ai.grounded_summary import (
    Source,
    _explain,
    _match_figures,
    _retains_requirements,
    _stays_close_to_sources,
    ranked_passages,
)


def test_model_findings_require_valid_source_ids_figures_and_second_check() -> None:
    recorded = []
    responses = [
        {
            "findings": [
                {"text": "Only transport is covered by the 47-credit approval.", "source_ids": [0]},
                {"text": "The approval provides 81 credits for transport.", "source_ids": [0]},
                {"text": "The archive opens in March.", "source_ids": [99]},
                {
                    "text": "The committee approved 47 credits for all transport and labor.",
                    "source_ids": [0],
                },
            ]
        },
        {"supported_finding_ids": [0]},
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        recorded.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": json.dumps(responses.pop(0))}})

    source = Source(487, "The committee approved 47 credits. The approval covers transport only.")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        findings = _explain(client, [source], 6)
    assert findings == [("Only transport is covered by the 47-credit approval.", [source])]
    checked = json.loads(recorded[1]["messages"][1]["content"])["findings"]
    assert [item["id"] for item in checked] == [0, 1]
    assert "81" not in json.dumps(checked)
    assert len(recorded) == 2


def test_summary_sources_filter_repeated_numbered_entries_and_keep_late_facts() -> None:
    passages = [
        Passage(page, f"Record {page} is an administrative entry.") for page in range(1, 500)
    ]
    passages.extend(
        [
            Passage(487, "The committee approved 47 credits for transport only."),
            Passage(500, "The archive reopens after the humidity audit passes."),
        ]
    )
    assert [p.page for p in ranked_passages(passages, pages=500)] == [487, 500]


def test_figures_preserve_sign_and_stated_qualifiers() -> None:
    assert _match_figures(
        "More than 187,000 job titles.", "The team analyzed over 187,000 job titles."
    )
    assert not _match_figures(
        "It analyzed 187,000 job titles.", "It analyzed over 187,000 job titles."
    )
    assert not _match_figures("The variance was 4.8%.", "Variance: -4.8%")


def test_numeric_claim_cannot_drop_an_explicit_eligibility_condition() -> None:
    source = Source(
        14, "Use AI to generate code, but demonstrate full understanding | Score: ~50–60%"
    )
    assert not _retains_requirements("Using AI tools earns ~50–60%.", [source])
    assert _retains_requirements("AI-assisted code earns ~50–60% with understanding.", [source])


def test_claim_cannot_add_unrelated_detail_to_a_supported_fact() -> None:
    assert not _stays_close_to_sources(
        "The project in Switzerland needs better analytics.",
        "The project requires better analytics.",
    )
    assert not _stays_close_to_sources(
        "The organization wants supplier collaboration through an existing workforce solution.",
        "The organization was looking for enhanced collaboration with strategic sourcing and suppliers.",
    )
    assert _stays_close_to_sources(
        "The archive reopening depends on passing an independent humidity audit.",
        "The archive will reopen after the independent humidity audit passes.",
    )


def test_reporting_keeps_worked_examples_out_of_summary_evidence() -> None:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "Sample Coding Exercise", fontsize=16)
        page.insert_text(
            (72, 105),
            "An illustration has students write a program that reads a CSV file.",
            fontsize=11,
        )
        page.insert_text((72, 138), "Excellent Approach:", fontsize=13)
        page.insert_text((72, 167), "Sort the demonstration data by descending order.", fontsize=11)
        page.insert_text((72, 214), "Enrollment Rules", fontsize=16)
        page.insert_text((72, 244), "Applicants must submit the form before May.", fontsize=11)
        results = summary_passages(page, page_passages(page))
    assert all(
        "CSV" not in result.text and "demonstration" not in result.text for result in results
    )
    assert any("before May" in result.text for result in results)


def test_chat_overview_uses_ocr_report_for_question_sheets(monkeypatch) -> None:
    from app.ai import grounded_summary
    from app.ai.grounded import answer_pdf

    lines = [
        "Safety practice",
        "1.How do you check the pressure gauge?",
        "2.Which valve should",
        "you close first?",
        "3.Explain why an inspection label is required.",
    ]
    outline = grounded_summary._question_outline(1, lines)
    assert outline is not None
    body, evidence = outline
    scan = grounded_summary.ScannedPage(evidence, (body, evidence))
    monkeypatch.setattr(grounded_summary, "enabled", lambda: True)
    monkeypatch.setattr(
        "app.ai.local_retrieval.embed", lambda texts, **kw: [[1.0, 0.0] for _ in texts]
    )
    monkeypatch.setattr(grounded_summary, "scanned_evidence", lambda pdf, pages: {1: scan})

    def no_model(sources, limit):
        raise AssertionError("A complete numbered outline can be extracted directly.")

    monkeypatch.setattr(grounded_summary, "explain", no_model)
    with pymupdf.open() as pdf:
        pdf.new_page()
        data = pdf.tobytes()
    answer = answer_pdf(data, "Summarize this document")
    assert "Safety practice has 3 numbered questions and prompts." in answer.answer
    assert "Which valve should you close first?" in answer.answer
    assert "1 scanned page" in answer.answer
    assert {citation.page for citation in answer.citations} == {1}
    assert answer_pdf(data, "Explain this PDF in plain English").answer == answer.answer


def test_unreadable_summary_is_distinct_from_a_missing_fact() -> None:
    from app.ai.grounded import CANNOT_ANSWER, answer_pdf

    with pymupdf.open() as pdf:
        pdf.new_page()
        data = pdf.tobytes()
    assert answer_pdf(data, "Summarize this document").answer == (
        "I couldn't read enough text to summarize this PDF."
    )
    assert answer_pdf(data, "What is the budget?").answer == CANNOT_ANSWER


@pytest.mark.parametrize(
    ("source", "claim", "supported"),
    [
        ("The review may improve safety.", "The safety review improves safety.", False),
        ("The review may improve safety.", "The safety review must improve safety.", False),
        ("The review may improve safety.", "The safety review could improve safety.", True),
        ("Reviewers should check the archive.", "Reviewers must check the archive.", False),
        (
            "Reviewers must check the archive.",
            "The archive check is mandatory for reviewers.",
            True,
        ),
        ("Applicants may travel but must register.", "Applicants must register.", True),
        (
            "The facility opens after clearance passes. The budget is 10 credits.",
            "The budget provides 10 credits.",
            True,
        ),
        (
            "For a revised request, it implies that the response contains updated content.",
            "Revised requests contain updated response content.",
            False,
        ),
        ("The review process is lengthy.", "The review process is", False),
        ("The review process is lengthy.", "The review process is.", False),
        (
            "The archive opens after the independent humidity audit passes.",
            "The archive opens.",
            False,
        ),
        (
            "The archive opens after the independent humidity audit passes.",
            "The archive opens after passing its humidity audit.",
            True,
        ),
        (
            "For a revised request, it implies that the response contains updated content.",
            "A revised request requires updated response content.",
            False,
        ),
    ],
)
def test_summary_guards_remain_effective_when_model_verification_is_wrong(
    monkeypatch, source: str, claim: str, supported: bool
) -> None:
    from app.ai import grounded_summary

    def generate(client, instructions, content, schema, *, tokens):
        if schema is grounded_summary.Draft:
            return schema(findings=[{"text": claim, "source_ids": [0]}])
        return schema(supported_finding_ids=[0])

    monkeypatch.setattr(grounded_summary, "_generate", generate)
    evidence = Source(1, source)
    result = _explain(None, [evidence], 1)
    assert result == ([(claim, [evidence])] if supported else [])
