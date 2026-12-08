import json
import re

import pytest

from contrib import store
from kit import config, pdftext, web, workflow_map
from kit.schema import STAGES

ASSETS_PRESENT = workflow_map.PDF_DIR.is_dir()

TEMPLATE = config.ROOT / "kit" / "templates" / "admin" / "workflow.html"

# Beyond the fleet names contrib.store already refuses: no mailboxes, no real packet IDs.
PRIVATE = re.compile(r"@[a-z0-9-]+\.[a-z]|\bR\d{2}\b", re.IGNORECASE)


def test_map_file_loads_and_every_step_points_somewhere_real():
    data = workflow_map.load()
    assert data["nodes"] and data["gaps"]
    rows = workflow_map.grid(data)
    assert len(rows) == len(data["actors"])
    assert sum(len(n) for r in rows for n in r["cells"]) == len(data["nodes"])


def test_map_file_holds_no_hosts_paths_addresses_or_packet_ids():
    text = workflow_map.MAP_FILE.read_text(encoding="utf-8")
    assert [p.pattern for p in store._FLEET if p.search(text)] == []
    assert PRIVATE.findall(text) == []
    # The check does fire: a mailbox and a packet ID are caught.
    assert PRIVATE.findall("from a.b@example.org about R07") == ["@example.o", "R07"]


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda d: d["nodes"][0].update(actor="nobody"), "unknown actor"),
        (lambda d: d["nodes"][0].update(state="done"), "state must be"),
        (lambda d: d["nodes"][0].update(gap="G99"), "unknown gap G99"),
        (lambda d: d["gaps"][0].update(severity="urgent"), "severity must be"),
    ],
)
def test_a_broken_map_file_is_refused_with_a_reason(tmp_path, change, message):
    data = json.loads(workflow_map.MAP_FILE.read_text(encoding="utf-8"))
    change(data)
    path = tmp_path / "map.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(workflow_map.MapError, match=message):
        workflow_map.load(path)


def test_stages_come_from_the_running_kit(kit_rules):
    rows = workflow_map.stages(kit_rules.stages)
    assert [r["stage"] for r in rows] == list(STAGES)
    received = rows[0]
    assert received["hours"] == kit_rules.stages["received"]
    assert "extracted" in received["next"]


def test_admin_sees_the_whole_map(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    page = client.get("/admin/workflow")
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "How a referral moves" in html
    assert 'id="g2"' in html and 'href="#g2"' in html
    assert "Clinical review" in html and "Shift note drafter" in html


def test_map_is_hidden_from_anonymous_visitors(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    assert client.get("/admin/workflow").status_code == 403


def test_template_has_no_inline_script_or_style():
    html = TEMPLATE.read_text(encoding="utf-8")
    assert "<style" not in html and " style=" not in html
    assert re.findall(r"<script(?![^>]*\bsrc=)", html) == []
    assert re.findall(r"\son[a-z]+=", html) == []


@pytest.mark.skipif(
    not ASSETS_PRESENT,
    reason="the presentation files (kit/assets/) are not published in this repository",
)
@pytest.mark.parametrize("name", sorted(workflow_map.PDFS))
def test_admin_gets_each_pdf_copy(settings, kit_rules, name):
    client = web.create_app(settings, kit_rules).test_client()
    reply = client.get(f"/admin/workflow/{name}.pdf")
    assert reply.status_code == 200
    assert reply.mimetype == "application/pdf"
    assert reply.data[:5] == b"%PDF-"
    assert "no-store" in reply.headers["Cache-Control"]


def test_pdf_copies_are_hidden_from_anonymous_visitors(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    for name in workflow_map.PDFS:
        assert client.get(f"/admin/workflow/{name}.pdf").status_code == 403


def test_an_unknown_pdf_name_is_not_found(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    assert client.get("/admin/workflow/secrets.pdf").status_code == 404


@pytest.mark.skipif(
    not ASSETS_PRESENT,
    reason="the presentation files (kit/assets/) are not published in this repository",
)
@pytest.mark.parametrize("name", sorted(workflow_map.PDFS))
def test_pdf_copies_hold_no_hosts_paths_addresses_or_packet_ids(name):
    filename = workflow_map.PDFS[name][0]
    text = "\n".join(pdftext.page_texts(str(workflow_map.PDF_DIR / filename)))
    assert len(text) > 1000  # a real document was read, not an empty one
    assert [p.pattern for p in store._FLEET if p.search(text)] == []
    assert PRIVATE.findall(text) == []
