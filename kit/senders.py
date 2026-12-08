"""Which sender domains RCP accepts mail from, and the mail held for a decision.

The web app only records decisions here. The mail poller acts on them on its next
pass, so the web process never needs the mailbox password."""

from kit import tracker

# Decisions an editor can take on a held message, by kind of message. A verified
# message proves its address, so the decision is about that address or its whole
# domain; an unverified one proves nothing, so it is about that one message only.
FOR_VERIFIED = (
    "approve_address",
    "decline_address",
    "approve_domain",
    "decline_domain",
)
FOR_UNVERIFIED = ("accept_once", "reject")
DOMAIN_DECISIONS = ("approve_domain", "decline_domain")

# Anyone can open an account at these, so approving one as a whole domain would let
# any of its users create referrals. Only single addresses there can be approved.
PUBLIC_PROVIDERS = frozenset(
    {
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "ymail.com",
        "icloud.com",
        "me.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "gmx.com",
        "mail.com",
        "zoho.com",
        "comcast.net",
        "att.net",
        "verizon.net",
        "cox.net",
    }
)


class DecisionError(ValueError):
    pass


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].lower().strip(".")


def is_public_provider(domain: str) -> bool:
    return domain.lower().strip(".") in PUBLIC_PROVIDERS


def address_status(conn, address: str) -> str | None:
    row = conn.execute(
        "SELECT status FROM sender_address WHERE address = ?", (address.lower(),)
    ).fetchone()
    return row["status"] if row else None


def set_address(conn, address: str, status: str, actor: str, now=None) -> None:
    with conn:
        conn.execute(
            "INSERT INTO sender_address (address, status, decided_by, decided_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (address) DO UPDATE SET"
            " status = excluded.status, decided_by = excluded.decided_by,"
            " decided_at = excluded.decided_at",
            (address.lower(), status, actor, tracker.iso(now or tracker.utcnow())),
        )


def remove_address(conn, address: str) -> None:
    with conn:
        conn.execute("DELETE FROM sender_address WHERE address = ?", (address.lower(),))


def addresses(conn) -> list:
    return conn.execute(
        "SELECT * FROM sender_address ORDER BY status, address"
    ).fetchall()


def domain_status(conn, domain: str) -> str | None:
    row = conn.execute(
        "SELECT status FROM sender_domain WHERE domain = ?", (domain.lower(),)
    ).fetchone()
    return row["status"] if row else None


def set_domain(conn, domain: str, status: str, actor: str, now=None) -> None:
    if is_public_provider(domain):
        # Enforced here, not only on the page, so no form or caller can get round it.
        raise DecisionError(
            f"{domain.lower()} is a public mail provider: approve single addresses"
            " there, never the whole domain"
        )
    with conn:
        conn.execute(
            "INSERT INTO sender_domain (domain, status, decided_by, decided_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (domain) DO UPDATE SET"
            " status = excluded.status, decided_by = excluded.decided_by,"
            " decided_at = excluded.decided_at",
            (domain.lower(), status, actor, tracker.iso(now or tracker.utcnow())),
        )


def remove_domain(conn, domain: str) -> None:
    with conn:
        conn.execute("DELETE FROM sender_domain WHERE domain = ?", (domain.lower(),))


def domains(conn) -> list:
    return conn.execute(
        "SELECT * FROM sender_domain ORDER BY status, domain"
    ).fetchall()


def hold(conn, message_id, sender, subject, attachments, verified, why, now=None):
    """Record a held message once; seeing it again changes nothing."""
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO held_message (message_id, sender, domain, subject,"
            " attachments, verified, why, held_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                sender,
                domain_of(sender),
                subject,
                ", ".join(attachments),
                1 if verified else 0,
                why,
                tracker.iso(now or tracker.utcnow()),
            ),
        )


def held(conn, message_id: str):
    return conn.execute(
        "SELECT * FROM held_message WHERE message_id = ?", (message_id,)
    ).fetchone()


def pending(conn) -> list:
    return conn.execute(
        "SELECT * FROM held_message WHERE outcome = '' ORDER BY held_at, id"
    ).fetchall()


def anything_to_release(conn) -> bool:
    """Is there a held message the next poll could now let through or reject? An
    editor's decision on it, or a verified one whose domain has since been decided.
    Otherwise the held folder is not re-read: its packets can be large."""
    row = conn.execute(
        "SELECT 1 FROM held_message WHERE outcome = '' AND (decision != ''"
        " OR (verified = 1 AND (domain IN (SELECT domain FROM sender_domain)"
        " OR sender IN (SELECT address FROM sender_address))))"
        " LIMIT 1"
    ).fetchone()
    return row is not None


def decide(conn, held_id: int, decision: str, actor: str, now=None) -> None:
    row = conn.execute(
        "SELECT * FROM held_message WHERE id = ? AND outcome = ''", (held_id,)
    ).fetchone()
    if row is None:
        raise DecisionError("that message is no longer waiting for a decision")
    allowed = FOR_VERIFIED if row["verified"] else FOR_UNVERIFIED
    if decision not in allowed:
        raise DecisionError(f"{decision} does not apply to this message")
    status = "approved" if decision.startswith("approve") else "declined"
    if decision in DOMAIN_DECISIONS:
        set_domain(conn, row["domain"], status, actor, now)
    elif decision in FOR_VERIFIED:
        set_address(conn, row["sender"], status, actor, now)
    with conn:
        conn.execute(
            "UPDATE held_message SET decision = ?, decided_by = ?, decided_at = ?"
            " WHERE id = ?",
            (decision, actor, tracker.iso(now or tracker.utcnow()), held_id),
        )


def resolve(conn, message_id: str, outcome: str) -> None:
    with conn:
        conn.execute(
            "UPDATE held_message SET outcome = ? WHERE message_id = ?",
            (outcome, message_id),
        )
