import shutil

from kit import config, run


def test_bad_rule_file_stops_startup_and_names_the_file(
    make_settings, tmp_path, monkeypatch, capsys
):
    rules_dir = tmp_path / "rules"
    shutil.copytree(config.ROOT / "rules", rules_dir)
    (rules_dir / "criteria_gaps.yaml").write_text("")
    broken = make_settings(KIT_RULES_DIR=str(rules_dir))
    monkeypatch.setattr(config, "load_settings", lambda: broken)
    assert run.main() == 2
    assert "criteria_gaps.yaml" in capsys.readouterr().err


def test_bad_env_file_permissions_stop_startup(monkeypatch, capsys):
    def refuse():
        raise config.ConfigError("app.env is readable by others: chmod 600 app.env")

    monkeypatch.setattr(config, "load_settings", refuse)
    assert run.main() == 2
    assert "chmod 600 app.env" in capsys.readouterr().err


def test_startup_rechecks_referrals_against_the_current_rules(settings, monkeypatch):
    seen = []

    class FakeApp:
        def run(self, **kwargs):
            seen.append("run")

    monkeypatch.setattr(config, "load_settings", lambda: settings)
    monkeypatch.setattr(run.web, "create_app", lambda s, r: FakeApp())
    monkeypatch.setattr(
        run.pipeline, "recheck_all", lambda conn, rules: seen.append("recheck") or []
    )
    assert run.main() == 0
    assert seen == ["recheck", "run"]
