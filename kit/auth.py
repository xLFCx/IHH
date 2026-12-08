"""Who may change things. THE ONLY sign-in code in the kit.

Two ways to sign in, both through the one form (fields `name` and `passcode`):
  - a per-person account from KIT_ACCOUNTS (hashes only, see `parse_accounts`);
  - the shared editor passcode KIT_EDITOR_PASSCODE, which acts as an admin.
When `name` is an account login, only that account's passcode is accepted.

Keep these names, which the rest of the kit uses:
    current_user() -> str | None      editor's display name, or None
    editor_required                   decorator for routes that change anything
    bp                                blueprint with endpoints auth.signin, auth.signout
Added here: current_role(), admin_required, ROLES.
"""

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import sys
from dataclasses import dataclass
from functools import lru_cache, wraps

from flask import Blueprint, redirect, render_template, request, session, url_for

from kit import appctx, limits, security, tracker

bp = Blueprint("auth", __name__)
SIGNIN_TRIES = 5
SIGNIN_WINDOW_SECONDS = 600


SIGNIN_GLOBAL_FAILURES = 100

# Every role can edit referrals; only admin opens the admin pages.
ROLES = {
    "coordinator": "Coordinator",
    "lvn": "LVN",
    "admin": "Admin",
}
# G5: the shared team passcode is a coordinator. Admin pages need a named admin account.
SHARED_ROLE = "coordinator"

# scrypt cost. n=2**14, r=8 uses 16 MB; the caps stop a bad env line from asking
# for gigabytes. maxmem is passed explicitly (OpenSSL's default is 32 MB).
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
SCRYPT_MAX_N, SCRYPT_MAX_R, SCRYPT_MAX_P = 2**17, 16, 4
SCRYPT_MAXMEM = 256 * 1024 * 1024
_LOGIN = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
_NAME = re.compile(r"[^:,\n\r]{1,60}")
_B64 = re.compile(r"[A-Za-z0-9_-]{16,128}")


@dataclass(frozen=True)
class Account:
    login: str
    name: str
    role: str
    n: int
    r: int
    p: int
    salt: bytes
    digest: bytes


class AccountsError(ValueError):
    pass


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _scrypt(passcode: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        passcode.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32
    )


