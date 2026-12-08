"""Mail from a sender the kit checks itself (DKIM), and domains RCP approves in the app."""

from email.message import EmailMessage

import pytest

from kit import mailbox, senders, web
from tests import dkimkeys
from tests.fakeimap import FakeImap

CLINIC = "clinic.example.org"
NEW = "newclinic.example.org"


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    monkeypatch.setattr(mailbox, "dkim_dns", dkimkeys.dns_for(CLINIC, NEW))


@pytest.fixture
def mail_settings(make_settings):
    return make_settings(INTAKE_IMAP_HOST="mail.example.com")


def unsigned(sender, sample, msgid="<a1@example.org>", pdf=True):
    msg = EmailMessage()
    msg["From"] = f"Case Manager <{sender}>"
    msg["To"] = "intake@example.com"
    msg["Subject"] = "Referral"
    msg["Message-ID"] = msgid
    msg.set_content("Attached.")
    if pdf:
        msg.add_attachment(
            sample("01-clean-orange"),
            maintype="application",
            subtype="pdf",
            filename="packet.pdf",
        )
    return msg.as_bytes()


def signed(sender, sample, **kw):
    return dkimkeys.sign(unsigned(sender, sample, **kw), sender.rpartition("@")[2])


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# --- the sender check ---------------------------------------------------------


def test_signature_from_the_senders_own_domain_verifies(sample):
    ok, why = mailbox.verify_sender(signed(f"a@{CLINIC}", sample), f"a@{CLINIC}")
    assert ok, why


def test_unsigned_message_does_not_verify(sample):
    ok, why = mailbox.verify_sender(unsigned(f"a@{CLINIC}", sample), f"a@{CLINIC}")
    assert not ok and "no DKIM signature" in why


def test_signature_by_another_domain_does_not_verify(sample):
    raw = dkimkeys.sign(unsigned(f"a@{CLINIC}", sample), NEW)
    ok, why = mailbox.verify_sender(raw, f"a@{CLINIC}")
    assert not ok and CLINIC in why


def test_parent_domain_signature_proves_nothing(sample, monkeypatch):
    monkeypatch.setattr(mailbox, "dkim_dns", dkimkeys.dns_for("example.org"))
    raw = dkimkeys.sign(unsigned(f"a@{CLINIC}", sample), "example.org")
    assert mailbox.verify_sender(raw, f"a@{CLINIC}")[0] is False


def test_signature_made_with_the_wrong_key_does_not_verify(sample):
    raw = dkimkeys.sign(unsigned(f"a@{CLINIC}", sample), CLINIC, label="forger")
    assert mailbox.verify_sender(raw, f"a@{CLINIC}")[0] is False


def test_body_changed_after_signing_does_not_verify(sample):
    raw = signed(f"a@{CLINIC}", sample).replace(b"Attached.", b"Changed!!")
    assert mailbox.verify_sender(raw, f"a@{CLINIC}")[0] is False


def test_signature_covering_only_part_of_the_body_is_refused(sample):
    raw = dkimkeys.sign(unsigned(f"a@{CLINIC}", sample), CLINIC, length=True)
    ok, why = mailbox.verify_sender(raw, f"a@{CLINIC}")
    assert not ok and "part of the message" in why


def test_second_from_header_does_not_verify(sample):
    raw = signed(f"a@{CLINIC}", sample)
    raw = raw.replace(b"To: ", b"From: someone@evil.example.net\r\nTo: ", 1)
    ok, why = mailbox.verify_sender(raw, f"a@{CLINIC}")
    assert not ok and "From" in why


def test_dns_failure_does_not_verify(sample, monkeypatch):
    def broken(name, timeout=5):
        raise OSError("resolver down")

    monkeypatch.setattr(mailbox, "dkim_dns", broken)
    assert (
        mailbox.verify_sender(signed(f"a@{CLINIC}", sample), f"a@{CLINIC}")[0] is False
    )


# --- routing ------------------------------------------------------------------


