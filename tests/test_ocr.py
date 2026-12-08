"""Scanned packets get a text layer (local OCR) before they are read."""

import io
import shutil
import subprocess

import pytest

from kit import ocr, pdftext, pipeline


def scanned_pdf() -> bytes:
    """A page with marks but no text layer, like a fax scan."""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    page = canvas.Canvas(buf)
    page.rect(72, 72, 300, 200, fill=1)
    page.showPage()
    page.save()
    return buf.getvalue()


class FakeRun:
    """Stands in for running ocrmypdf: writes a PDF that has text at the output path."""

    def __init__(self, sample, returncode=0, raises=None):
        self.calls = []
        self.sample = sample
        self.returncode = returncode
        self.raises = raises

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises:
            raise self.raises
        if self.returncode == 0:
            with open(args[-1], "wb") as out:
                out.write(self.sample("01-clean-orange"))
        return subprocess.CompletedProcess(args, self.returncode, b"", b"ocr said no")


@pytest.fixture
def fake_run(monkeypatch, sample):
    run = FakeRun(sample)
    monkeypatch.setattr(ocr, "RUN", run)
    monkeypatch.setattr(ocr, "BINARY", "/usr/bin/ocrmypdf")
    return run


def stored(conn, settings, data, name="scan.pdf"):
    rid, _ = pipeline.ingest_pdf(conn, settings, data, name, "upload")
    return conn.execute(
        "SELECT * FROM document WHERE referral_id = ?", (rid,)
    ).fetchone()


def test_pdf_with_text_is_left_alone(conn, settings, sample, fake_run):
    doc = stored(conn, settings, sample("01-clean-orange"))
    assert ocr.prepare(conn, doc) == doc["path"]
    assert fake_run.calls == []


def test_scanned_pdf_gets_a_text_layer(conn, settings, fake_run):
    doc = stored(conn, settings, scanned_pdf())
    path = ocr.prepare(conn, doc)
    assert path.endswith(".ocr.pdf") and path != doc["path"]
    assert any(pdftext.page_texts(path))
    args, kwargs = fake_run.calls[0]
    assert "--skip-text" in args and "--rotate-pages" in args
    assert args[-2:] == [doc["path"], path] and kwargs["timeout"] == ocr.TIMEOUT_SECONDS
    row = conn.execute("SELECT path, sha256 FROM document WHERE id = ?", (doc["id"],))
    after = row.fetchone()
    # The text layer is used from now on; the original's hash still identifies it.
    assert after["path"] == path and after["sha256"] == doc["sha256"]


def test_a_text_layer_is_made_only_once(conn, settings, fake_run):
    doc = stored(conn, settings, scanned_pdf())
    ocr.prepare(conn, doc)
    again = conn.execute("SELECT * FROM document WHERE id = ?", (doc["id"],)).fetchone()
    assert ocr.prepare(conn, again) == again["path"] and len(fake_run.calls) == 1


@pytest.mark.parametrize(
    "returncode,raises",
    [(2, None), (0, subprocess.TimeoutExpired("ocrmypdf", 1)), (0, OSError("gone"))],
)
def test_ocr_failure_falls_back_to_the_original(
    conn, settings, sample, monkeypatch, returncode, raises
):
    monkeypatch.setattr(ocr, "RUN", FakeRun(sample, returncode, raises))
    monkeypatch.setattr(ocr, "BINARY", "/usr/bin/ocrmypdf")
    doc = stored(conn, settings, scanned_pdf())
    assert ocr.prepare(conn, doc) == doc["path"]
    row = conn.execute("SELECT path FROM document WHERE id = ?", (doc["id"],))
    assert row.fetchone()["path"] == doc["path"]
    assert not list(settings.pdf_dir.glob("*.ocr.pdf"))


def test_no_ocr_program_means_no_text_layer(conn, settings, fake_run, monkeypatch):
    monkeypatch.setattr(ocr, "BINARY", None)
    doc = stored(conn, settings, scanned_pdf())
    assert ocr.prepare(conn, doc) == doc["path"] and fake_run.calls == []


def test_reading_a_scanned_packet_uses_the_text_layer(
    conn, settings, kit_rules, fake_run
):
    doc = stored(conn, settings, scanned_pdf())
    pipeline.process(conn, settings, kit_rules, doc["referral_id"])
    assert len(fake_run.calls) == 1
    row = conn.execute("SELECT path FROM document WHERE id = ?", (doc["id"],))
    assert row.fetchone()["path"].endswith(".ocr.pdf")


@pytest.mark.skipif(shutil.which("ocrmypdf") is None, reason="ocrmypdf not installed")
def test_real_ocr_reads_an_image_of_text(conn, settings, monkeypatch):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("L", (1700, 600), 255)
    font = ImageFont.load_default(size=64)
    ImageDraw.Draw(image).text(
        (80, 200), "Patient name Jane Example", fill=0, font=font
    )
    buf = io.BytesIO()
    image.save(buf, "PDF", resolution=200)
    monkeypatch.setattr(ocr, "BINARY", shutil.which("ocrmypdf"))
    doc = stored(conn, settings, buf.getvalue())
    path = ocr.prepare(conn, doc)
    assert path.endswith(".ocr.pdf")
    # OCR spacing varies; the quote check compares words, so this test does too.
    words = " ".join(" ".join(pdftext.page_texts(path)).lower().split())
    assert "jane example" in words


@pytest.mark.parametrize(
    "pages,expected", [(1, 180), (90, 180), (400, 800), (2000, 900)]
)
def test_a_big_scan_gets_time_in_proportion_to_its_pages(
    conn, settings, fake_run, pages, expected
):
    doc = dict(stored(conn, settings, scanned_pdf()))
    doc["pages"] = pages
    ocr.prepare(conn, doc)
    assert fake_run.calls[-1][1]["timeout"] == expected == ocr.timeout_for(pages)
