"""Email intake: pull PDF attachments from an IMAP mailbox. Receive only.

Run once:   venv/bin/python -m kit.mailbox
Keep going: venv/bin/python -m kit.mailbox --loop 30
"""

import argparse
import email
import email.policy
import hashlib
import imaplib
import logging
import sqlite3
from email.utils import parseaddr

import dkim

from kit import config, db, pdftext, pipeline, readqueue, retry, senders, stopping
from kit import tracker
from kit import rules as rules_mod


class MailboxError(Exception):
    pass


# The TXT lookup DKIM uses. None means the real DNS; tests put a stand-in here.
dkim_dns = None


def _same_organisation(found: str, sender_domain: str) -> bool:
    """The signing domain is the sender's own, or a subdomain of it. A parent
    domain (example.com for hospital.example.com) proves nothing."""
    found = found.lower().strip(".")
    return found == sender_domain or found.endswith("." + sender_domain)


def verify_sender(raw: bytes, sender: str) -> tuple[bool, str]:
    """Did the sender's own domain sign this message (DKIM)?

    Checked here, not taken from a header the mail server may or may not write: a
    forger cannot make a valid signature for a domain they do not control. The
    From header must be signed (DKIM requires it) and must be the only one, and a
    signature that covers only the start of the body (l=) is refused, because
    anything could be added after it."""
    sender_domain = sender.rpartition("@")[2].lower()
    plain = email.message_from_bytes(raw)
    if len(plain.get_all("From") or []) != 1:
        return False, "the message must have exactly one From header"
    count = len(plain.get_all("DKIM-Signature") or [])
    if not count:
        return False, "no DKIM signature"
    lookup = {"dnsfunc": dkim_dns} if dkim_dns else {}
    partial = False
    for idx in range(count):
        checker = dkim.DKIM(raw)
        try:
            ok = checker.verify(idx=idx, **lookup)
        except Exception:  # noqa: BLE001 - sender-made input: any failure is "not verified"
            continue
        if not ok or not checker.domain:
            continue
        if b"l" in checker.signature_fields:
            partial = True
            continue
        if _same_organisation(checker.domain.decode(errors="replace"), sender_domain):
            return True, ""
    if partial:
        return False, "the signature covers only part of the message"
    return False, f"no valid DKIM signature from {sender_domain}"


def _pdf_parts(msg):
    """Every PDF anywhere in the message: an attachment, the whole body, or inside
    a forwarded message. A part with no filename counts only if it says it is a PDF."""
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename() or ""
        is_pdf = part.get_content_type() == "application/pdf"
        if is_pdf or name.lower().endswith(".pdf"):
            yield name or "attachment.pdf", part.get_payload(decode=True) or b""