def hash_passcode(passcode: str) -> str:
    """The stored form: scrypt.<n>.<r>.<p>.<salt>.<digest> (base64url, no padding)."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(passcode, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt.{SCRYPT_N}.{SCRYPT_R}.{SCRYPT_P}.{_b64e(salt)}.{_b64e(digest)}"


def account_line(login: str, name: str, role: str, passcode: str) -> str:
    """One KIT_ACCOUNTS entry. Validated by parsing it back."""
    entry = f"{login}:{name}:{role}:{hash_passcode(passcode)}"
    parse_accounts(entry)
    return entry


def _parse_hash(text: str) -> tuple[int, int, int, bytes, bytes]:
    parts = text.split(".")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise AccountsError("hash must be scrypt.<n>.<r>.<p>.<salt>.<digest>")
    try:
        n, r, p = (int(x) for x in parts[1:4])
    except ValueError as exc:
        raise AccountsError("scrypt parameters must be numbers") from exc
    if not (2 <= n <= SCRYPT_MAX_N and n & (n - 1) == 0):
        raise AccountsError("scrypt n must be a power of two up to 2**17")
    if not (1 <= r <= SCRYPT_MAX_R and 1 <= p <= SCRYPT_MAX_P):
        raise AccountsError("scrypt r or p out of range")
    if not (_B64.fullmatch(parts[4]) and _B64.fullmatch(parts[5])):
        raise AccountsError("salt and digest must be base64url")
    return n, r, p, _b64d(parts[4]), _b64d(parts[5])


def parse_accounts(raw: str) -> dict[str, Account]:
    """KIT_ACCOUNTS: comma-separated `login:Display Name:role:scrypt.…` entries.
    Raises AccountsError naming the entry number on anything malformed."""
    accounts: dict[str, Account] = {}
    for number, entry in enumerate((e.strip() for e in raw.split(",") if e.strip()), 1):
        fields = entry.split(":")
        if len(fields) != 4:
            raise AccountsError(f"account {number}: needs login:name:role:hash")
        login, name, role, hashed = (f.strip() for f in fields)
        if not _LOGIN.fullmatch(login):
            raise AccountsError(
                f"account {number}: login must be 2-32 of a-z 0-9 . _ -"
            )
        if not _NAME.fullmatch(name):
            raise AccountsError(f"account {number}: name must be 1-60 characters")
        if role not in ROLES:
            raise AccountsError(
                f"account {number}: role must be one of {sorted(ROLES)}"
            )
        if login in accounts:
            raise AccountsError(f"account {number}: login {login!r} appears twice")
        try:
            n, r, p, salt, digest = _parse_hash(hashed)
        except AccountsError as exc:
            raise AccountsError(f"account {number}: {exc}") from exc
        accounts[login] = Account(login, name, role, n, r, p, salt, digest)
    return accounts


@lru_cache(maxsize=4)
def _accounts_for(raw: str) -> dict[str, Account]:
    try:
        return parse_accounts(raw)
    except AccountsError as exc:
        # The app still starts and the shared passcode still works; say why once.
        print(f"kit.auth: KIT_ACCOUNTS ignored: {exc}", file=sys.stderr, flush=True)
        return {}


def accounts() -> dict[str, Account]:
    return _accounts_for(appctx.settings().accounts)


# Compared against when the login is unknown, so a miss costs the same as a hit.
_DUMMY = Account(
    "-", "-", "coordinator", SCRYPT_N, SCRYPT_R, SCRYPT_P, b"\0" * 16, b"\0" * 32
)


def _check(account: Account | None, passcode: str) -> bool:
    target = account or _DUMMY
    digest = _scrypt(passcode, target.salt, target.n, target.r, target.p)
    return hmac.compare_digest(digest, target.digest) and account is not None


def _network(address: str) -> str:
    """What a lockout is counted against: one IPv4 address, or one IPv6 /64 (a
    single home or phone holds a whole /64 and can rotate through it freely)."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return address


def current_user() -> str | None:
    if not appctx.settings().public:
        # LAN/VPN demo mode: no sign-in, everyone is the coordinator.
        return "coordinator"
    login = session.get("login")
    if login and login not in accounts():
        return None  # the account was removed or renamed since sign-in
    return session.get("editor")


def current_role() -> str | None:
    if not appctx.settings().public:
        return "admin"
    if current_user() is None:
        return None
    # A session with no account login came from the shared passcode. Its role is always
    # today's SHARED_ROLE, never the one stored at sign-in: when SHARED_ROLE changes
    # (it was "admin" until G5), sessions already signed in must not keep the old role.
    if not session.get("login"):
        return SHARED_ROLE
    return session.get("role") or SHARED_ROLE


def _refuse(heading: str, message: str):
    page = render_template(
        "message.html", heading=heading, message=message, back=url_for("auth.signin")
    )
    return page, 403


def editor_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            return _refuse(
                "Sign in to do that",
                "This site is read-only until you sign in as an editor.",
            )
        return view(*args, **kwargs)

    return wrapper


def signin_required(view):
    """For pages that SHOW referral data: real packets are patient information, so
    a visitor who is not signed in gets the sign-in form instead (403)."""

    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            return _page(None, 403, gated=True)
        return view(*args, **kwargs)

    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            return _refuse(
                "Sign in to do that",
                "This site is read-only until you sign in as an editor.",
            )
        if current_role() != "admin":
            return _refuse("Admins only", "This page is for admin accounts.")
        return view(*args, **kwargs)

    return wrapper


@bp.app_context_processor
def inject():
    user = current_user()
    role = current_role()
    return {
        "user": user,
        "role": ROLES.get(role or "", "") if appctx.settings().public else "",
        "can_edit": user is not None,
        "can_admin": role == "admin",
        # Held mail (G6) is for coordinators and admins, not LVNs.
        "can_triage": role in ("coordinator", "admin"),
        "public": appctx.settings().public,
    }


