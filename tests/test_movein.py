"""Move-in checklist between accepted and placed (G23)."""

from kit import movein, senders, tracker, web


def referral(conn, stage="accepted", fields=()):
    rid = tracker.create_referral(conn, "email", "a@x.org", "s")
    conn.execute("UPDATE referral SET stage = ? WHERE id = ?", (stage, rid))
    for name, value in fields:
        conn.execute(
            "INSERT INTO field (referral_id, name, value, page, quote, confidence,"
            " verified) VALUES (?, ?, ?, 1, ?, 'high', 'yes')",
            (rid, name, value, value),
        )
    conn.commit()
    return rid


def keys(view):
    return [i["key"] for i in view["items"]]


def test_an_accepted_referral_has_four_open_items(conn):
    rid = referral(conn)
    view = movein.view(conn, rid)
    assert keys(view) == ["authorization", "transport", "medications", "arrival"]
    assert all(not i["done"] for i in view["items"]) and view["open"] == 4
    assert view["applies"] is True


def test_a_referral_before_acceptance_has_no_checklist(conn):
    assert (
        movein.view(conn, referral(conn, stage="clinical_review"))["applies"] is False
    )


def test_ticking_records_who_and_when_and_unticking_clears_it(conn):
    rid = referral(conn)
    movein.set_item(conn, rid, "transport", True, "Ana", note="Van at 10:00")
    item = {i["key"]: i for i in movein.view(conn, rid)["items"]}["transport"]
    assert item["done"] and item["done_by"] == "Ana" and item["done_at"]
    assert item["note"] == "Van at 10:00"
    movein.set_item(conn, rid, "transport", False, "Ana")
    item = {i["key"]: i for i in movein.view(conn, rid)["items"]}["transport"]
    assert not item["done"] and item["done_by"] == ""


def test_an_unknown_item_is_refused(conn):
    rid = referral(conn)
    try:
        movein.set_item(conn, rid, "parking", True, "Ana")
    except movein.ChecklistError:
        return
    raise AssertionError("an unknown item was accepted")


def test_the_hint_repeats_only_what_the_packet_says(conn):
    rid = referral(
        conn, fields=[("authorization", "pending"), ("insurance_plan", "CalOptima")]
    )
    hint = movein.view(conn, rid)["hint"]
    assert "authorization pending" in hint and "CalOptima" in hint
    assert movein.view(conn, referral(conn))["hint"] == ""


def test_open_items_on_accepted_referrals_need_attention(conn):
    open_one = referral(conn)
    done = referral(conn)
    for key, _ in movein.ITEMS:
        movein.set_item(conn, done, key, True, "Ana")
    placed = referral(conn, stage="placed")
    found = movein.incomplete(conn)
    assert [r["id"] for r in found] == [open_one]
    assert found[0]["open_items"][0] == "Authorization confirmed"
    assert placed not in [r["id"] for r in found]


def test_incomplete_works_on_a_database_that_never_saw_the_table(conn):
    conn.execute("DROP TABLE IF EXISTS movein_item")
    assert movein.incomplete(conn) == []


def test_other_tables_are_untouched(conn):
    rid = referral(conn)
    senders.set_address(conn, "nick@outlook.example", "approved", "Ana")

    def dump():
        names = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in ("movein_item",) and not r[0].startswith("sqlite_")
        ]
        return {
            n: conn.execute(f"SELECT * FROM {n} ORDER BY 1").fetchall() for n in names
        }

    movein.view(conn, rid)  # creates the table if needed
    before = dump()
    movein.set_item(conn, rid, "arrival", True, "Ana", note="Sat 2pm")
    assert dump() == before


# --- the page and the form ----------------------------------------------------


def test_the_referral_page_shows_the_checklist_and_hint(conn, settings, kit_rules):
    rid = referral(conn, fields=[("authorization", "approved")])
    html = (
        web.create_app(settings, kit_rules)
        .test_client()
        .get(f"/referrals/{rid}")
        .get_data(as_text=True)
    )
    for label in ("Authorization confirmed", "Transport arranged", "Arrival date"):
        assert label in html
    assert "Packet says" in html and "authorization approved" in html


def test_ticking_through_the_form(conn, settings, kit_rules):
    rid = referral(conn)
    client = web.create_app(settings, kit_rules).test_client()
    resp = client.post(
        f"/referrals/{rid}/movein",
        data={"item": "transport", "done": "1", "note": "Van"},
    )
    assert resp.status_code == 302
    item = {i["key"]: i for i in movein.view(conn, rid)["items"]}["transport"]
    assert item["done"] and item["done_by"] == "coordinator" and item["note"] == "Van"


def test_the_form_refuses_bad_input_and_strangers(
    conn, settings, make_settings, kit_rules
):
    rid = referral(conn)
    client = web.create_app(settings, kit_rules).test_client()
    assert (
        client.post(f"/referrals/{rid}/movein", data={"item": "x"}).status_code == 400
    )
    early = referral(conn, stage="clinical_review")
    bad = client.post(f"/referrals/{early}/movein", data={"item": "transport"})
    assert bad.status_code == 400
    assert (
        client.post(
            f"/referrals/{rid}/movein", data={"item": "transport"}, csrf=False
        ).status_code
        == 400
    )
    public = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    stranger = web.create_app(public, kit_rules).test_client()
    resp = stranger.post(f"/referrals/{rid}/movein", data={"item": "transport"})
    assert resp.status_code == 403


def test_placing_with_open_items_warns_but_is_allowed(conn, settings, kit_rules):
    rid = referral(conn, stage="placed")
    html = (
        web.create_app(settings, kit_rules)
        .test_client()
        .get(f"/referrals/{rid}")
        .get_data(as_text=True)
    )
    assert "Placed with the move-in checklist incomplete" in html