def handle_message(
    conn, settings, rules, raw: bytes, process_fn=None, now=None
) -> dict:
    process_fn = process_fn or pipeline.process
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    # Message-ID alone is not a safe key: a different email can reuse one, and it
    # would be dropped unread. The content hash makes the key this exact message.
    digest = hashlib.sha256(raw).hexdigest()
    message_id = str(msg["Message-ID"] or "").strip()
    message_id = (
        f"{message_id} sha256:{digest[:16]}" if message_id else f"sha256:{digest}"
    )
    sender = parseaddr(str(msg["From"] or ""))[1].lower()
    subject = str(msg["Subject"] or "")[:200]
    seen = conn.execute(
        "SELECT outcome FROM intake_message WHERE message_id = ?", (message_id,)
    ).fetchone()
    if seen:
        return {
            "message_id": message_id,
            "sender": sender,
            "outcome": "duplicate",
            "reason": "message already processed",
            "referral_ids": [],
            "first_outcome": seen["outcome"],
        }
    parts = list(_pdf_parts(msg))
    if not parts:
        # Nothing to make a referral from: not worth anyone's decision.
        return _record(
            conn, message_id, sender, subject, now, [], ["no PDF attachment"]
        )
    held = senders.held(conn, message_id)
    decision = held["decision"] if held else ""
    domain = senders.domain_of(sender)
    verified, why = verify_sender(raw, sender)
    # A decision about this exact address wins over one about its whole domain.
    by_address = senders.address_status(conn, sender)
    status = by_address or senders.domain_status(conn, domain)
    accepted_by = ""
    if decision == "reject":
        reasons = [f"rejected by {held['decided_by']} (sender could not be verified)"]
        return _record(conn, message_id, sender, subject, now, [], reasons)
    if decision == "accept_once":
        accepted_by = held["decided_by"]
    elif verified and status == "declined":
        declined = f"sender {sender}" if by_address else f"sender domain {domain}"
        reasons = [f"{declined} was declined"]
        return _record(conn, message_id, sender, subject, now, [], reasons)
    elif not (verified and status == "approved"):
        reason = why if not verified else f"waiting for approval of {sender}"
        senders.hold(
            conn, message_id, sender, subject, [n for n, _ in parts], verified, why, now
        )
        return {
            "message_id": message_id,
            "sender": sender,
            "outcome": "held",
            "reason": reason,
            "referral_ids": [],
        }
    ids: list[int] = []
    reasons: list[str] = []
    if accepted_by:
        reasons.append(f"unverified sender, accepted by {accepted_by}")
    for name, data in parts:
        try:
            referral_id, created = pipeline.ingest_pdf(
                conn, settings, data, name, "email", sender, subject, now
            )
        except pdftext.PdfRejected as exc:
            reasons.append(f"{name}: {exc}")
            continue
        if created and accepted_by:
            # Before the read, so the referral is still re-evaluated as usual (that
            # only happens while the latest history entry is the system's).
            _note_unverified(conn, referral_id, sender, accepted_by, now)
        unread = not conn.execute(
            "SELECT 1 FROM field WHERE referral_id = ? LIMIT 1", (referral_id,)
        ).fetchone()
        if created or unread:
            process_fn(conn, settings, rules, referral_id)
        if not created:
            reasons.append(f"{name}: same PDF as referral {referral_id}")
        ids.append(referral_id)
    return _record(conn, message_id, sender, subject, now, ids, reasons)


def _note_unverified(conn, referral_id, sender, actor, now) -> None:
    with conn:
        conn.execute(
            "INSERT INTO stage_event (referral_id, stage, actor, blocker, at)"
            " VALUES (?, 'received', ?, ?, ?)",
            (
                referral_id,
                actor,
                f"accepted by {actor} although the sender {sender} could not be"
                " verified",
                tracker.iso(now or tracker.utcnow()),
            ),
        )


def _record(conn, message_id, sender, subject, now, ids, reasons) -> dict:
    """The final outcome: logged once, and closes any held entry for the message."""
    outcome = "accepted" if ids else "rejected"
    reason = "; ".join(reasons)
    with conn:
        conn.execute(
            "INSERT INTO intake_message (message_id, source, sender, subject, received_at,"
            " outcome, reason, referral_ids) VALUES (?, 'email', ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                sender,
                subject,
                tracker.iso(now or tracker.utcnow()),
                outcome,
                reason,
                ",".join(str(i) for i in ids),
            ),
        )
    senders.resolve(conn, message_id, outcome)
    return {
        "message_id": message_id,
        "sender": sender,
        "outcome": outcome,
        "reason": reason,
        "referral_ids": ids,
    }


def _ok(result, what: str):
    if result[0] != "OK":
        raise MailboxError(f"IMAP {what} failed: {result[1]!r}")
    return result[1]


