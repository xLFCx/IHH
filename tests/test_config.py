import pytest

from kit import config


def test_defaults_are_safe():
    s = config.load_settings({})
    assert s.extract_mode == "fixtures"
    assert s.extract_model == "claude-opus-5-5"
    assert s.api_key == ""
    assert s.email_enabled is False
    assert s.host == "127.0.0.1" and s.port == 8787
    assert s.max_pdf_bytes == 25 * 1024 * 1024 and s.max_pdf_pages == 200
    assert s.db_path == s.data_dir / "kit.db"


def test_email_intake_folders_default_to_the_mail_servers_names():
    s = config.load_settings({"INTAKE_IMAP_HOST": "mail.example.com"})
    assert s.email_enabled is True
    assert (s.processed_folder, s.rejected_folder, s.held_folder) == (
        "INBOX.Processed",
        "INBOX.Rejected",
        "INBOX.Held",
    )


def test_env_files_are_ignored_under_tests(tmp_path, monkeypatch):
    (tmp_path / "app.env").write_text("ANTHROPIC_API_KEY=sk-from-file\n")
    (tmp_path / "intake.env").write_text("INTAKE_IMAP_HOST=mail.example.com\n")
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    s = config.load_settings()
    assert s.api_key == "" and s.email_enabled is False


def test_env_files_are_read_outside_tests(tmp_path, monkeypatch):
    (tmp_path / "app.env").write_text('# comment\nKIT_TITLE="Demo Title"\n')
    (tmp_path / "app.env").chmod(0o600)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("KIT_NO_ENV_FILES")
    assert config.load_settings().title == "Demo Title"


def test_relative_directories_are_anchored_to_the_kit_root():
    s = config.load_settings({"KIT_DATA_DIR": "elsewhere/data"})
    assert s.data_dir == config.ROOT / "elsewhere" / "data"
    assert s.pdf_dir.is_absolute()


def test_env_file_readable_by_others_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "app.env"
    path.write_text("KIT_TITLE=x\n")
    path.chmod(0o644)
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.delenv("KIT_NO_ENV_FILES")
    with pytest.raises(config.ConfigError, match="chmod 600 app.env"):
        config.load_settings()


def test_public_settings_default_to_off():
    s = config.load_settings({})
    assert s.public is False and s.secret_key == "" and s.editor_passcode == ""
    assert s.daily_live_limit == 50


def test_public_settings_are_read():
    s = config.load_settings(
        {
            "KIT_PUBLIC": "1",
            "KIT_SECRET_KEY": "x" * 40,
            "KIT_EDITOR_PASSCODE": "pass",
            "KIT_DAILY_LIVE_LIMIT": "7",
        }
    )
    assert s.public is True and s.secret_key == "x" * 40
    assert s.editor_passcode == "pass" and s.daily_live_limit == 7


@pytest.mark.parametrize("value", ["true", "yes", "on", "2", " 1x"])
def test_a_mistyped_public_switch_stops_the_start(value):
    with pytest.raises(config.ConfigError, match="KIT_PUBLIC"):
        config.load_settings({"KIT_PUBLIC": value})


@pytest.mark.parametrize("value,public", [("", False), ("0", False), ("1", True)])
def test_public_switch_accepts_only_empty_zero_or_one(value, public):
    assert config.load_settings({"KIT_PUBLIC": value}).public is public
