import pytest

from kit import db, pipeline, web
from kit import auth as auth_mod

PASS = "open-sesame-123"


@pytest.fixture
def site(make_settings, kit_rules, sample):
    s = make_settings(KIT_PUBLIC="1", KIT_EDITOR_PASSCODE=PASS, KIT_SECRET_KEY="k" * 40)
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(conn, s, sample("01-clean-orange"), "a.pdf", "upload")
    pipeline.process(conn, s, kit_rules, rid)
    client = web.create_app(s, kit_rules).test_client()
    # Public mode marks the session cookie Secure, so the test client must use https.
    client.environ_base["wsgi.url_scheme"] = "https"
    yield client, rid, conn
    conn.close()


def signin(client, passcode=PASS, name="Dana", ip="203.0.113.5"):
    return client.post(
        "/signin",
        data={"passcode": passcode, "name": name},
        headers={"CF-Connecting-IP": ip},
    )


def stage(conn, rid):
    return conn.execute("SELECT stage FROM referral WHERE id = ?", (rid,)).fetchone()[0]


def test_anonymous_visitor_sees_no_referral_data(site, kit_rules):
    client, rid, conn = site
    name = pipeline.list_views(conn, kit_rules)[0]["patient_name"]
    assert name  # a positive control: the sample really has a patient name
    # Real packets are patient information: every page that shows one needs sign-in.
    for path in (
        "/referrals",
        "/board",
        "/intake",
        f"/referrals/{rid}",
        f"/referrals/{rid}/page/1",
        f"/referrals/{rid}/pdf",
        f"/referrals/{rid}/prompts/missing-items-request",
    ):
        reply = client.get(path)
        assert reply.status_code == 403, path
        body = reply.get_data()
        assert b"%PDF" not in body, path
        assert name.encode() not in body, path
    gated = client.get("/referrals").get_data(as_text=True)
    assert "Sign in to see referrals" in gated
    assert 'action="/signin"' in gated  # the form posts to sign-in, not to this page
    assert client.get("/").headers["Location"].endswith("/signin")


def test_only_signin_and_status_stay_public(site):
    client, _, _ = site
    for path in ("/signin", "/healthz", "/version", "/robots.txt"):
        assert client.get(path).status_code == 200, path
    html = client.get("/signin").get_data(as_text=True)
    nav = html.split('<nav class="site-nav"', 1)[1].split("</nav>", 1)[0]
    for href in ("/referrals", "/board", "/guide", "/prompts", "/shift-note"):
        assert f'href="{href}"' not in nav, href
    assert 'class="brand" href="/signin"' in html


def test_guide_prompts_and_shift_note_need_sign_in(site):
    client, _, _ = site
    for path in (
        "/guide",
        "/prompts",
        "/shift-note",
        "/shift-note?client=rosa&sample=1",
    ):
        page = client.get(path)
        assert page.status_code == 403, path
        assert 'action="/signin"' in page.get_data(as_text=True), path
    for path in ("/shift-note/draft", "/shift-note/mistakes", "/shift-note/finish"):
        assert client.post(path, data={"client": "rosa"}).status_code == 403, path


def test_signed_in_editor_can_read_referrals(site):
    client, rid, _ = site
    assert signin(client).status_code == 302
    for path in (
        "/referrals",
        "/board",
        f"/referrals/{rid}",
        f"/referrals/{rid}/page/1",
    ):
        assert client.get(path).status_code == 200, path
    assert client.get(f"/referrals/{rid}/pdf").data.startswith(b"%PDF")
    assert client.get("/").headers["Location"].endswith("/referrals")


def test_anonymous_visitor_cannot_change_or_see_private_pages(site):
    client, rid, conn = site
    move = client.post(f"/referrals/{rid}/stage", data={"stage": "clinical_review"})
    assert move.status_code == 403 and b"Sign in to do that" in move.data
    assert stage(conn, rid) == "extracted"
    assert client.post(f"/referrals/{rid}/retry").status_code == 403
    assert client.get("/upload").status_code == 403
    assert client.post("/upload", data={}).status_code == 403
    assert client.get("/intake").status_code == 403


def test_stranger_with_no_cookie_and_no_token_is_refused(site):
    client, rid, conn = site
    response = client.post(
        f"/referrals/{rid}/stage", data={"stage": "declined"}, csrf=False
    )
    assert response.status_code == 400 and stage(conn, rid) == "extracted"


