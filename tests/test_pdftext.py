import io

import pytest
from pypdf import PdfWriter

from kit import config, pdftext

SAMPLE = config.ROOT / "samples" / "01-clean-orange.pdf"
MB = 1024 * 1024


def test_good_pdf_returns_its_page_count_and_text():
    data = SAMPLE.read_bytes()
    assert pdftext.inspect(data, 25 * MB, 200) == 11
    texts = pdftext.page_texts(SAMPLE)
    assert len(texts) == 11 and "Patient name: Marisol Quintero-Hale" in texts[0]


@pytest.mark.parametrize(
    "data,match",
    [
        (b"\xff\xd8\xff\xe0 this is a jpeg", "not a PDF"),
        (b"", "not a PDF"),
        (b"%PDF-1.7\nthis is not really a pdf body", "could not be read"),
    ],
)
def test_non_pdfs_are_rejected_with_a_plain_reason(data, match):
    with pytest.raises(pdftext.PdfRejected, match=match):
        pdftext.inspect(data, 25 * MB, 200)


def test_oversize_and_too_long_are_rejected():
    data = SAMPLE.read_bytes()
    with pytest.raises(pdftext.PdfRejected, match="larger than 0 MB"):
        pdftext.inspect(data, 100, 200)
    with pytest.raises(pdftext.PdfRejected, match="11 pages; the limit is 3"):
        pdftext.inspect(data, 25 * MB, 3)


def test_password_protected_pdf_is_rejected():
    writer = PdfWriter()
    writer.append(str(SAMPLE))
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)
    with pytest.raises(pdftext.PdfRejected, match="password protected"):
        pdftext.inspect(buf.getvalue(), 25 * MB, 200)
