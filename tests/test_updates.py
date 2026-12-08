"""The app's own update and security check (kit.updates). No network: a fake opener
answers for PyPI and OSV.dev."""

import io
import json
import urllib.error
from datetime import timedelta

import pytest

from kit import attention, tracker, updates, web
from tests import admin_account


class FakeWeb:
    """Answers urlopen(request, timeout=...) from canned PyPI/OSV replies."""

    def __init__(self, latest=None, vulns=None, osv_down=False, pypi_down=()):
        self.latest = latest or {}
        self.vulns = vulns or {}
        self.osv_down = osv_down
        self.pypi_down = set(pypi_down)
        self.calls = []

    def __call__(self, request, timeout=None):
        assert timeout == updates.TIMEOUT_SECONDS
        url = request.full_url
        self.calls.append(url)
        if url == updates.OSV_URL:
            if self.osv_down:
                raise urllib.error.URLError("no route to host")
            queries = json.loads(request.data)["queries"]
            results = [
                {"vulns": [{"id": i} for i in self.vulns.get(q["package"]["name"], [])]}
                for q in queries
            ]
            return io.BytesIO(json.dumps({"results": results}).encode())
        name = url.split("/pypi/")[1].split("/")[0]
        if name in self.pypi_down or name not in self.latest:
            raise urllib.error.URLError("timed out")
        return io.BytesIO(json.dumps({"info": {"version": self.latest[name]}}).encode())


@pytest.fixture
def env(tmp_path, monkeypatch):
    req = tmp_path / "requirements.txt"
    req.write_text("# pins\nflask==3.1.3\npypdf==6.21.1\nmissing-pkg==1.0\n")
    monkeypatch.setattr(
        updates,
        "installed",
        lambda: {"flask": "3.1.3", "pypdf": "6.21.1", "jinja2": "3.1.0"},
    )
    return req, tmp_path / "data"


def test_finds_newer_releases_and_advisories_including_indirect_packages(env):
    req, data = env
    fake = FakeWeb(
        latest={"flask": "3.2.0", "pypdf": "6.21.1"}, vulns={"jinja2": ["GHSA-x"]}
    )
    report = updates.check(req, opener=fake)
    by = {p["name"]: p for p in report["packages"]}
    assert by["flask"]["update"] and by["flask"]["latest"] == "3.2.0"
    assert not by["pypdf"]["update"]
    assert by["jinja2"]["advisories"] == ["GHSA-x"] and not by["jinja2"]["direct"]
    assert report["not_installed"] == ["missing-pkg"]
    # Only pinned packages are looked up on PyPI; one batch call to OSV for all.
    assert sum("pypi.org" in c for c in fake.calls) == 2
    assert fake.calls.count(updates.OSV_URL) == 1


def test_one_package_missing_on_pypi_is_unknown_not_a_failure(env):
    req, data = env
    fake = FakeWeb(latest={"flask": "3.1.3"}, pypi_down={"pypdf"})
    report = updates.run(data, req, opener=fake)
    assert report["ok"]
    by = {p["name"]: p for p in report["packages"]}
    assert by["pypdf"]["latest"] is None and not by["pypdf"]["update"]


def test_advisory_database_down_is_saved_as_a_failed_check(env):
    req, data = env
    good = updates.run(data, req, opener=FakeWeb(vulns={"jinja2": ["GHSA-x"]}))
    later = tracker.utcnow() + timedelta(days=1)
    failed = updates.run(data, req, opener=FakeWeb(osv_down=True), now=later)
    assert not failed["ok"] and "advisory database" in failed["error"]
    assert failed["last_good"] == good["checked_at"]
    assert failed["packages"] == good["packages"]  # the last known picture is kept
    assert updates.load(data)["ok"] is False


def test_the_saved_file_is_never_half_written(env):
    req, data = env
    updates.run(data, req, opener=FakeWeb())
    assert not (data / "updates.tmp").exists()
    assert json.loads((data / updates.FILE).read_text())["ok"]


def test_summary_staleness():
    now = tracker.utcnow()
    assert updates.summary(None, now) == {"ran": False, "stale": True}
    fresh = {
        "checked_at": tracker.iso(now - timedelta(days=1)),
        "ok": True,
        "packages": [],
    }
    old = dict(fresh, checked_at=tracker.iso(now - timedelta(days=9)))
    assert not updates.summary(fresh, now)["stale"]
    assert updates.summary(old, now)["stale"]


def _item(settings, now=None):
    return attention.updates_item(settings, now or tracker.utcnow())


def test_attention_item_levels(env, settings):
    req, _ = env
    assert _item(settings) is None  # never ran: nothing to chase yet
    updates.run(settings.data_dir, req, opener=FakeWeb(vulns={"jinja2": ["GHSA-x"]}))
    item = _item(settings)
    assert item.level == "problem" and "jinja2" in item.text and item.admin_only
    updates.run(settings.data_dir, req, opener=FakeWeb(latest={"flask": "9.0"}))
    assert _item(settings).level == "info"
    updates.run(settings.data_dir, req, opener=FakeWeb(osv_down=True))
    assert "failed" in _item(settings).text
    updates.run(settings.data_dir, req, opener=FakeWeb())
    assert _item(settings) is None
    assert "over a week" in _item(settings, tracker.utcnow() + timedelta(days=9)).text


@pytest.fixture
def admin(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, **admin_account.ENV)
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin", data=admin_account.FORM, headers={"CF-Connecting-IP": "203.0.113.11"}
    )
    return s, client


def test_status_page_section_and_check_now(admin, monkeypatch):
    s, client = admin
    html = client.get("/admin/status").get_data(as_text=True)
    assert "Updates and security" in html and "has not run yet" in html
    ran = []
    monkeypatch.setattr(updates, "run", lambda data_dir: ran.append(data_dir))
    reply = client.post("/admin/status/updates")
    assert reply.status_code == 302 and ran == [s.data_dir]
    assert client.post("/admin/status/updates", csrf=False).status_code == 400


def test_non_admins_cannot_run_the_check(make_settings, kit_rules, monkeypatch):
    s = make_settings(
        KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_EDITOR_PASSCODE="team-pass-123"
    )
    client = web.create_app(s, kit_rules).test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.post(
        "/signin",
        data={"passcode": "team-pass-123", "name": "Pat"},
        headers={"CF-Connecting-IP": "203.0.113.12"},
    )
    monkeypatch.setattr(updates, "run", lambda data_dir: pytest.fail("must not run"))
    assert client.post("/admin/status/updates").status_code == 403


@pytest.mark.parametrize(
    "report, code",
    [
        ({"ok": True, "packages": []}, 0),
        (
            {
                "ok": True,
                "packages": [
                    {
                        "name": "x",
                        "installed": "1",
                        "advisories": ["A"],
                        "update": False,
                    }
                ],
            },
            1,
        ),
        ({"ok": False, "error": "offline", "packages": []}, 2),
    ],
)
def test_cli_exit_status(monkeypatch, report, code):
    from tools import check_updates

    monkeypatch.setattr(updates, "run", lambda data_dir: report)
    assert check_updates.main([]) == code


def test_the_real_requirements_file_parses():
    pins = updates.pinned()
    assert "flask" in pins and all(v for v in pins.values())