def test_editor_signs_in_changes_a_stage_and_is_recorded_by_name(site):
    client, rid, conn = site
    assert signin(client, "wrong").status_code == 403
    assert signin(client).status_code == 302
    assert client.get("/upload").status_code == 200
    move = client.post(f"/referrals/{rid}/stage", data={"stage": "clinical_review"})
    assert move.status_code == 302 and stage(conn, rid) == "clinical_review"
    actor = conn.execute(
        "SELECT actor FROM stage_event ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert actor == "Dana"
    assert client.post("/signout").status_code == 302
    assert (
        client.post(f"/referrals/{rid}/stage", data={"stage": "accepted"}).status_code
        == 403
    )


def test_sign_in_is_off_when_no_passcode_is_configured(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    assert b"Editing is turned off" in client.get("/signin").data
    assert signin(client, "").status_code == 403
    assert client.get("/upload").status_code == 403


def test_repeated_wrong_passcodes_lock_that_address_only(site):
    client, _, _ = site
    for _ in range(auth_mod.SIGNIN_TRIES):
        assert signin(client, "wrong").status_code == 403
    locked = signin(client)
    assert locked.status_code == 429 and b"Too many attempts" in locked.data
    assert signin(client, ip="198.51.100.7").status_code == 302


def test_private_mode_has_no_sign_in_and_everyone_edits(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    html = client.get("/upload").get_data(as_text=True)
    assert "Sign in" not in html and "<form" in html


def test_uploads_are_limited_per_address(settings, kit_rules, sample, monkeypatch):
    import io

    monkeypatch.setattr(web, "UPLOADS_PER_HOUR", 1)
    client = web.create_app(settings, kit_rules).test_client()

    def send(slug):
        return client.post(
            "/upload",
            data={"packet": (io.BytesIO(sample(slug)), f"{slug}.pdf")},
            content_type="multipart/form-data",
        )

    assert send("01-clean-orange").status_code == 302
    second = send("07-out-of-county")
    assert second.status_code == 429 and b"Too many uploads" in second.data


def test_one_ipv6_network_shares_a_lockout(site):
    client, _, _ = site
    for n in range(auth_mod.SIGNIN_TRIES):
        assert signin(client, "wrong", ip=f"2001:db8:1:2::{n + 1:x}").status_code == 403
    assert signin(client, ip="2001:db8:1:2:aaaa::9").status_code == 429
    assert signin(client, ip="2001:db8:1:3::1").status_code == 302


def test_many_wrong_passcodes_from_everywhere_pause_sign_in(site, monkeypatch):
    client, _, _ = site
    monkeypatch.setattr(auth_mod, "SIGNIN_GLOBAL_FAILURES", 3)
    for n in range(3):
        assert signin(client, "wrong", ip=f"198.51.100.{n + 1}").status_code == 403
    paused = signin(client, ip="203.0.113.77")
    assert paused.status_code == 429 and b"Too many attempts" in paused.data


def test_sender_address_is_shown_to_editors_only(make_settings, kit_rules, sample):
    s = make_settings(KIT_PUBLIC="1", KIT_EDITOR_PASSCODE=PASS, KIT_SECRET_KEY="k" * 40)
    conn = db.connect(s.db_path)
    rid, _ = pipeline.ingest_pdf(
        conn,
        s,
        sample("01-clean-orange"),
        "a.pdf",
        "email",
        "nurse@hospital.example.com",
    )
    pipeline.process(conn, s, kit_rules, rid)
    conn.close()
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    assert b"nurse@hospital.example.com" not in client.get(f"/referrals/{rid}").data
    assert signin(client).status_code == 302
    assert b"nurse@hospital.example.com" in client.get(f"/referrals/{rid}").data


def test_intake_page_says_what_is_really_checked(make_settings, kit_rules):
    s = make_settings(INTAKE_IMAP_HOST="mail.example.com")
    page = web.create_app(s, kit_rules).test_client().get("/intake").data
    assert b"signed the message (DKIM)" in page and b"Mail approvals" in page


GATED_PREFIXES = (
    "/referrals",
    "/board",
    "/intake",
    "/upload",
    "/admin",
    "/mail",  # G6 held mail for coordinators (root-40)
    "/house-rules",  # staff page (root-ce); sign-in only by choice
)


def _sample_url(rule, rid):
    """A concrete URL for a url_map rule: ints become the real referral id."""
    values = {}
    for name in rule.arguments:
        converter = rule._converters[name].__class__.__name__
        values[name] = (
            rid if converter in ("IntegerConverter", "NumberConverter") else "x"
        )
        if name == "number":
            values[name] = 1
    return rule.build(values)[1]


def test_every_route_under_a_gated_prefix_refuses_a_signed_out_visitor(site):
    """A sweep, so a route added later under these prefixes fails here instead of leaking."""
    client, rid, _ = site
    # A real CSRF token, so a POST reaches the sign-in check rather than the CSRF check.
    client.get("/signin")
    with client.session_transaction() as sess:
        token = sess["csrf"]
    app = client.application
    checked = 0
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith(GATED_PREFIXES):
            continue
        url = _sample_url(rule, rid)
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            data = {"csrf_token": token} if method == "POST" else None
            reply = client.open(url, method=method, data=data)
            where = reply.headers.get("Location", "")
            assert reply.status_code == 403 or (
                reply.status_code in (301, 302, 303) and where.endswith("/signin")
            ), f"{method} {url} -> {reply.status_code}"
            assert b"%PDF" not in reply.get_data(), f"{method} {url}"
            checked += 1
    assert checked >= 12  # a positive control: the sweep really walked the routes
