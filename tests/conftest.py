import os
import smtplib

import pytest

os.environ["KIT_NO_ENV_FILES"] = "1"


def _smtp_blocked(*args, **kwargs):
    raise RuntimeError("SMTP is blocked in tests")


setattr(smtplib, "SMTP", _smtp_blocked)
setattr(smtplib, "SMTP_SSL", _smtp_blocked)

from kit import config  # noqa: E402


@pytest.fixture(autouse=True)
def no_ocr_unless_asked(monkeypatch):
    """Tests must not depend on whether this host has ocrmypdf; test_ocr opts in."""
    from kit import ocr

    monkeypatch.setattr(ocr, "BINARY", None)


@pytest.fixture
def make_settings(tmp_path):
    def build(**env):
        base = {
            "KIT_DATA_DIR": str(tmp_path / "data"),
            "KIT_RULES_DIR": str(config.ROOT / "rules"),
            "KIT_FIXTURES_DIR": str(config.ROOT / "fixtures"),
        }
        base.update(env)
        return config.load_settings(base)

    return build


@pytest.fixture
def settings(make_settings):
    return make_settings()


@pytest.fixture
def conn(settings):
    from kit import db

    connection = db.connect(settings.db_path)
    yield connection
    connection.close()


@pytest.fixture(scope="session")
def kit_rules():
    from kit import rules

    return rules.load_rules(config.ROOT / "rules")


@pytest.fixture(scope="session")
def sample():
    def read(slug):
        return (config.ROOT / "samples" / f"{slug}.pdf").read_bytes()

    return read


from flask import Flask  # noqa: E402
from flask.testing import FlaskClient  # noqa: E402


class CsrfClient(FlaskClient):
    """Posts carry a valid CSRF token unless a test asks otherwise (csrf=False)."""

    def post(self, *args, csrf=True, **kwargs):
        if csrf:
            with self.session_transaction() as sess:
                token = sess.setdefault("csrf", "test-token")
            data = dict(kwargs.get("data") or {})
            data.setdefault("csrf_token", token)
            kwargs["data"] = data
        return super().post(*args, **kwargs)


Flask.test_client_class = CsrfClient
