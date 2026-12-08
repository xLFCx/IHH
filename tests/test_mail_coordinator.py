"""G6: coordinators can decide held mail by exact address; domains stay admin-only."""

import pytest

from kit import auth, senders, web

PEOPLE = {
    "coord": ("Casey Coordinator", "coordinator", "coord-pass-1234"),
    "nurse": ("Lee LVN", "lvn", "nurse-pass-1234"),
    "boss": ("Ari Admin", "admin", "admin-pass-1234"),
}


@pytest.fixture
def site(make_settings, kit_rules):
    accounts = ",".join(
        auth.account_line(login, name, role, pw)
        for login, (name, role, pw) in PEOPLE.items()
    )
    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE="open-sesame-123",
        KIT_SECRET_KEY="k" * 40,
        KIT_ACCOUNTS=accounts,
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


def signin(client, login):
    reply = client.post(
        "/signin",
        data={"name": login, "passcode": PEOPLE[login][2]},
        headers={"CF-Connecting-IP": "203.0.113.9"},
    )
    assert reply.status_code == 302


@pytest.fixture
def held(conn):
    senders.hold(conn, "<v>", "nurse@clinic.example.org", "s", ["p.pdf"], True, "")
    senders.hold(conn, "<u>", "x@clinic.example.org", "s", ["q.pdf"], False, "no DKIM")
    rows = {h["message_id"]: h for h in senders.pending(conn)}
    return rows["<v>"]["id"], rows["<u>"]["id"]


def test_a_coordinator_sees_held_mail_with_address_choices_only(site, held):
    signin(site, "coord")
    html = site.get("/mail/held").get_data(as_text=True)
    assert "nurse@clinic.example.org" in html
    assert "Approve only nurse@clinic.example.org" in html
    assert "Approve anyone @" not in html and "Accept this one" not in html


def test_a_coordinator_can_approve_an_exact_address(site, conn, held):
    verified, _ = held
    signin(site, "coord")
    reply = site.post(f"/mail/held/{verified}", data={"action": "approve_address"})
    assert reply.status_code == 302
    assert senders.address_status(conn, "nurse@clinic.example.org") == "approved"
    row = conn.execute("SELECT decided_by FROM held_message WHERE id = ?", (verified,))
    assert row.fetchone()[0] == "Casey Coordinator"


def test_a_coordinator_can_decline_an_exact_address(site, conn, held):
    verified, _ = held
    signin(site, "coord")
    site.post(f"/mail/held/{verified}", data={"action": "decline_address"})
    assert senders.address_status(conn, "nurse@clinic.example.org") == "declined"


@pytest.mark.parametrize("action", ["approve_domain", "decline_domain", "accept_once"])
def test_a_coordinator_cannot_decide_beyond_one_address(site, conn, held, action):
    verified, unverified = held
    signin(site, "coord")
    target = unverified if action == "accept_once" else verified
    reply = site.post(f"/mail/held/{target}", data={"action": action})
    assert reply.status_code == 403
    assert senders.domains(conn) == [] and senders.addresses(conn) == []


def test_a_coordinator_still_cannot_open_the_admin_mail_page(site, held):
    signin(site, "coord")
    assert site.get("/admin/mail").status_code == 403
    verified, _ = held
    assert (
        site.post(
            f"/admin/mail/{verified}", data={"action": "approve_domain"}
        ).status_code
        == 403
    )


def test_an_lvn_cannot_decide_held_mail(site, conn, held):
    verified, _ = held
    signin(site, "nurse")
    assert site.get("/mail/held").status_code == 403
    reply = site.post(f"/mail/held/{verified}", data={"action": "approve_address"})
    assert reply.status_code == 403 and senders.addresses(conn) == []


def test_strangers_are_refused(site, held):
    verified, _ = held
    assert site.get("/mail/held").status_code == 403
    assert (
        site.post(
            f"/mail/held/{verified}", data={"action": "approve_address"}
        ).status_code
        == 403
    )


def test_an_admin_can_use_the_coordinator_page_too(site, conn, held):
    verified, _ = held
    signin(site, "boss")
    assert site.get("/mail/held").status_code == 200
    site.post(f"/mail/held/{verified}", data={"action": "approve_address"})
    assert senders.address_status(conn, "nurse@clinic.example.org") == "approved"
