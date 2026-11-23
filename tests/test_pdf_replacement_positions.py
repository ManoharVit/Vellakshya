import pymupdf
import pytest

from app.services import editor


@pytest.mark.parametrize("positions", [(50, 330), (50, 150, 250)])
def test_replace_all_preserves_separated_runs(positions):
    with pymupdf.open() as source:
        page = source.new_page()
        for x in positions:
            page.insert_text((x, 80), "Data")
            page.insert_text((x + 40, 80), "unchanged")
        original = source.tobytes()
        before = page.search_for("Data")
        neighbors = page.search_for("unchanged")
    result, count = editor.replace_text(original, "Data", "Date")
    with pymupdf.open(stream=result, filetype="pdf") as output:
        after = output[0].search_for("Date")
        assert count == len(positions)
        assert len(after) == len(before)
        for expected, actual in zip(before, sorted(after, key=lambda r: r.x0)):
            assert actual.x0 == pytest.approx(expected.x0, abs=0.02)
            assert actual.y0 == pytest.approx(expected.y0, abs=0.02)
        for expected, actual in zip(neighbors, output[0].search_for("unchanged")):
            assert tuple(actual) == pytest.approx(tuple(expected), abs=0.02)

    # Compare the rendered result with an independently drawn expected page.
    with pymupdf.open() as expected:
        page = expected.new_page()
        for x in positions:
            page.insert_text((x, 80), "Date")
            page.insert_text((x + 40, 80), "unchanged")
        with pymupdf.open(stream=result, filetype="pdf") as output:
            actual_pixels = output[0].get_pixmap(matrix=pymupdf.Matrix(2, 2)).samples
        expected_pixels = page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).samples
        assert len(actual_pixels) == len(expected_pixels)
        assert max(abs(a - b) for a, b in zip(actual_pixels, expected_pixels)) <= 1


def test_replace_all_does_not_shift_overlapping_adjacent_pdf_lines():
    with pymupdf.open() as source:
        page = source.new_page(width=612, height=300)
        page.insert_text((50, 80), "Data left line", fontsize=12)
        page.insert_text((330, 72), "right Data tail", fontsize=12)
        original = source.tobytes()
        right_before = page.search_for("right")[0]

    result = editor.replace_text(original, "Data", "Data Values", preserve_style=False)

    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as output:
        right_after = output[0].search_for("right")[0]
        replacements = output[0].search_for("Data Values")

        assert result.count == 2
        assert len(replacements) == 2
        assert right_after.x0 == pytest.approx(right_before.x0, abs=0.02)


def test_long_replacement_is_horizontally_fitted_inside_margin():
    with pymupdf.open() as source:
        page = source.new_page(width=612, height=300)
        page.insert_text(
            (360, 80),
            "Data Mining and Data Analysis?",
            fontsize=12,
        )
        original_line = page.get_text("dict")["blocks"][0]["lines"][0]
        original_height = original_line["bbox"][3] - original_line["bbox"][1]
        original = source.tobytes()

    result = editor.replace_text(original, "Data", "Data Values", preserve_style=False)

    with pymupdf.open(stream=result.pdf_bytes, filetype="pdf") as output:
        page = output[0]
        replacements = page.search_for("Data Values")
        affected_spans = [
            span
            for block in page.get_text("dict").get("blocks", [])
            if block.get("type") == 0
            for line in block.get("lines", [])
            for span in line.get("spans", [])
            if span.get("origin", (0, 0))[1] == pytest.approx(80, abs=0.1)
        ]

        assert result.count == 2
        assert len(replacements) == 2
        assert max(span["bbox"][2] for span in affected_spans) <= 577
        output_height = max(span["bbox"][3] for span in affected_spans) - min(
            span["bbox"][1] for span in affected_spans
        )
        assert output_height == pytest.approx(original_height, abs=0.1)
        assert any("condensed an expanded line" in warning for warning in result.warnings)
