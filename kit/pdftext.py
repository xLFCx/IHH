"""Decide whether a PDF is acceptable, and read its text page by page."""

import io
from pathlib import Path

from pypdf import PdfReader


class PdfRejected(Exception):
    """The reason is written for staff and shown on the intake log."""


# What staff should do about a packet that is too big (backlog G24: a scanned page is
# about 0.4 MB, and one live read takes at most ~22 MB, so ~50 pages per part).
SPLIT_HINT = (
    "Split the PDF into parts of 50 pages or fewer and send each part on its own"
)


def inspect(data: bytes, max_bytes: int, max_pages: int) -> int:
    if len(data) > max_bytes:
        raise PdfRejected(
            f"file is larger than {max_bytes // (1024 * 1024)} MB. {SPLIT_HINT}"
        )
    if not data.startswith(b"%PDF"):
        raise PdfRejected("not a PDF file")
    try:
        reader = PdfReader(io.BytesIO(data))
        encrypted = reader.is_encrypted
        pages = 0 if encrypted else len(reader.pages)
    except Exception as exc:
        raise PdfRejected("PDF could not be read") from exc
    if encrypted:
        raise PdfRejected("PDF is password protected")
    if pages < 1:
        raise PdfRejected("PDF has no pages")
    if pages > max_pages:
        raise PdfRejected(
            f"PDF has {pages} pages; the limit is {max_pages}. {SPLIT_HINT}"
        )
    return pages


def page_texts(path: Path) -> list[str]:
    reader = PdfReader(str(path))
    return [page.extract_text() or "" for page in reader.pages]
