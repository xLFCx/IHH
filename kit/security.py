"""Protections every page gets: CSRF, response headers, plain error pages."""

import hmac
import secrets

from flask import redirect, render_template, request, session, url_for

from kit import appctx

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;"
    " object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def client_ip() -> str:
    """The visitor's address. Behind Cloudflare the socket peer is the proxy, so in
    public mode the address comes from Cloudflare's header. The origin must only be
    reachable through Cloudflare for that header to be trustworthy."""
    if appctx.settings().public:
        return request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"
    return request.remote_addr or "?"


def _csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def init_app(app, settings) -> None:
    # Without a fixed key each worker would sign cookies differently. kit.wsgi
    # refuses to start in public mode unless one is set.
    app.secret_key = settings.secret_key or secrets.token_hex(32)
    app.config.update(
        SESSION_COOKIE_NAME="kit",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.public,
    )
    app.jinja_env.globals["csrf_token"] = _csrf_token

    def message(heading: str, text: str, status: int):
        page = render_template(
            "message.html", heading=heading, message=text, back=url_for("referrals")
        )
        return page, status

    @app.before_request
    def check_csrf():
        if request.method in SAFE_METHODS:
            return None
        want = session.get("csrf", "")
        # No session, no need to read the body: a stranger's large upload is
        # refused before it is parsed.
        sent = request.form.get("csrf_token", "") if want else ""
        if not want or not hmac.compare_digest(sent.encode(), want.encode()):
            return message(
                "That form expired", "Go back, reload the page and try again.", 400
            )
        return None

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        # Every response, not only pages: an SVG opened directly is a document too.
        response.headers["Content-Security-Policy"] = CSP
        if settings.public:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.get("/robots.txt")
    def robots():
        return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain"}

    @app.get("/favicon.ico")
    def favicon():
        return redirect(url_for("static", filename="favicon.svg"))

    @app.errorhandler(500)
    def server_error(_exc):
        return message(
            "Something went wrong", "The problem has been logged. Try again.", 500
        )