def _record(conn, login: str, ok: bool, network: str) -> None:
    """Sign-in history: who tried, from which network, and whether it worked.
    Never the passcode."""
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS signin_event (id INTEGER PRIMARY KEY,"
            " at TEXT NOT NULL, login TEXT NOT NULL, ok INTEGER NOT NULL,"
            " network TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO signin_event (at, login, ok, network) VALUES (?, ?, ?, ?)",
            (tracker.iso(tracker.utcnow()), login[:60], int(ok), network),
        )
    result = "ok" if ok else "refused"
    print(
        f"kit.auth signin {result} login={login[:60]!r} net={network}",
        file=sys.stderr,
        flush=True,
    )


def recent_signins(conn, limit: int = 50) -> list[dict]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'signin_event'"
    ).fetchone()
    if not exists:
        return []
    rows = conn.execute(
        "SELECT at, login, ok, network FROM signin_event ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {"at": r[0], "login": r[1], "ok": bool(r[2]), "network": r[3]} for r in rows
    ]


def _signin_enabled() -> bool:
    return bool(appctx.settings().editor_passcode or accounts())


def _page(error, status, enabled=None, gated=False):
    if enabled is None:
        enabled = _signin_enabled()
    page = render_template(
        "auth/signin.html", enabled=enabled, error=error, gated=gated
    )
    return page, status


@bp.route("/signin", methods=["GET", "POST"])
def signin():
    passcode = appctx.settings().editor_passcode
    people = accounts()
    if not passcode and not people:
        return _page(None, 200 if request.method == "GET" else 403, enabled=False)
    if request.method == "GET":
        return _page(None, 200)
    conn, wait = appctx.conn(), "Too many attempts. Wait ten minutes and try again."
    # Wrong passcodes from many addresses at once: pause sign-in for everyone.
    failures = limits.used(conn, "signin:failures", SIGNIN_WINDOW_SECONDS)
    if failures >= SIGNIN_GLOBAL_FAILURES:
        return _page(wait, 429)
    network = _network(security.client_ip())
    # Only WRONG passcodes count against an address: a clinic or an event venue puts
    # every member of staff behind one address, and correct sign-ins must not lock them out.
    key = f"signin:{network}"
    if limits.used(conn, key, SIGNIN_WINDOW_SECONDS) >= SIGNIN_TRIES:
        return _page(wait, 429)
    sent = request.form.get("passcode", "")
    name = request.form.get("name", "").strip()[:60]
    account = people.get(name.lower())
    # One scrypt on every attempt, known login or not, so timing tells nothing.
    if _check(account, sent):
        display, role, login = account.name, account.role, account.login
    elif (
        account is None
        and passcode
        and hmac.compare_digest(sent.encode(), passcode.encode())
    ):
        display, role, login = name or "editor", SHARED_ROLE, None
    else:
        limits.allow(conn, key, SIGNIN_TRIES, SIGNIN_WINDOW_SECONDS)
        limits.allow(
            conn, "signin:failures", SIGNIN_GLOBAL_FAILURES, SIGNIN_WINDOW_SECONDS
        )
        _record(conn, name or "-", False, network)
        return _page("That passcode was not recognised.", 403)
    session.clear()  # a fresh session, so a pre-login cookie cannot be reused
    session["editor"] = display
    session["role"] = role
    if login:
        session["login"] = login
    _record(conn, login or f"shared:{display}", True, network)
    return redirect(url_for("referrals"))


@bp.post("/signout")
def signout():
    session.clear()
    return redirect(url_for("referrals"))


@bp.get("/admin/signins")
@admin_required
def signins():
    people = sorted(accounts().values(), key=lambda a: (a.role, a.login))
    return render_template(
        "auth/signins.html",
        events=recent_signins(appctx.conn()),
        people=people,
        roles=ROLES,
    )
