"""The contribution endpoints. They hand out source and take in inert submissions.

Nothing here applies, runs, deploys or deletes anything."""

import json
import jwt
import yaml
from flask import Flask, g, request, send_file
from flask.testing import FlaskClient

from contrib import store, validate

SUBMISSIONS_PER_HOUR = 20


def access_verifier(team_domain: str, audience: str, key_for=None):
    """Accept only a token Cloudflare Access signed for this application."""
    if key_for is None:
        jwks = jwt.PyJWKClient(f"https://{team_domain}/cdn-cgi/access/certs")

        def key_for(token):
            return jwks.get_signing_key_from_jwt(token).key

    def verify(request) -> str | None:
        token = request.headers.get("Cf-Access-Jwt-Assertion")
        if not token:
            return None
        try:
            claims = jwt.decode(
                token,
                key_for(token),
                algorithms=["RS256"],
                audience=audience,
                issuer=f"https://{team_domain}",
                options={"require": ["exp", "aud", "iss"]},
            )
        except Exception:
            return None
        return claims.get("common_name") or claims.get("email") or None

    return verify


def load_people(path) -> dict:
    data = yaml.safe_load(open(path, encoding="utf-8").read()) or {}
    people = {}
    for identity, person in data.items():
        lane = (person or {}).get("lane")
        if lane not in validate.LANES:
            raise SystemExit(f"people file: {identity}: unknown lane {lane!r}")
        people[str(identity)] = {
            "name": str(person.get("name") or identity),
            "lane": lane,
        }
    return people


def create_app(root, people: dict, verifier) -> Flask:
    app = Flask(__name__)
    app.test_client_class = FlaskClient
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

    @app.before_request
    def identify():
        if request.path == "/v1/healthz":
            return None
        identity = verifier(request)
        person = people.get(identity) if identity else None
        if person is None:
            return {"error": "not authorised"}, 403
        g.person = person
        return None

    def base_or_503():
        base = store.current_base(root)
        if base is None:
            return None, ({"error": "no base has been published yet"}, 503)
        return base, None

    @app.get("/v1/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/v1/base")
    def base_info():
        base, problem = base_or_503()
        if problem:
            return problem
        manifest = (store.base_dir(root, base) / "manifest.json").read_text()
        return {
            "base": base,
            "files": yaml.safe_load(manifest),
            "you": g.person["name"],
            "lane": g.person["lane"],
        }

    @app.get("/v1/bundle")
    def bundle():
        base, problem = base_or_503()
        if problem:
            return problem
        response = send_file(
            store.base_dir(root, base) / "bundle.tar.gz",
            mimetype="application/gzip",
            as_attachment=True,
            download_name=f"referral-kit-{base}.tar.gz",
        )
        response.headers["X-Base-Id"] = base
        return response

    @app.post("/v1/patches")
    def submit():
        base, problem = base_or_503()
        if problem:
            return problem
        try:
            manifest = store.base_dir(root, base) / "manifest.json"
            clean, reasons = validate.check(
                request.get_json(silent=True),
                g.person["lane"],
                frozenset(json.loads(manifest.read_text())),
            )
        except validate.Invalid as exc:
            return {"error": str(exc)}, 400
        if clean["base"] != base:
            return {"error": "that base is out of date", "base": base}, 409
        if store.recent_count(root, g.person["name"], 3600) >= SUBMISSIONS_PER_HOUR:
            return {"error": "too many submissions this hour"}, 429
        meta = store.create_patch(
            root,
            g.person["name"],
            g.person["lane"],
            base,
            clean["title"],
            clean["description"],
            clean["files"],
            "needs_op" if reasons else "received",
            reasons,
        )
        return meta, 201

    def visible(meta) -> bool:
        """Your own submissions. The lead sees all of them."""
        return g.person["lane"] == "lead" or meta["who"] == g.person["name"]

    @app.get("/v1/patches")
    def patches():
        mine = [meta for meta in store.list_patches(root) if visible(meta)]
        return {"patches": mine[:100]}

    @app.get("/v1/patches/<pid>")
    def patch(pid):
        meta = store.get_patch(root, pid)
        if not meta or not visible(meta):
            return {"error": "no such submission"}, 404
        return meta

    @app.errorhandler(413)
    def too_large(_exc):
        return {"error": "the request is too large"}, 413

    return app
