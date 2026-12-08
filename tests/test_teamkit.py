import json

import pytest

from kit import version
from tools import teamkit


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    (tmp_path / "kit").mkdir()
    (tmp_path / "kit" / "web.py").write_text("PAGE = 1\n")
    (tmp_path / "kit" / "old.py").write_text("OLD = 1\n")
    (tmp_path / "README.md").write_text("Kit\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONTRIB_URL", "https://contrib.example.com")
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "id.access")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "s3cret")
    return tmp_path


def fake_http(replies, seen):
    def http(method, path, body=None):
        seen.append((method, path, body))
        return replies[(method, path)]

    return http


def test_init_records_the_base_when_the_folder_matches_it(workdir, monkeypatch, capsys):
    files = version.manifest(workdir)
    reply = {"base": "b1", "files": files, "lane": "ux", "you": "Ana"}
    monkeypatch.setattr(
        teamkit, "http", fake_http({("GET", "/v1/base"): (200, reply)}, [])
    )
    assert teamkit.main(["init"]) == 0
    state = json.loads((workdir / ".contrib.json").read_text())
    assert state == {"base": "b1", "files": files, "lane": "ux"}
    assert "ux" in capsys.readouterr().out


def test_init_refuses_a_folder_that_differs_from_the_base(workdir, monkeypatch, capsys):
    reply = {
        "base": "b1",
        "files": {"kit/web.py": "0" * 64},
        "lane": "ux",
        "you": "Ana",
    }
    monkeypatch.setattr(
        teamkit, "http", fake_http({("GET", "/v1/base"): (200, reply)}, [])
    )
    assert teamkit.main(["init"]) == 1
    assert not (workdir / ".contrib.json").exists()
    assert "does not match" in capsys.readouterr().out


def ready(workdir):
    state = {"base": "b1", "files": version.manifest(workdir), "lane": "ux"}
    (workdir / ".contrib.json").write_text(json.dumps(state))


def test_changes_lists_edited_new_and_deleted_files(workdir, capsys):
    ready(workdir)
    (workdir / "kit" / "web.py").write_text("PAGE = 2\n")
    (workdir / "kit" / "new.py").write_text("NEW = 1\n")
    (workdir / "kit" / "old.py").unlink()
    assert teamkit.main(["changes"]) == 0
    out = capsys.readouterr().out
    assert "kit/web.py" in out and "kit/new.py" in out and "deleted: kit/old.py" in out
    assert "README.md" not in out


def test_submit_sends_whole_files_against_the_recorded_base(
    workdir, monkeypatch, capsys
):
    ready(workdir)
    (workdir / "kit" / "web.py").write_text("PAGE = 2\n")
    (workdir / "kit" / "old.py").unlink()
    seen = []
    reply = {"id": "20261017120000-abcdef", "state": "received", "reasons": []}
    monkeypatch.setattr(
        teamkit, "http", fake_http({("POST", "/v1/patches"): (201, reply)}, seen)
    )
    assert teamkit.main(["submit", "--title", "Edit", "--description", "why"]) == 0
    ((_, _, body),) = seen
    assert body["base"] == "b1" and body["title"] == "Edit"
    assert sorted(body["files"], key=lambda f: f["path"]) == [
        {"path": "kit/old.py", "deleted": True},
        {"path": "kit/web.py", "content": "PAGE = 2\n"},
    ]
    assert "20261017120000-abcdef" in capsys.readouterr().out


def test_submit_with_nothing_changed_sends_nothing(workdir, monkeypatch, capsys):
    ready(workdir)
    seen = []
    monkeypatch.setattr(teamkit, "http", fake_http({}, seen))
    assert teamkit.main(["submit", "--title", "x"]) == 1 and seen == []


def test_submit_refuses_a_binary_file(workdir, monkeypatch, capsys):
    ready(workdir)
    (workdir / "kit" / "logo.png").write_bytes(b"\x89PNG\x00\xff\xfe")
    monkeypatch.setattr(teamkit, "http", fake_http({}, []))
    assert teamkit.main(["submit", "--title", "x"]) == 1
    assert "kit/logo.png" in capsys.readouterr().out


def test_stale_base_tells_the_teammate_what_to_do(workdir, monkeypatch, capsys):
    ready(workdir)
    (workdir / "kit" / "web.py").write_text("PAGE = 2\n")
    reply = {"error": "that base is out of date", "base": "b2"}
    monkeypatch.setattr(
        teamkit, "http", fake_http({("POST", "/v1/patches"): (409, reply)}, [])
    )
    assert teamkit.main(["submit", "--title", "x"]) == 1
    assert "b2" in capsys.readouterr().out


def test_status_prints_state_and_check_output(workdir, monkeypatch, capsys):
    reply = {
        "id": "20261017120000-abcdef",
        "state": "checks_failed",
        "title": "Edit",
        "who": "Ana",
        "reasons": [],
        "note": "",
        "checks": {
            "tests": {"ok": False, "output": "1 failed"},
            "format": {"ok": True, "output": ""},
        },
    }
    path = "/v1/patches/20261017120000-abcdef"
    monkeypatch.setattr(teamkit, "http", fake_http({("GET", path): (200, reply)}, []))
    assert teamkit.main(["status", "20261017120000-abcdef"]) == 0
    out = capsys.readouterr().out
    assert "checks_failed" in out and "1 failed" in out


def test_missing_settings_are_named(workdir, monkeypatch, capsys):
    monkeypatch.delenv("CF_ACCESS_CLIENT_SECRET")
    assert teamkit.main(["status"]) == 1
    assert "CF_ACCESS_CLIENT_SECRET" in capsys.readouterr().out


def test_secrets_are_never_sent_over_plain_http(monkeypatch):
    monkeypatch.setenv("CONTRIB_URL", "http://contrib.example.com")
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "id")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "secret")
    with pytest.raises(SystemExit, match="https"):
        teamkit.http("GET", "/v1/base")


class _Reply:
    status = 200

    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_a_sign_in_page_instead_of_json_is_a_plain_error(monkeypatch):
    monkeypatch.setenv("CONTRIB_URL", "https://contrib.example.com")
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "id")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "secret")
    monkeypatch.setattr(
        teamkit, "_open", lambda request: _Reply(b"<html>Sign in</html>")
    )
    code, info = teamkit.http("GET", "/v1/base")
    assert code == 200 and "not JSON" in info["error"]


def test_redirects_are_not_followed():
    import urllib.request

    handler = teamkit.NoRedirect()
    request = urllib.request.Request("https://contrib.example.com/v1/base")
    assert (
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://x.example.org/"
        )
        is None
    )