def poll(imap, conn, settings, rules, process_fn=None, now=None) -> list[dict]:
    """Handle every message in the intake folder, then the held folder, and file
    each one. Nothing is deleted from the server: a message moves to the processed,
    rejected or held folder, and only after the copy is confirmed. A held message
    stays in the held folder until an editor's decision lets it through."""
    # Prove the filing folders exist before touching a message: otherwise the
    # first message is recorded, cannot be filed, and blocks every one behind it.
    for folder, setting in (
        (settings.processed_folder, "INTAKE_PROCESSED_FOLDER"),
        (settings.rejected_folder, "INTAKE_REJECTED_FOLDER"),
        (settings.held_folder, "INTAKE_HELD_FOLDER"),
    ):
        imap.create(folder)  # "already exists" is fine; status is the real check
        if imap.status(folder, "(MESSAGES)")[0] != "OK":
            raise MailboxError(
                f"filing folder {folder} is not available on the mail server;"
                f" set {setting} in intake.env to a folder that exists"
            )
    results = []
    busy = settings.data_dir / "intake.busy"
    try:
        for source in (settings.imap_folder, settings.held_folder):
            if stopping.requested():
                break  # graceful stop (G8): do not open another folder
            if source == settings.held_folder and not senders.anything_to_release(conn):
                continue
            _ok(imap.select(source), "select")
            found = _ok(imap.uid("search", None, "ALL"), "search")
            uids = found[0].split() if found and found[0] else []
            moved = False
            for uid in uids:
                # Graceful stop (G8): only BETWEEN messages, never between a
                # message's copy and its delete, so nothing is filed twice or lost.
                if stopping.requested():
                    break
                fetched = _ok(imap.uid("fetch", uid, "(RFC822)"), "fetch")
                raw = next(
                    (part[1] for part in fetched if isinstance(part, tuple)), None
                )
                if raw is None:
                    raise MailboxError("IMAP fetch returned no message body")
                # Alive while busy: a packet can take minutes to read, and a whole pass
                # of them far longer, so intake.ok alone would make it look dead.
                busy.write_text(tracker.iso(tracker.utcnow()))
                result = handle_message(conn, settings, rules, raw, process_fn, now)
                if result["outcome"] == "held" and source == settings.held_folder:
                    continue  # still waiting: leave it where it is, nothing to report
                results.append(result)
                if result["outcome"] == "held":
                    dest = settings.held_folder
                else:
                    # A message seen before is filed where its first handling put it.
                    rejected = "rejected" in (
                        result["outcome"],
                        result.get("first_outcome"),
                    )
                    dest = (
                        settings.rejected_folder
                        if rejected
                        else settings.processed_folder
                    )
                _ok(imap.uid("copy", uid, dest), f"copy to {dest}")
                _ok(imap.uid("store", uid, "+FLAGS", "(\\Deleted)"), "flag")
                moved = True
            if moved:
                imap.expunge()
    finally:
        busy.unlink(missing_ok=True)
    return results


def connect(settings):
    try:
        imap = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30)
        imap.login(settings.imap_user, settings.imap_password)
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError(f"could not log in to {settings.imap_host}: {exc}") from exc
    return imap


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the intake mailbox for referral PDFs."
    )
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        settings = config.load_settings()
    except config.ConfigError as exc:
        print(f"Cannot start: {exc}")
        return 2
    if not settings.email_enabled:
        print("Email intake is disabled: set INTAKE_IMAP_HOST in intake.env")
        return 2
    try:
        rules = rules_mod.load_rules(settings.rules_dir)
    except rules_mod.RuleError as exc:
        print(f"Rule file problem: {exc}")
        return 2
    conn = db.connect(settings.db_path)
    if args.loop:
        stopping.install()  # one-shot runs keep the default SIGTERM behaviour
    while True:
        results = None
        try:
            imap = connect(settings)
            try:
                results = poll(imap, conn, settings, rules)
            finally:
                try:
                    imap.logout()
                except (OSError, imaplib.IMAP4.error):
                    pass
        except MailboxError as exc:
            print(f"Mailbox problem: {exc}")
            if not args.loop:
                return 1
        except (OSError, imaplib.IMAP4.error, sqlite3.Error) as exc:
            # A dropped connection or a busy database must not end a looping poller.
            print(f"Mailbox problem: {type(exc).__name__}")
            if not args.loop:
                return 1
        if results is not None:
            for result in results:
                print(
                    f"{result['outcome']}: from {result['sender']}"
                    f" referrals={result['referral_ids']} {result['reason']}"
                )
            print(f"checked: {len(results)} message(s)")
            # The health check reads this: no fresh heartbeat means mail is not flowing.
            (settings.data_dir / "intake.ok").write_text(tracker.iso(tracker.utcnow()))
        # Failed reads of emailed packets get another go here, outside any web request,
        # even when this pass could not reach the mailbox.
        try:
            for r in retry.retry_failed(conn, settings, rules):
                state = "read" if r["ok"] else "still failing"
                print(f"retried referral {r['id']} (try {r['try']}): {state}")
        except sqlite3.Error as exc:
            print(f"Retry problem: {type(exc).__name__}")
        # Packets uploaded or retried in live mode wait here to be read (G11).
        try:
            for rid in readqueue.run_queued(conn, settings, rules):
                print(f"read queued referral {rid}")
        except sqlite3.Error as exc:
            print(f"Queue problem: {type(exc).__name__}")
        if not args.loop:
            return 0
        if stopping.requested() or stopping.wait(args.loop):
            print("stopping: the current message was finished; exiting")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
