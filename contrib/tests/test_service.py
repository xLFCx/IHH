import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from contrib import service, store

PEOPLE = {
    "ana-token": {"name": "Ana", "lane": "design"},
    "lead-token": {"name": "Lead", "lane": "lead"},
}


def by_header(request):
    return request.headers.get("X-Test-Identity")


@pytest.fixture
def site(src, root):
    base = store.publish_base(src, root)
    return service.create_app(root, PEOPLE, by_header).test_client(), base, root


def as_(who="ana-token"):
    return {"X-Test-Identity": who}


def body(base, path="kit/static/style.css", **over):
    data = {
        "base": base,
        "title": "Header",
        "description": "d",
        "files": [{"path": path, "content": "a{}\n"}],
    }
    data.update(over)
    return data


def test_health_is_open_and_everything_else_is_not(site):
    client, _, _ = site
    assert client.get("/v1/healthz").get_json() == {"ok": True}
    for path in ("/v1/base", "/v1/bundle", "/v1/patches"):
        assert client.get(path).status_code == 403, path
        assert client.get(path, headers=as_("stranger")).status_code == 403, path
    assert client.post("/v1/patches", json={}).status_code == 403


def test_base_and_bundle(site):
    client, base, _ = site
    info = client.get("/v1/base", headers=as_()).get_json()
    assert info["base"] == base and info["lane"] == "design" and info["you"] == "Ana"
    assert "kit/web.py" in info["files"]
    bundle = client.get("/v1/bundle", headers=as_())
    assert bundle.status_code == 200 and bundle.headers["X-Base-Id"] == base
    assert bundle.data[:2] == b"\x1f\x8b"


def test_in_lane_submission_is_received(site):
    client, base, root = site
    response = client.post("/v1/patches", json=body(base), headers=as_())
    assert response.status_code == 201
    meta = response.get_json()
    assert (meta["state"], meta["who"], meta["lane"]) == ("received", "Ana", "design")
    assert store.get_patch(root, meta["id"])["title"] == "Header"
    assert (
        client.get(f"/v1/patches/{meta['id']}", headers=as_()).get_json()["id"]
        == meta["id"]
    )
    assert [
        m["id"] for m in client.get("/v1/patches", headers=as_()).get_json()["patches"]
    ] == [meta["id"]]


def test_out_of_lane_submission_waits_for_the_op(site):
    client, base, _ = site
    meta = client.post(
        "/v1/patches", json=body(base, "kit/web.py"), headers=as_()
    ).get_json()
    assert meta["state"] == "needs_op"
    assert meta["reasons"] == ["kit/web.py is outside the design lane"]


def test_unsafe_or_malformed_submission_stores_nothing(site):
    client, base, root = site
    for bad in (body(base, "../x.py"), body(base, title=""), "just text"):
        response = client.post("/v1/patches", json=bad, headers=as_())
        assert response.status_code == 400 and "error" in response.get_json()
    assert (
        client.post(
            "/v1/patches",
            data=b"not json",
            headers=as_(),
            content_type="application/json",
        ).status_code
        == 400
    )
    assert store.list_patches(root) == []


def test_stale_base_is_refused_with_the_current_one(site):
    client, base, root = site
    response = client.post("/v1/patches", json=body("0000"), headers=as_())
    assert response.status_code == 409 and response.get_json()["base"] == base
    assert store.list_patches(root) == []


def test_submissions_are_rate_limited_per_person(site, monkeypatch):
    client, base, _ = site
    monkeypatch.setattr(service, "SUBMISSIONS_PER_HOUR", 1)
    assert client.post("/v1/patches", json=body(base), headers=as_()).status_code == 201
    assert client.post("/v1/patches", json=body(base), headers=as_()).status_code == 429
    again = client.post(
        "/v1/patches", json=body(base, "kit/a.py"), headers=as_("lead-token")
    )
    assert again.status_code == 201


