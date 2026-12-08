from email.message import EmailMessage

import pytest

from kit import mailbox, senders
from tests import dkimkeys
from tests.fakeimap import FakeImap

GOOD = "nurse@hospital.example.com"
HOSPITAL = "hospital.example.com"


def message(sender=GOOD, attachments=(), msgid="<m1@example.com>"):
    msg = EmailMessage()
    msg["From"] = f"Case Manager <{sender}>"
    msg["To"] = "intake@example.com"
    msg["Subject"] = "Referral for recuperative care"
    if msgid:
        msg["Message-ID"] = msgid
    msg.set_content("Please see the attached referral.")
    for name, data, subtype in attachments:
        msg.add_attachment(data, maintype="application", subtype=subtype, filename=name)
    return signed(msg.as_bytes(), sender)


def signed(raw, sender=GOOD):
    """Signed by the sender's own domain, as real mail from these senders is."""
    return dkimkeys.sign(raw, sender.rpartition("@")[2])


@pytest.fixture(autouse=True)
def hospital_approved(monkeypatch, conn):
    monkeypatch.setattr(mailbox, "dkim_dns", dkimkeys.dns_for(HOSPITAL, "example.net"))
    senders.set_domain(conn, HOSPITAL, "approved", "test")


@pytest.fixture
def mail_settings(make_settings):
    return make_settings(INTAKE_IMAP_HOST="mail.example.com")


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_pdf_from_an_allowed_sender_becomes_a_processed_referral(
    conn, mail_settings, kit_rules, sample
):
    raw = message(attachments=[("packet.pdf", sample("01-clean-orange"), "pdf")])
    imap = FakeImap([raw])
    (result,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and len(result["referral_ids"]) == 1
    row = conn.execute("SELECT * FROM referral").fetchone()
    assert (row["source"], row["sender"], row["stage"]) == ("email", GOOD, "extracted")
    assert imap.inbox == {} and len(imap.folders["INBOX.Processed"]) == 1
    log = conn.execute("SELECT * FROM intake_message").fetchone()
    assert (log["outcome"], log["source"], log["referral_ids"]) == (
        "accepted",
        "email",
        str(row["id"]),
    )


def test_message_without_a_pdf_is_rejected(conn, mail_settings, kit_rules):
    plain = message()
    docx = message(
        attachments=[("notes.docx", b"PK\x03\x04", "octet-stream")],
        msgid="<m2@example.com>",
    )
    results = mailbox.poll(FakeImap([plain, docx]), conn, mail_settings, kit_rules)
    assert [r["outcome"] for r in results] == ["rejected", "rejected"]
    assert all(r["reason"] == "no PDF attachment" for r in results)


def test_good_and_corrupt_pdf_in_one_email(conn, mail_settings, kit_rules, sample):
    raw = message(
        attachments=[
            ("good.pdf", sample("01-clean-orange"), "pdf"),
            ("photo.pdf", b"\xff\xd8\xff jpeg renamed", "pdf"),
        ]
    )
    (result,) = mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted" and len(result["referral_ids"]) == 1
    assert result["reason"] == "photo.pdf: not a PDF file"
    assert count(conn, "referral") == 1


def test_pdf_by_filename_with_generic_content_type_is_taken(
    conn, mail_settings, kit_rules, sample
):
    raw = message(
        attachments=[("Packet.PDF", sample("07-out-of-county"), "octet-stream")]
    )
    (result,) = mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    assert result["outcome"] == "accepted"


def test_same_message_seen_again_is_a_duplicate(conn, mail_settings, kit_rules, sample):
    raw = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")])
    mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    (again,) = mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    assert again["outcome"] == "duplicate"
    assert count(conn, "referral") == 1 and count(conn, "intake_message") == 1


def test_same_pdf_in_a_new_message_attaches_to_the_existing_referral(
    conn, mail_settings, kit_rules, sample
):
    first = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")])
    second = message(
        attachments=[("again.pdf", sample("01-clean-orange"), "pdf")],
        msgid="<m9@example.com>",
    )
    results = mailbox.poll(FakeImap([first, second]), conn, mail_settings, kit_rules)
    assert results[1]["outcome"] == "accepted"
    assert results[1]["reason"].startswith("again.pdf: same PDF as referral")
    assert count(conn, "referral") == 1


def test_message_without_an_id_is_deduplicated_by_content(
    conn, mail_settings, kit_rules, sample
):
    raw = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")], msgid=None)
    first = mailbox.handle_message(conn, mail_settings, kit_rules, raw)
    again = mailbox.handle_message(conn, mail_settings, kit_rules, raw)
    assert first["message_id"].startswith("sha256:") and again["outcome"] == "duplicate"


def test_oversize_attachment_is_rejected_with_the_reason(
    conn, make_settings, kit_rules, sample
):
    s = make_settings(
        INTAKE_IMAP_HOST="mail.example.com",
        KIT_MAX_PDF_MB="0",
    )
    raw = message(attachments=[("big.pdf", sample("01-clean-orange"), "pdf")])
    (result,) = mailbox.poll(FakeImap([raw]), conn, s, kit_rules)
    assert result["outcome"] == "rejected" and "larger than 0 MB" in result["reason"]


def test_failed_copy_leaves_the_message_in_the_inbox(
    conn, mail_settings, kit_rules, sample
):
    raw = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")])
    imap = FakeImap([raw], fail_copy=True)
    with pytest.raises(mailbox.MailboxError, match="copy"):
        mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert len(imap.inbox) == 1 and imap.deleted == set()


def test_main_says_when_email_intake_is_not_configured(capsys):
    assert mailbox.main([]) == 2
    assert "INTAKE_IMAP_HOST" in capsys.readouterr().out


def test_missing_filing_folder_stops_before_any_message_is_handled(
    conn, mail_settings, kit_rules, sample
):
    raw = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")])
    imap = FakeImap([raw], missing=["INBOX.Processed"])
    with pytest.raises(
        mailbox.MailboxError, match="INBOX.Processed.*INTAKE_PROCESSED_FOLDER"
    ):
        mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert count(conn, "referral") == 0 and count(conn, "intake_message") == 0
    assert len(imap.inbox) == 1


def test_resent_pdf_finishes_a_referral_that_was_never_read(
    conn, mail_settings, kit_rules, sample
):
    from kit import pipeline

    rid, _ = pipeline.ingest_pdf(
        conn, mail_settings, sample("01-clean-orange"), "p.pdf", "email"
    )
    raw = message(attachments=[("p.pdf", sample("01-clean-orange"), "pdf")])
    result = mailbox.handle_message(conn, mail_settings, kit_rules, raw)
    assert result["referral_ids"] == [rid]
    assert conn.execute("SELECT stage FROM referral").fetchone()[0] == "extracted"


def test_different_email_reusing_a_message_id_is_still_processed(
    conn, mail_settings, kit_rules, sample
):
    first = message(attachments=[("a.pdf", sample("01-clean-orange"), "pdf")])
    second = message(attachments=[("b.pdf", sample("07-out-of-county"), "pdf")])
    results = mailbox.poll(FakeImap([first, second]), conn, mail_settings, kit_rules)
    assert [r["outcome"] for r in results] == ["accepted", "accepted"]
    assert count(conn, "referral") == 2 and count(conn, "intake_message") == 2


def test_rejected_message_seen_again_is_still_filed_as_rejected(
    conn, mail_settings, kit_rules, sample
):
    senders.set_domain(conn, "example.net", "declined", "test")
    raw = message(
        sender="stranger@example.net",
        attachments=[("p.pdf", sample("01-clean-orange"), "pdf")],
    )
    with pytest.raises(mailbox.MailboxError):
        mailbox.poll(FakeImap([raw], fail_copy=True), conn, mail_settings, kit_rules)
    imap = FakeImap([raw])
    (again,) = mailbox.poll(imap, conn, mail_settings, kit_rules)
    assert again["outcome"] == "duplicate"
    assert len(imap.folders["INBOX.Rejected"]) == 1
    assert imap.folders["INBOX.Processed"] == {}


def test_nameless_non_pdf_attachment_is_not_treated_as_a_pdf(
    conn, mail_settings, kit_rules
):
    raw = message(attachments=[(None, b"PK\x03\x04 zip", "octet-stream")])
    (result,) = mailbox.poll(FakeImap([raw]), conn, mail_settings, kit_rules)
    assert result["outcome"] == "rejected" and result["reason"] == "no PDF attachment"


def test_pdf_sent_as_the_whole_message_body_is_taken(
    conn, mail_settings, kit_rules, sample
):
    msg = EmailMessage()
    msg["From"] = GOOD
    msg["Message-ID"] = "<body@example.com>"
    msg["Subject"] = "Scan"
    msg.set_content(sample("01-clean-orange"), maintype="application", subtype="pdf")
    result = mailbox.handle_message(
        conn, mail_settings, kit_rules, signed(msg.as_bytes())
    )
    assert result["outcome"] == "accepted" and count(conn, "referral") == 1


def test_pdf_inside_a_forwarded_message_is_found(
    conn, mail_settings, kit_rules, sample
):
    inner = EmailMessage()
    inner["From"] = "doctor@example.org"
    inner["Subject"] = "Original"
    inner.set_content("see attached")
    inner.add_attachment(
        sample("01-clean-orange"),
        maintype="application",
        subtype="pdf",
        filename="packet.pdf",
    )
    outer = EmailMessage()
    outer["From"] = GOOD
    outer["Message-ID"] = "<fwd@example.com>"
    outer["Subject"] = "Fwd: Original"
    outer.set_content("forwarding")
    outer.add_attachment(inner)
    result = mailbox.handle_message(
        conn, mail_settings, kit_rules, signed(outer.as_bytes())
    )
    assert result["outcome"] == "accepted" and result["reason"] == ""


def run_main(monkeypatch, settings, argv):
    monkeypatch.setattr(mailbox.config, "load_settings", lambda: settings)
    return mailbox.main(argv)


def test_single_run_still_ends_on_a_mailbox_error(make_settings, monkeypatch):
    def refuse(settings):
        raise mailbox.MailboxError("login refused")

    monkeypatch.setattr(mailbox, "connect", refuse)
    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    assert run_main(monkeypatch, s, []) == 1


def test_loop_keeps_going_after_a_mailbox_error(make_settings, monkeypatch, capsys):
    calls = []

    def refuse(settings):
        calls.append(1)
        raise mailbox.MailboxError("login refused")

    def sleep(seconds):
        if len(calls) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(mailbox, "connect", refuse)
    monkeypatch.setattr(mailbox.stopping, "wait", sleep)  # the loop's sleep (G8)
    monkeypatch.setattr(mailbox.stopping, "install", lambda: None)
    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    with pytest.raises(KeyboardInterrupt):
        run_main(monkeypatch, s, ["--loop", "5"])
    assert len(calls) == 2
    assert not (s.data_dir / "intake.ok").exists()


def test_successful_poll_writes_the_heartbeat(make_settings, monkeypatch):
    monkeypatch.setattr(mailbox, "connect", lambda settings: FakeImap([]))
    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    assert run_main(monkeypatch, s, []) == 0
    assert (s.data_dir / "intake.ok").read_text().startswith("20")


def test_loop_survives_a_dropped_connection_mid_poll(make_settings, monkeypatch):
    calls = []

    class Dropping(FakeImap):
        def select(self, folder):
            calls.append(1)
            raise mailbox.imaplib.IMAP4.abort("socket error: EOF")

    def sleep(seconds):
        if len(calls) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(mailbox, "connect", lambda settings: Dropping([]))
    monkeypatch.setattr(mailbox.stopping, "wait", sleep)  # the loop's sleep (G8)
    monkeypatch.setattr(mailbox.stopping, "install", lambda: None)
    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    with pytest.raises(KeyboardInterrupt):
        run_main(monkeypatch, s, ["--loop", "5"])
    assert len(calls) == 2
