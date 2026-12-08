"""Backfill the reason check onto referrals graded before it existed."""

import hashlib
import io
import json

from kit import db, senders
from tools import recheck_reasons

FAIL = {
    "rule_id": "RSP-X5",
    "status": "fail",
    "page": 1,
    "quote": "continue bipap when napping",
    "reason": "BiPAP for sacral pressure injury",
    "verified": "yes",
}
PASS = dict(FAIL, rule_id="OTH-1", status="pass", reason="No sacral wound")


def text_pdf(path, text):
    from reportlab.pdfgen import canvas

    page = canvas.Canvas(str(path))
    page.drawString(72, 720, text)
    page.save()


def referral(conn, settings, name, path_suffix, grades):
    cur = conn.execute(
        "INSERT INTO referral (created_at, source, stage, stage_since, extra_json)"
        " VALUES ('2026-10-17T00:00:00+00:00', 'email', 'needs_info',"
        " '2026-10-17T00:00:00+00:00', ?)",
        (json.dumps({"assessment": grades, "other": {"keep": [1, 2]}}),),
    )
    settings.pdf_dir.mkdir(parents=True, exist_ok=True)
    path = settings.pdf_dir / f"{name}{path_suffix}"
    text_pdf(path, "continue bipap when napping and QHS for probable OSA")
    conn.execute(
        "INSERT INTO document (referral_id, sha256, filename, path, pages)"
        " VALUES (?, ?, ?, ?, 1)",
        (cur.lastrowid, name, f"{name}.pdf", str(path)),
    )
    conn.commit()
    return cur.lastrowid


def setup(conn, settings):
    ocr = referral(conn, settings, "a", ".ocr.pdf", [dict(FAIL), dict(PASS)])
    plain = referral(conn, settings, "b", ".pdf", [dict(FAIL)])
    senders.hold(conn, "<m>", "x@new.example.org", "s", ["p.pdf"], True, "")
    senders.set_address(conn, "nick@outlook.example", "approved", "Ana")
    conn.execute(
        "INSERT INTO intake_message (message_id, source, sender, subject, received_at,"
        " outcome) VALUES ('<i>', 'email', 's@x', 'subj', 't', 'accepted')"
    )
    conn.commit()
    return ocr, plain


def dump(conn, skip=("referral",)):
    tables = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if r[0] not in skip and not r[0].startswith("sqlite_")
    ]
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables}


def extra(conn, rid):
    row = conn.execute("SELECT extra_json FROM referral WHERE id = ?", (rid,))
    return json.loads(row.fetchone()[0])


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_dry_run_reports_and_writes_nothing(conn, settings, kit_rules):
    ocr, _ = setup(conn, settings)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = digest(settings.db_path)
    out = io.StringIO()
    results = recheck_reasons.run(conn, kit_rules, apply=False, out=out)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert digest(settings.db_path) == before
    assert [(r["id"], r["changed"], r["flagged"]) for r in results] == [
        (ocr, 2, ["RSP-X5"])
    ]
    text = out.getvalue()
    assert "DRY RUN" in text and "RSP-X5" in text
    assert "sacral" not in text and "bipap" not in text.lower()  # no packet text


def test_apply_writes_only_the_two_fields_on_ocr_referrals(conn, settings, kit_rules):
    ocr, plain = setup(conn, settings)
    others, plain_before, ocr_before = dump(conn), extra(conn, plain), extra(conn, ocr)
    recheck_reasons.run(conn, kit_rules, apply=True, out=io.StringIO())
    assert dump(conn) == others  # held mail, approvals, intake log untouched
    assert extra(conn, plain) == plain_before  # no OCR layer: not touched
    after = extra(conn, ocr)
    assert after["other"] == ocr_before["other"]
    for old, new in zip(ocr_before["assessment"], after["assessment"]):
        assert {
            k: v for k, v in new.items() if k not in ("reason_check", "unsupported")
        } == old
    assert after["assessment"][0]["reason_check"] == "unsupported"
    assert after["assessment"][0]["unsupported"] == ["sacral", "pressure", "injury"]
    assert after["assessment"][1]["reason_check"] == "none"


def test_a_second_apply_changes_nothing(conn, settings, kit_rules):
    setup(conn, settings)
    recheck_reasons.run(conn, kit_rules, apply=True, out=io.StringIO())
    again = recheck_reasons.run(conn, kit_rules, apply=True, out=io.StringIO())
    assert all(r["changed"] == 0 for r in again)


def test_main_is_a_dry_run_unless_apply_is_one(settings, kit_rules, monkeypatch):
    calls = []
    monkeypatch.setattr(recheck_reasons.config, "load_settings", lambda: settings)
    monkeypatch.setattr(
        recheck_reasons, "run", lambda conn, rules, apply, out: calls.append(apply)
    )
    for env in ({}, {"APPLY": "yes"}, {"APPLY": "0"}, {"APPLY": "1"}):
        recheck_reasons.main([], env=env)
    assert calls == [False, False, False, True]


def test_the_badge_shows_beside_the_reason(conn, settings, kit_rules):
    from kit import web

    ocr, _ = setup(conn, settings)
    recheck_reasons.run(conn, kit_rules, apply=True, out=io.StringIO())
    # A read packet has extracted fields; only then does the page show its grades.
    conn.execute(
        "INSERT INTO field (referral_id, name, value, page, quote, confidence,"
        " verified) VALUES (?, 'patient_name', 'X', 1, 'X', 'high', 'yes')",
        (ocr,),
    )
    conn.commit()
    view = web.create_app(settings, kit_rules).test_client().get(f"/referrals/{ocr}")
    html = view.get_data(as_text=True)
    assert "Reason mentions" in html and "not found in the packet text" in html


def test_db_connect_is_the_only_way_in(settings):
    db.connect(settings.db_path).close()  # schema creation works on an empty data dir
