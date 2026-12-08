"""Per-person sign-in accounts (kit.auth) and the demo-account tool."""

import pytest

from kit import auth, web
from tools import accounts as accounts_tool

SHARED = "open-sesame-123"
PEOPLE = {
    "coord": ("Casey Coordinator", "coordinator", "coord-pass-1234"),
    "nurse": ("Lee LVN", "lvn", "nurse-pass-1234"),
    "boss": ("Ari Admin", "admin", "admin-pass-1234"),
}


@pytest.fixture(scope="module")
def account_env():
    return ",".join(
        auth.account_line(login, name, role, pw)
        for login, (name, role, pw) in PEOPLE.items()
    )


def make_client(make_settings, kit_rules, accounts="", passcode=SHARED):
    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE=passcode,
        KIT_SECRET_KEY="k" * 40,
        KIT_ACCOUNTS=accounts,
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


@pytest.fixture
def site(make_settings, kit_rules, account_env):
    return make_client(make_settings, kit_rules, account_env)


def signin(client, name, passcode, ip="203.0.113.9"):
    return client.post(
        "/signin",
        data={"name": name, "passcode": passcode},
        headers={"CF-Connecting-IP": ip},
    )


def test_each_account_signs_in_and_is_shown_by_name_and_role(site):
    reply = signin(site, "coord", "coord-pass-1234")
    assert reply.status_code == 302
    html = site.get("/referrals").get_data(as_text=True)
    assert "Casey Coordinator" in html and "Coordinator" in html
    assert site.get("/upload").status_code == 200


def test_login_is_matched_without_regard_to_case(site):
    assert signin(site, "Coord", "coord-pass-1234").status_code == 302


def test_account_login_with_the_shared_passcode_is_refused(site):
    reply = signin(site, "coord", SHARED)
    assert reply.status_code == 403
    assert "not recognised" in reply.get_data(as_text=True)
    assert site.get("/upload").status_code == 403


def test_unknown_login_and_wrong_passcode_get_the_same_answer(site):
    unknown = signin(site, "nobody-here", "whatever-1234", ip="203.0.113.10")
    known = signin(site, "coord", "whatever-1234", ip="203.0.113.11")
    assert unknown.status_code == known.status_code == 403
    assert unknown.get_data() == known.get_data()


def test_shared_passcode_signs_in_as_a_coordinator_not_an_admin(site):
    # G5: admin pages need a named admin account; the team passcode edits referrals only.
    assert signin(site, "Dana", SHARED).status_code == 302
    assert site.get("/upload").status_code == 200
    for path in ("/admin/", "/admin/mail", "/admin/signins"):
        assert site.get(path).status_code == 403, path
    html = site.get("/referrals").get_data(as_text=True)
    assert 'href="/admin/"' not in html


def test_a_session_signed_in_as_admin_before_g5_loses_admin(site):
    # Before G5 the shared passcode stored role "admin" in the session cookie.
    assert signin(site, "Dana", SHARED).status_code == 302
    with site.session_transaction() as sess:
        sess["role"] = "admin"
    assert site.get("/admin/").status_code == 403


@pytest.mark.parametrize("login", ["coord", "nurse"])
def test_coordinator_and_lvn_cannot_open_admin_pages(site, login):
    assert signin(site, login, PEOPLE[login][2]).status_code == 302
    for path in ("/admin/", "/admin/mail", "/admin/signins"):
        reply = site.get(path)
        assert reply.status_code == 403, path
        assert "Admins only" in reply.get_data(as_text=True)
    html = site.get("/referrals").get_data(as_text=True)
    assert 'href="/admin/"' not in html


def test_admin_account_opens_admin_pages(site):
    assert signin(site, "boss", "admin-pass-1234").status_code == 302
    assert site.get("/admin/").status_code == 200
    html = site.get("/admin/signins").get_data(as_text=True)
    assert "Casey Coordinator" in html and "Lee LVN" in html


def test_sign_in_history_records_the_login_never_the_passcode(site):
    signin(site, "coord", "wrong-pass-9999", ip="203.0.113.20")
    signin(site, "boss", "admin-pass-1234", ip="203.0.113.21")
    html = site.get("/admin/signins").get_data(as_text=True)
    assert "Refused" in html and "Signed in" in html and "coord" in html
    assert "wrong-pass-9999" not in html and "admin-pass-1234" not in html


def test_account_attempts_share_the_address_lockout(site):
    for _ in range(auth.SIGNIN_TRIES):
        assert (
            signin(site, "coord", "wrong-pass-9999", ip="198.51.100.7").status_code
            == 403
        )
    # The right passcode from the same address now waits too.
    assert (
        signin(site, "coord", "coord-pass-1234", ip="198.51.100.7").status_code == 429
    )
    assert (
        signin(site, "coord", "coord-pass-1234", ip="198.51.100.8").status_code == 302
    )


