import pytest

from kit import config, version, wsgi


def test_build_returns_the_app_and_serves_health_and_version(settings, monkeypatch):
    monkeypatch.setattr(config, "load_settings", lambda: settings)
    client = wsgi.build().test_client()
    assert client.get("/healthz").data == b"ok"
    assert client.get("/version").get_json() == {
        "version": version.tree_id(config.ROOT)
    }


def test_public_mode_needs_a_fixed_secret_key(make_settings, monkeypatch):
    weak = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="short")
    monkeypatch.setattr(config, "load_settings", lambda: weak)
    with pytest.raises(SystemExit, match="KIT_SECRET_KEY"):
        wsgi.build()


def test_health_and_version_need_no_sign_in(make_settings, monkeypatch):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    monkeypatch.setattr(config, "load_settings", lambda: s)
    client = wsgi.build().test_client()
    assert client.get("/healthz").status_code == 200
    assert client.get("/version").status_code == 200


def test_bad_rule_file_stops_the_build(make_settings, monkeypatch, tmp_path):
    import shutil

    rules_dir = tmp_path / "rules"
    shutil.copytree(config.ROOT / "rules", rules_dir)
    (rules_dir / "stages.yaml").write_text("")
    broken = make_settings(KIT_RULES_DIR=str(rules_dir))
    monkeypatch.setattr(config, "load_settings", lambda: broken)
    with pytest.raises(SystemExit, match="stages.yaml"):
        wsgi.build()


def test_public_mode_refuses_a_short_editor_passcode(make_settings, monkeypatch):
    weak = make_settings(
        KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, KIT_EDITOR_PASSCODE="hunter2"
    )
    monkeypatch.setattr(config, "load_settings", lambda: weak)
    with pytest.raises(SystemExit, match="KIT_EDITOR_PASSCODE"):
        wsgi.build()


def test_workers_take_turns_at_the_startup_recheck(settings, monkeypatch):
    import fcntl

    seen = []
    real = fcntl.flock
    monkeypatch.setattr(
        wsgi.fcntl, "flock", lambda f, op: seen.append(op) or real(f, op)
    )
    monkeypatch.setattr(config, "load_settings", lambda: settings)
    wsgi.build()
    assert seen and seen[0] == fcntl.LOCK_EX
    assert (settings.data_dir / "recheck.lock").exists()
