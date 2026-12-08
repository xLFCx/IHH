"""Backlog G24: a packet too big to take or to read says what staff should do."""

import pytest

from kit import extract, pdftext, schema


def test_a_file_over_the_size_limit_says_to_split_it():
    with pytest.raises(pdftext.PdfRejected) as exc:
        pdftext.inspect(b"%PDF" + b"x" * 2048, 1024, 200)
    assert "larger than" in str(exc.value) and "50 pages or fewer" in str(exc.value)


def test_too_many_pages_says_to_split_it(sample):
    data = sample("01-clean-orange")
    with pytest.raises(pdftext.PdfRejected) as exc:
        pdftext.inspect(data, 100 * 1024 * 1024, 1)
    assert "the limit is 1" in str(exc.value) and pdftext.SPLIT_HINT in str(exc.value)


def test_a_pdf_too_big_for_a_live_read_says_to_split_it(tmp_path, make_settings):
    big = tmp_path / "big.pdf"
    big.write_bytes(b"%PDF" + b"x" * (extract.LIVE_MAX_PDF_BYTES + 1))
    s = make_settings(EXTRACT_MODE="live", ANTHROPIC_API_KEY="dummy")
    with pytest.raises(schema.ExtractionError) as exc:
        extract.extract(big, "sha", s, client=object(), allow=None)
    assert "too large to send" in str(exc.value) and "50 pages or fewer" in str(
        exc.value
    )