def test_removed_account_is_signed_out(make_settings, kit_rules, account_env):
    first = make_client(make_settings, kit_rules, account_env)
    assert signin(first, "coord", "coord-pass-1234").status_code == 302
    cookie = first.get_cookie("kit")
    assert cookie is not None
    # Same secret key, so the second app accepts the cookie; only the account is gone.
    others = ",".join(e for e in account_env.split(",") if not e.startswith("coord:"))
    second = make_client(make_settings, kit_rules, others)
    second.set_cookie(cookie.key, cookie.value, domain=cookie.domain)
    assert second.get("/upload").status_code == 403
    still = make_client(make_settings, kit_rules, account_env)
    still.set_cookie(cookie.key, cookie.value, domain=cookie.domain)
    assert still.get("/upload").status_code == 200


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "garbage",
        "coord:Casey:coordinator:plaintext-passcode",
        "coord:Casey:superuser:scrypt.16384.8.1.AAAAAAAAAAAAAAAAAAAAAA.AAAAAAAAAAAAAAAAAAAAAA",
        "coord:Casey:admin:scrypt.1073741824.8.1.AAAAAAAAAAAAAAAAAAAAAA.AAAAAAAAAAAAAAAAAAAAAA",
    ],
)
def test_empty_or_malformed_accounts_leave_the_shared_passcode_working(
    make_settings, kit_rules, raw
):
    client = make_client(make_settings, kit_rules, raw)
    assert client.get("/signin").status_code == 200
    assert signin(client, "coord", "plaintext-passcode").status_code == 403
    assert signin(client, "Dana", SHARED, ip="203.0.113.30").status_code == 302
    assert client.get("/upload").status_code == 200


def test_accounts_alone_enable_sign_in(make_settings, kit_rules, account_env):
    client = make_client(make_settings, kit_rules, account_env, passcode="")
    assert "<form" in client.get("/signin").get_data(as_text=True)
    assert signin(client, "nurse", "nurse-pass-1234").status_code == 302


@pytest.mark.parametrize(
    "raw, message",
    [
        ("a:B:coordinator:x", "login"),
        ("coord:B:chief:x", "role"),
        ("coord:B:admin:md5.x", "hash"),
        ("coord:B:admin", "login:name:role:hash"),
    ],
)
def test_parse_errors_name_the_problem(raw, message):
    with pytest.raises(auth.AccountsError, match=message):
        auth.parse_accounts(raw)


def test_duplicate_login_is_an_error(account_env):
    first = account_env.split(",")[0]
    with pytest.raises(auth.AccountsError, match="twice"):
        auth.parse_accounts(f"{first},{first}")


def test_demo_tool_writes_hashes_and_a_private_login_sheet(tmp_path):
    env_out, sheet = tmp_path / "accounts.env", tmp_path / "logins.txt"
    accounts_tool.main(["demo", "--env-out", str(env_out), "--sheet-out", str(sheet)])
    assert env_out.stat().st_mode & 0o777 == 0o600
    assert sheet.stat().st_mode & 0o777 == 0o600
    line = env_out.read_text().strip()
    assert line.startswith("KIT_ACCOUNTS=")
    people = auth.parse_accounts(line.split("=", 1)[1])
    assert {a.role for a in people.values()} == set(auth.ROLES)
    text = sheet.read_text()
    for login, account in people.items():
        password = next(
            row.split()[-1] for row in text.splitlines() if row.startswith(login + " ")
        )
        assert password not in line
        assert auth._check(account, password)


def test_demo_tool_refuses_to_overwrite(tmp_path):
    env_out, sheet = tmp_path / "accounts.env", tmp_path / "logins.txt"
    env_out.write_text("keep")
    with pytest.raises(SystemExit):
        accounts_tool.main(
            ["demo", "--env-out", str(env_out), "--sheet-out", str(sheet)]
        )
    assert env_out.read_text() == "keep" and not sheet.exists()


def test_many_correct_sign_ins_from_one_address_are_not_locked_out(site):
    # A whole team behind one office or venue address signs in within minutes.
    for n in range(auth.SIGNIN_TRIES * 3):
        reply = signin(site, "coord", "coord-pass-1234", ip="198.51.100.40")
        assert reply.status_code == 302, n


def test_wrong_passcodes_still_lock_the_address(site):
    for _ in range(auth.SIGNIN_TRIES):
        assert (
            signin(site, "coord", "nope-nope-1234", ip="198.51.100.41").status_code
            == 403
        )
    assert (
        signin(site, "coord", "coord-pass-1234", ip="198.51.100.41").status_code == 429
    )


@pytest.mark.parametrize(
    "login, shown", [("coord", True), ("boss", True), ("nurse", False)]
)
def test_held_mail_is_in_the_nav_for_coordinators_and_admins_only(site, login, shown):
    assert signin(site, login, PEOPLE[login][2]).status_code == 302
    nav = site.get("/guide").get_data(as_text=True).split('<nav class="site-nav"', 1)[1]
    assert ('href="/mail/held"' in nav.split("</nav>", 1)[0]) is shown
