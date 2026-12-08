"""Give scanned packets a text layer before they are read. Local OCR, no API calls.

Referral packets are often faxes: page images with no text, some sideways. Claude
can read the images, but checking its quotes against the page needs text, and so
does the page view. ocrmypdf (Tesseract) adds an invisible text layer, turns
pages upright, and skips pages that already have text. If it is missing, fails or
runs too long, the packet is read as it came: OCR only ever adds."""

import logging
import shutil
import subprocess
from pathlib import Path

from kit import pdftext

log = logging.getLogger(__name__)

BINARY = shutil.which("ocrmypdf")
RUN = subprocess.run
TIMEOUT_SECONDS = 180  # the floor; a big scan gets more, see timeout_for()
SECONDS_PER_PAGE = 2  # measured ~0.9 s a page on fog, with headroom
TIMEOUT_CAP = 900  # never longer than a web request may run (gunicorn --timeout)
# A page with fewer characters than this has no usable text layer.
MIN_PAGE_CHARS = 20


def timeout_for(pages: int) -> int:
    """Seconds OCR may take: a flat floor would cut a several-hundred-page packet off."""
    return min(TIMEOUT_CAP, max(TIMEOUT_SECONDS, SECONDS_PER_PAGE * int(pages or 0)))


def needs_text(path: str) -> bool:
    try:
        texts = pdftext.page_texts(Path(path))
    except Exception:  # noqa: BLE001 - an unreadable file is not OCR's problem
        return False
    return any(len(t.strip()) < MIN_PAGE_CHARS for t in texts)


def _pages(doc) -> int:
    try:
        return int(doc["pages"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def prepare(conn, doc) -> str:
    """The path to read this document from, adding a text layer once if needed."""
    path = doc["path"]
    if BINARY is None or path.endswith(".ocr.pdf") or not needs_text(path):
        return path
    target = str(Path(path).with_suffix(".ocr.pdf"))
    args = [
        BINARY,
        "--skip-text",
        "--rotate-pages",
        "--output-type",
        "pdf",
        "--optimize",
        "0",
        "--jobs",
        "2",
        "-l",
        "eng",
        "--quiet",
        path,
        target,
    ]
    try:
        result = RUN(args, capture_output=True, timeout=timeout_for(_pages(doc)))
        ok = result.returncode == 0 and Path(target).exists()
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("OCR for document %s did not finish: %s", doc["id"], exc)
        ok = False
    else:
        if not ok:
            log.warning(
                "OCR for document %s failed (exit %s)", doc["id"], result.returncode
            )
    if not ok:
        Path(target).unlink(missing_ok=True)
        return path
    with conn:
        conn.execute("UPDATE document SET path = ? WHERE id = ?", (target, doc["id"]))
    log.info("document %s: text layer added", doc["id"])
    return target
