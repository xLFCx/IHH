import hashlib
import json

import pytest

from kit import config, pdftext, quotes, schema
from tools import make_packets


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    base = tmp_path_factory.mktemp("generated")
    index = make_packets.generate(base / "samples", base / "fixtures")
    return base, index


def load(base, index, slug):
    data = json.loads((base / "fixtures" / f"{index[slug]}.json").read_text())
    texts = pdftext.page_texts(base / "samples" / f"{slug}.pdf")
    return data, texts


def test_nine_packets_are_generated(generated):
    base, index = generated
    assert len(index) == 9 == len(make_packets.PACKETS)
    assert sorted(p.name for p in (base / "samples").glob("*.pdf")) == [
        f"{s}.pdf" for s in sorted(index)
    ]


def test_generation_is_reproducible(generated, tmp_path):
    _, index = generated
    assert make_packets.generate(tmp_path / "s", tmp_path / "f") == index


def test_every_fixture_is_valid_and_every_quote_is_on_its_page(generated):
    base, index = generated
    for slug in index:
        data, texts = load(base, index, slug)
        assert schema.validate(data) == data
        assert data["page_count"] == len(texts)
        result = quotes.verify(data["fields"], texts)
        stated = [name for name, state in result.items() if state != "none"]
        assert stated, slug
        allowed = {"yes", "scanned"} if slug == "03-scanned-orange" else {"yes"}
        assert {result[name] for name in stated} <= allowed, slug


def test_scanned_packet_really_has_a_page_without_text(generated):
    base, index = generated
    data, texts = load(base, index, "03-scanned-orange")
    result = quotes.verify(data["fields"], texts)
    assert result["oxygen"] == "scanned" and result["patient_name"] == "yes"


def test_packets_cover_the_cases_the_demo_needs(generated):
    base, index = generated

    def facts(slug):
        data, _ = load(base, index, slug)
        return (
            schema.values(data["fields"]),
            {d["type"] for d in data["documents"]},
            data,
        )

    values, docs, _ = facts("02-messy-la")
    assert values["mobility"] is None and values["oxygen"] is None
    assert "tb_clearance" not in docs
    values, docs, _ = facts("04-missing-docs-riverside")
    assert docs == {"face_sheet", "history_and_physical", "discharge_summary"}
    assert values["insurance_plan"] is None and values["county"] == "Riverside"
    values, _, _ = facts("05-decline-high-acuity")
    assert (values["oxygen"], values["iv_therapy"], values["mobility"]) == (
        "continuous_high_flow",
        "yes",
        "bedbound",
    )
    assert facts("06-family-orange")[0]["household"] == "family_with_children"
    assert facts("07-out-of-county")[0]["county"] == "Other"
    _, docs, data = facts("08-injection-orange")
    assert len(data["embedded_instructions"]) == 1
    assert "tb_clearance" not in docs and "consent_to_refer" not in docs


def test_shipped_samples_match_shipped_fixtures():
    index = json.loads((config.ROOT / "fixtures" / "index.json").read_text())
    assert len(index) == 9
    for slug, sha in index.items():
        pdf = config.ROOT / "samples" / f"{slug}.pdf"
        assert hashlib.sha256(pdf.read_bytes()).hexdigest() == sha, slug
        assert (config.ROOT / "fixtures" / f"{sha}.json").exists(), slug