def test_verified_mail_from_an_approved_domain_becomes_a_referral(
    conn, mail_settings, kit_rules, sample
):
    senders.set_domain(conn, CLINIC, "approved", "Ana")
    imap = FakeImap([signed(f"nurse@{CLINIC}", sample)])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and count(conn, "referral") == 1
    assert len(imap.folders["INBOX.Processed"]) == 1 and imap.inbox == {}


def test_verified_mail_from_a_new_domain_is_held(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([signed(f"nurse@{NEW}", sample)])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "held" and count(conn, "referral") == 0
    assert len(imap.folders["INBOX.Held"]) == 1 and imap.inbox == {}
    (held,) = senders.pending(conn)
    assert (held["sender"], held["domain"], held["verified"]) == (
        f"nurse@{NEW}",
        NEW,
        1,
    )
    assert held["attachments"] == "packet.pdf"
    assert count(conn, "intake_message") == 0


def test_held_message_stays_held_on_the_next_poll(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([signed(f"nurse@{NEW}", sample)])
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert len(imap.folders["INBOX.Held"]) == 1 and len(senders.pending(conn)) == 1


def test_a_busy_pass_says_so_while_each_message_is_read(
    conn, mail_settings, kit_rules, sample
):
    """A long pass of live reads must not look like a dead poller."""
    senders.set_domain(conn, CLINIC, "approved", "Ana")
    busy = mail_settings.data_dir / "intake.busy"
    seen = []

    def process(conn, settings, rules, referral_id):
        seen.append(busy.read_text())

    imap = FakeImap(
        [
            signed(f"a@{CLINIC}", sample),
            signed(f"b@{CLINIC}", sample, msgid="<a2@example.org>"),
        ]
    )
    mailbox.poll(imap, conn, mail_settings, kit_rules, process_fn=process)
    # Every read happened while the busy marker was fresh, and the pass cleared it.
    assert seen and all(stamp.startswith("20") for stamp in seen)
    assert not busy.exists()


def test_held_mail_is_not_reread_until_there_is_a_decision(
    conn, mail_settings, kit_rules, sample
):
    """Held packets are large; re-reading them every minute for nothing wastes memory."""
    imap = FakeImap(
        [signed(f"nurse@{NEW}", sample), unsigned(f"x@{CLINIC}", sample, msgid="<u@x>")]
    )
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    imap.fetched.clear()
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert "INBOX.Held" not in imap.fetched
    # Approving some other domain does not make an unverified message worth re-reading.
    senders.set_domain(conn, CLINIC, "approved", "Ana")
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert "INBOX.Held" not in imap.fetched
    held = {h["domain"]: h for h in senders.pending(conn)}
    senders.decide(conn, held[NEW]["id"], "approve_domain", "Ana")
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert "INBOX.Held" in imap.fetched and result["outcome"] == "accepted"


def test_approving_the_domain_releases_the_held_message(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([signed(f"nurse@{NEW}", sample)])
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    (held,) = senders.pending(conn)
    senders.decide(conn, held["id"], "approve_domain", "Ana")
    assert senders.domain_status(conn, NEW) == "approved"
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and count(conn, "referral") == 1
    assert (
        imap.folders["INBOX.Held"] == {} and len(imap.folders["INBOX.Processed"]) == 1
    )
    assert senders.pending(conn) == []
    # Later mail from that domain goes straight through.
    imap.add("INBOX", signed(f"other@{NEW}", sample, msgid="<a2@example.org>"))
    (later,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert later["outcome"] == "accepted"


def test_declining_the_domain_rejects_held_and_later_mail(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([signed(f"nurse@{NEW}", sample)])
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    (held,) = senders.pending(conn)
    senders.decide(conn, held["id"], "decline_domain", "Ana")
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "rejected" and "declined" in result["reason"]
    assert len(imap.folders["INBOX.Rejected"]) == 1 and imap.folders["INBOX.Held"] == {}
    imap.add("INBOX", signed(f"other@{NEW}", sample, msgid="<a2@example.org>"))
    (later,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert later["outcome"] == "rejected" and senders.pending(conn) == []


def test_unverified_mail_is_held_even_from_an_approved_domain(
    conn, mail_settings, kit_rules, sample
):
    senders.set_domain(conn, CLINIC, "approved", "Ana")
    imap = FakeImap([unsigned(f"nurse@{CLINIC}", sample)])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "held" and count(conn, "referral") == 0
    (held,) = senders.pending(conn)
    assert held["verified"] == 0 and "no DKIM signature" in held["why"]


def test_accepting_one_unverified_message_records_a_warning(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([unsigned(f"nurse@{CLINIC}", sample)])
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    (held,) = senders.pending(conn)
    senders.decide(conn, held["id"], "accept_once", "Ana")
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and "unverified" in result["reason"]
    (rid,) = result["referral_ids"]
    notes = [
        r["blocker"]
        for r in conn.execute(
            "SELECT blocker FROM stage_event WHERE referral_id = ?", (rid,)
        )
    ]
    assert any("could not be verified" in n and "Ana" in n for n in notes)
    # The referral is still read and re-evaluated like any other.
    stage = conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()
    assert stage[0] == "extracted"
    # Accepting one message approves nothing else.
    assert senders.domain_status(conn, CLINIC) is None


def test_rejecting_an_unverified_message_files_it_as_rejected(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([unsigned(f"nurse@{CLINIC}", sample)])
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    (held,) = senders.pending(conn)
    senders.decide(conn, held["id"], "reject", "Ana")
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "rejected" and "Ana" in result["reason"]
    assert len(imap.folders["INBOX.Rejected"]) == 1 and count(conn, "referral") == 0


def test_mail_without_a_pdf_is_rejected_not_held(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap([signed(f"nurse@{NEW}", sample, pdf=False)])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "rejected" and result["reason"] == "no PDF attachment"
    assert senders.pending(conn) == []


@pytest.mark.parametrize(
    "decision,verified",
    [("approve_domain", False), ("decline_domain", False), ("accept_once", True)],
)
def test_a_decision_must_fit_the_kind_of_message(
    conn, mail_settings, kit_rules, sample, decision, verified
):
    raw = signed(f"n@{NEW}", sample) if verified else unsigned(f"n@{CLINIC}", sample)
    mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    (held,) = senders.pending(conn)
    with pytest.raises(senders.DecisionError):
        senders.decide(conn, held["id"], decision, "Ana")


def test_removing_a_domain_returns_it_to_unknown(conn):
    senders.set_domain(conn, NEW, "declined", "Ana")
    senders.remove_domain(conn, NEW)
    assert senders.domain_status(conn, NEW) is None and senders.domains(conn) == []


def test_domain_names_are_stored_lowercase(conn):
    senders.set_domain(conn, "NewClinic.Example.ORG", "approved", "Ana")
    assert senders.domain_status(conn, NEW) == "approved"


# --- the editor page ----------------------------------------------------------


def held_one(conn, mail_settings, kit_rules, raw):
    mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    return senders.pending(conn)[0]


def test_mail_page_lists_held_messages_with_their_badge(
    conn, mail_settings, kit_rules, sample
):
    held_one(conn, mail_settings, kit_rules, signed(f"nurse@{NEW}", sample))
    mailbox.poll(
        FakeImap([unsigned(f"x@{CLINIC}", sample, msgid="<u@x>")]),
        conn,
        mail_settings,
        kit_rules,
    )
    html = (
        web.create_app(mail_settings, kit_rules)
        .test_client()
        .get("/admin/mail")
        .get_data(as_text=True)
    )
    assert f"nurse@{NEW}" in html and f"x@{CLINIC}" in html
    assert "verified" in html and "unverified" in html
    assert f"Approve anyone @{NEW}" in html and "Accept this one" in html


def test_mail_page_approves_a_domain(conn, mail_settings, kit_rules, sample):
    held = held_one(conn, mail_settings, kit_rules, signed(f"nurse@{NEW}", sample))
    client = web.create_app(mail_settings, kit_rules).test_client()
    resp = client.post(f"/admin/mail/{held['id']}", data={"action": "approve_domain"})
    assert resp.status_code == 302
    assert senders.domain_status(conn, NEW) == "approved"
    assert NEW in client.get("/admin/mail").get_data(as_text=True)


def test_mail_page_refuses_a_decision_that_does_not_fit(
    conn, mail_settings, kit_rules, sample
):
    held = held_one(conn, mail_settings, kit_rules, unsigned(f"x@{CLINIC}", sample))
    client = web.create_app(mail_settings, kit_rules).test_client()
    resp = client.post(f"/admin/mail/{held['id']}", data={"action": "approve_domain"})
    assert resp.status_code == 400 and senders.domain_status(conn, CLINIC) is None


def test_mail_page_removes_a_domain(conn, mail_settings, kit_rules):
    senders.set_domain(conn, NEW, "approved", "Ana")
    client = web.create_app(mail_settings, kit_rules).test_client()
    resp = client.post("/admin/mail/domains/remove", data={"domain": NEW})
    assert resp.status_code == 302 and senders.domains(conn) == []


def test_mail_page_needs_an_editor(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    assert client.get("/admin/mail").status_code == 403
    assert client.post("/admin/mail/1", data={"action": "reject"}).status_code == 403
    assert (
        client.post("/admin/mail/domains/remove", data={"domain": NEW}).status_code
        == 403
    )


# --- approval by exact address; no domain-wide approval of public mail providers ---

FREE = "outlook.example"  # stands in for a public mail provider in these tests


@pytest.fixture
def freemail(monkeypatch):
    monkeypatch.setattr(senders, "PUBLIC_PROVIDERS", senders.PUBLIC_PROVIDERS | {FREE})
    monkeypatch.setattr(mailbox, "dkim_dns", dkimkeys.dns_for(CLINIC, NEW, FREE))


def test_real_public_providers_are_on_the_list():
    for domain in (
        "outlook.com",
        "gmail.com",
        "yahoo.com",
        "icloud.com",
        "hotmail.com",
    ):
        assert senders.is_public_provider(domain)
    assert not senders.is_public_provider("hospital.org")


def test_an_approved_address_releases_only_that_address(
    conn, mail_settings, kit_rules, sample, freemail
):
    imap = FakeImap(
        [
            signed(f"nick@{FREE}", sample),
            signed(f"stranger@{FREE}", sample, msgid="<a2@example.org>"),
        ]
    )
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    held = {h["sender"]: h for h in senders.pending(conn)}
    senders.decide(conn, held[f"nick@{FREE}"]["id"], "approve_address", "Ana")
    assert senders.address_status(conn, f"Nick@{FREE.upper()}") == "approved"
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and result["sender"] == f"nick@{FREE}"
    assert [h["sender"] for h in senders.pending(conn)] == [f"stranger@{FREE}"]
    assert senders.domain_status(conn, FREE) is None


def test_another_address_at_the_same_provider_stays_held(
    conn, mail_settings, kit_rules, sample, freemail
):
    senders.set_address(conn, f"nick@{FREE}", "approved", "Ana")
    imap = FakeImap([signed(f"other@{FREE}", sample)])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "held"


def test_an_unverified_message_from_an_approved_address_stays_held(
    conn, mail_settings, kit_rules, sample, freemail
):
    senders.set_address(conn, f"nick@{FREE}", "approved", "Ana")
    (result,) = mailbox.poll(
        FakeImap([unsigned(f"nick@{FREE}", sample)]), conn, mail_settings, kit_rules
    )
    assert result["outcome"] == "held"


def test_a_declined_address_is_rejected(
    conn, mail_settings, kit_rules, sample, freemail
):
    senders.set_address(conn, f"nick@{FREE}", "declined", "Ana")
    (result,) = mailbox.poll(
        FakeImap([signed(f"nick@{FREE}", sample)]), conn, mail_settings, kit_rules
    )
    assert result["outcome"] == "rejected" and f"nick@{FREE}" in result["reason"]


def test_a_public_provider_cannot_be_approved_as_a_whole_domain(
    conn, mail_settings, kit_rules, sample, freemail
):
    mailbox.poll(
        FakeImap([signed(f"nick@{FREE}", sample)]), conn, mail_settings, kit_rules
    )
    (held,) = senders.pending(conn)
    with pytest.raises(senders.DecisionError):
        senders.decide(conn, held["id"], "approve_domain", "Ana")
    with pytest.raises(senders.DecisionError):
        senders.set_domain(conn, FREE, "approved", "Ana")
    assert senders.domain_status(conn, FREE) is None


def test_a_forged_form_cannot_approve_a_public_provider(
    conn, mail_settings, kit_rules, sample, freemail
):
    held = held_one(conn, mail_settings, kit_rules, signed(f"nick@{FREE}", sample))
    client = web.create_app(mail_settings, kit_rules).test_client()
    resp = client.post(f"/admin/mail/{held['id']}", data={"action": "approve_domain"})
    assert resp.status_code == 400 and senders.domain_status(conn, FREE) is None


def test_an_organisation_domain_can_still_be_approved_by_address_or_domain(
    conn, mail_settings, kit_rules, sample
):
    imap = FakeImap(
        [
            signed(f"a@{NEW}", sample),
            signed(f"b@{CLINIC}", sample, msgid="<a2@example.org>"),
        ]
    )
    mailbox.poll(imap, conn, mail_settings, kit_rules)
    held = {h["domain"]: h for h in senders.pending(conn)}
    senders.decide(conn, held[NEW]["id"], "approve_domain", "Ana")
    senders.decide(conn, held[CLINIC]["id"], "approve_address", "Ana")
    assert senders.domain_status(conn, NEW) == "approved"
    assert senders.address_status(conn, f"b@{CLINIC}") == "approved"
    assert senders.domain_status(conn, CLINIC) is None


def test_the_page_says_exactly_what_each_button_allows(
    conn, mail_settings, kit_rules, sample, freemail
):
    held_one(conn, mail_settings, kit_rules, signed(f"nick@{FREE}", sample))
    mailbox.poll(
        FakeImap([signed(f"a@{NEW}", sample, msgid="<o@x>")]),
        conn,
        mail_settings,
        kit_rules,
    )
    html = (
        web.create_app(mail_settings, kit_rules)
        .test_client()
        .get("/admin/mail")
        .get_data(as_text=True)
    )
    cards = html.split('<div class="card">')[1:]
    free_card = next(c for c in cards if f"nick@{FREE}" in c)
    org_card = next(c for c in cards if f"a@{NEW}" in c)
    assert f"anyone @{FREE}" not in free_card
    assert f"only nick@{FREE}" in free_card
    assert "public mail provider" in free_card
    assert f"anyone @{NEW}" in org_card


def test_the_page_lists_and_removes_approved_addresses(conn, mail_settings, kit_rules):
    senders.set_address(conn, f"nick@{FREE}", "approved", "Ana")
    client = web.create_app(mail_settings, kit_rules).test_client()
    assert f"nick@{FREE}" in client.get("/admin/mail").get_data(as_text=True)
    resp = client.post("/admin/mail/domains/remove", data={"domain": f"nick@{FREE}"})
    assert (
        resp.status_code == 302 and senders.address_status(conn, f"nick@{FREE}") is None
    )


def test_gmail_cannot_be_approved_as_a_domain_by_any_route(
    conn, mail_settings, kit_rules, sample, monkeypatch
):
    """The real provider list, not a stand-in: neither decide() nor a posted form
    may write gmail.com to the domain list."""
    monkeypatch.setattr(mailbox, "dkim_dns", dkimkeys.dns_for("gmail.com"))
    held = held_one(conn, mail_settings, kit_rules, signed("nurse@gmail.com", sample))
    assert held["verified"] == 1
    with pytest.raises(senders.DecisionError):
        senders.decide(conn, held["id"], "approve_domain", "Ana")
    client = web.create_app(mail_settings, kit_rules).test_client()
    for action in ("approve_domain", "decline_domain"):
        resp = client.post(f"/admin/mail/{held['id']}", data={"action": action})
        assert resp.status_code == 400, action
    assert count(conn, "sender_domain") == 0
    still = conn.execute(
        "SELECT decision FROM held_message WHERE id = ?", (held["id"],)
    )
    assert still.fetchone()["decision"] == ""
