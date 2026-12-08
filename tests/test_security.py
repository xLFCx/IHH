import pytest

from kit import pipeline, web

PAGES = ("/referrals", "/board", "/intake", "/upload")


@pytest.fixture
def app(settings, kit_rules):
    return web.create_app(settings, kit_rules)


@pytest.fixture
def client(app):
    return app.test_client()


def test_post_without_a_token_is_refused_plainly(client):
    response = client.post("/upload", data={}, csrf=False)
    assert response.status_code == 400 and b"form expired" in response.data


def test_post_with_a_wrong_token_is_refused(client):
    client.get("/upload")
    response = client.post("/upload", data={"csrf_token": "guess"}, csrf=False)
    assert response.status_code == 400


def test_forms_carry_the_token(client):
    assert b'name="csrf_token"' in client.get("/upload").data


def test_html_pages_carry_the_security_headers(client):
    for path in PAGES:
        headers = client.get(path).headers
        csp = headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp, path
        assert "frame-ancestors 'none'" in csp, path
        assert headers["X-Content-Type-Options"] == "nosniff", path
        assert headers["X-Frame-Options"] == "DENY", path
        assert headers["Referrer-Policy"] == "same-origin", path
        assert "noindex" in headers["X-Robots-Tag"], path


def test_pages_have_no_inline_script_or_handlers(client):
    for path in PAGES:
        html = client.get(path).get_data(as_text=True)
        assert "onsubmit=" not in html and "onclick=" not in html, path
        assert "<script>" not in html and "style=" not in html, path


def test_upload_form_still_shows_the_wait_notice_hook(client):
    html = client.get("/upload").get_data(as_text=True)
    assert 'data-wait="wait"' in html and 'id="wait"' in html
    assert "/static/app.js" in html


def test_robots_and_favicon(client):
    robots = client.get("/robots.txt")
    assert robots.status_code == 200 and b"Disallow: /" in robots.data
    assert client.get("/favicon.ico").status_code in (301, 302)
    assert client.get("/static/favicon.svg").status_code == 200


def test_transport_hardening_only_in_public_mode(make_settings, kit_rules):
    private = web.create_app(make_settings(), kit_rules)
    assert private.config["SESSION_COOKIE_SECURE"] is False
    assert (
        "Strict-Transport-Security" not in private.test_client().get("/board").headers
    )
    public = web.create_app(
        make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40), kit_rules
    )
    assert public.config["SESSION_COOKIE_SECURE"] is True
    assert public.config["SESSION_COOKIE_SAMESITE"] == "Lax"
    assert (
        "max-age"
        in public.test_client().get("/board").headers["Strict-Transport-Security"]
    )


def test_unexpected_error_is_a_plain_page_without_details(app, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(pipeline, "list_views", boom)
    response = app.test_client().get("/referrals")
    assert response.status_code == 500
    assert b"Something went wrong" in response.data
    assert b"secret detail" not in response.data


def test_static_files_carry_the_content_policy_too(client):
    # An SVG opened directly is a document: without a policy its script would run.
    headers = client.get("/static/favicon.svg").headers
    assert "script-src 'self'" in headers["Content-Security-Policy"]


def test_a_strangers_upload_is_refused_before_its_body_is_read(client, monkeypatch):
    from werkzeug.wrappers import Request

    def never(self):
        raise AssertionError("the body was parsed for a visitor with no session")

    monkeypatch.setattr(Request, "_load_form_data", never)
    response = client.post("/upload", data={"x": "y"}, csrf=False)
    assert response.status_code == 400 and b"form expired" in response.data