def test_oversize_body_and_unknown_id(site):
    client, base, _ = site
    huge = body(base, description="x" * (2 * 1024 * 1024))
    assert client.post("/v1/patches", json=huge, headers=as_()).status_code == 413
    assert client.get("/v1/patches/../../etc", headers=as_()).status_code == 404
    assert (
        client.get("/v1/patches/20261017120000-abcdef", headers=as_()).status_code
        == 404
    )


def test_no_route_changes_or_removes_anything(site):
    client, base, _ = site
    meta = client.post("/v1/patches", json=body(base), headers=as_()).get_json()
    for method in (client.put, client.delete, client.patch):
        assert method(f"/v1/patches/{meta['id']}", headers=as_()).status_code == 405
    assert client.post("/v1/base", headers=as_()).status_code == 405


def test_nothing_published_yet_is_a_503(src, root):
    client = service.create_app(root, PEOPLE, by_header).test_client()
    assert client.get("/v1/base", headers=as_()).status_code == 503


# --- the real access check, against a key made for the test ---

TEAM, AUD = "team.example.com", "aud-tag-123"


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def token(key, **over):
    claims = {
        "iss": f"https://{TEAM}",
        "aud": [AUD],
        "exp": int(time.time()) + 60,
        "common_name": "ana-token",
    }
    claims.update(over)
    return jwt.encode(claims, key, algorithm="RS256")


class Req:
    def __init__(self, value=None):
        self.headers = {"Cf-Access-Jwt-Assertion": value} if value else {}


def test_valid_access_token_identifies_the_caller(key):
    verify = service.access_verifier(TEAM, AUD, key_for=lambda t: key.public_key())
    assert verify(Req(token(key))) == "ana-token"
    person = token(key, common_name="", email="lead@example.com")
    assert verify(Req(person)) == "lead@example.com"


def test_bad_access_tokens_identify_nobody(key):
    verify = service.access_verifier(TEAM, AUD, key_for=lambda t: key.public_key())
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forged_hs = jwt.encode(
        {
            "iss": f"https://{TEAM}",
            "aud": [AUD],
            "exp": int(time.time()) + 60,
            "common_name": "ana-token",
        },
        "guess" * 8,
        algorithm="HS256",
    )
    bad = [
        None,
        "not-a-token",
        token(key, aud=["someone-else"]),
        token(key, iss="https://evil.example.com"),
        token(key, exp=int(time.time()) - 5),
        token(other),
        forged_hs,
    ]
    assert [verify(Req(value)) for value in bad] == [None] * len(bad)


def test_load_people_rejects_unknown_lanes(tmp_path):
    good = tmp_path / "people.yaml"
    good.write_text("ana-token: {name: Ana, lane: design}\n")
    assert service.load_people(good) == {"ana-token": {"name": "Ana", "lane": "design"}}
    bad = tmp_path / "bad.yaml"
    bad.write_text("x: {name: X, lane: wizard}\n")
    with pytest.raises(SystemExit, match="wizard"):
        service.load_people(bad)


def test_a_teammate_sees_only_their_own_submissions(site):
    client, base, root = site
    mine = client.post("/v1/patches", headers=as_(), json=body(base)).get_json()["id"]
    theirs = store.create_patch(
        root, "Uma", "ux", base, "Other", "private notes", [], "received", []
    )["id"]
    listed = client.get("/v1/patches", headers=as_()).get_json()["patches"]
    assert [m["id"] for m in listed] == [mine]
    assert client.get(f"/v1/patches/{theirs}", headers=as_()).status_code == 404
    assert client.get(f"/v1/patches/{mine}", headers=as_()).status_code == 200


def test_the_lead_sees_every_submission(site):
    client, base, root = site
    client.post("/v1/patches", headers=as_(), json=body(base))
    store.create_patch(root, "Uma", "ux", base, "Other", "d", [], "received", [])
    listed = client.get("/v1/patches", headers=as_("lead-token")).get_json()["patches"]
    assert len(listed) == 2


def test_a_teammate_rewriting_an_existing_test_is_held_for_the_op(site):
    client, base, _ = site
    sent = client.post(
        "/v1/patches", headers=as_(), json=body(base, "tests/test_ok.py")
    )
    assert sent.status_code == 201 and sent.get_json()["state"] == "needs_op"
