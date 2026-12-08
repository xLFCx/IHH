"""The pitch decks and their videos under /admin/deck: admins only, never cached."""

import pytest

from contrib import store
from kit import auth, config, deck, version, web

ASSETS_PRESENT = deck.DECK_FILE.exists()

PEOPLE = {
    "coord": ("Casey Coordinator", "coordinator", "coord-pass-1234"),
    "nurse": ("Lee LVN", "lvn", "nurse-pass-1234"),
    "boss": ("Ari Admin", "admin", "admin-pass-1234"),
}

PDF = (b"%PDF-", 0)
MP4 = (b"ftyp", 4)
# url, file, mimetype, magic bytes and where they sit in the file
ROUTES = [
    ("/admin/deck", deck.DECK_FILE, "application/pdf", PDF),
    ("/admin/deck/video", deck.VIDEO_FILE, "video/mp4", MP4),
    ("/admin/deck/short", deck.SHORT_DECK_FILE, "application/pdf", PDF),
    ("/admin/deck/short/video", deck.SHORT_VIDEO_FILE, "video/mp4", MP4),
]
URLS = [r[0] for r in ROUTES]


@pytest.fixture
def site(make_settings, kit_rules):
    accounts = ",".join(
        auth.account_line(login, name, role, pw)
        for login, (name, role, pw) in PEOPLE.items()
    )
    s = make_settings(
        KIT_PUBLIC="1",
        KIT_EDITOR_PASSCODE="open-sesame-123",
        KIT_SECRET_KEY="k" * 40,
        KIT_ACCOUNTS=accounts,
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    return client


def signin(client, login):
    reply = client.post(
        "/signin",
        data={"name": login, "passcode": PEOPLE[login][2]},
        headers={"CF-Connecting-IP": "203.0.113.9"},
    )
    assert reply.status_code == 302


@pytest.mark.skipif(
    not ASSETS_PRESENT,
    reason="the presentation files (kit/assets/) are not published in this repository",
)
@pytest.mark.parametrize("url, path, mimetype, magic", ROUTES)
def test_each_file_is_what_its_route_says(url, path, mimetype, magic):
    sig, at = magic
    assert path.read_bytes()[at : at + len(sig)] == sig


@pytest.mark.skipif(
    not ASSETS_PRESENT,
    reason="the presentation files (kit/assets/) are not published in this repository",
)
@pytest.mark.parametrize("url, path, mimetype, magic", ROUTES)
def test_an_admin_gets_it_inline_uncached_and_can_seek(
    site, url, path, mimetype, magic
):
    signin(site, "boss")
    reply = site.get(url)
    assert reply.status_code == 200
    assert reply.mimetype == mimetype
    assert "attachment" not in reply.headers.get("Content-Disposition", "")
    assert reply.headers["Cache-Control"] == "private, no-store"
    part = site.get(url, headers={"Range": "bytes=0-99"})
    assert part.status_code == 206
    assert len(part.get_data()) == 100


@pytest.mark.parametrize("url", URLS)
@pytest.mark.parametrize("login", ["coord", "nurse"])
def test_other_roles_are_refused(site, login, url):
    signin(site, login)
    reply = site.get(url)
    assert reply.status_code == 403
    assert b"%PDF" not in reply.get_data() and b"ftyp" not in reply.get_data()


@pytest.mark.parametrize("url", URLS)
def test_a_signed_out_visitor_gets_nothing(site, url):
    reply = site.get(url)
    where = reply.headers.get("Location", "")
    assert reply.status_code == 403 or where.endswith("/signin")
    assert b"%PDF" not in reply.get_data() and b"ftyp" not in reply.get_data()


def test_the_admin_page_links_to_every_deck_file(site):
    signin(site, "boss")
    page = site.get("/admin/").get_data()
    for url in URLS:
        assert f'href="{url}"'.encode() in page
    assert b'href="/admin/notify/guide"' in page  # the staff notifications guide


@pytest.mark.skipif(
    not ASSETS_PRESENT,
    reason="the presentation files (kit/assets/) are not published in this repository",
)
def test_the_deck_files_ship_but_never_reach_a_teammate_bundle():
    shipped = version.manifest(config.ROOT)
    for _, path, _, _ in ROUTES:
        assert path.relative_to(config.ROOT).as_posix() in shipped
    bundled = store.bundle_manifest(config.ROOT)
    assert [n for n in bundled if n.startswith("kit/assets/")] == []
    # A positive control: the filter removed only the assets.
    assert "kit/deck.py" in bundled
