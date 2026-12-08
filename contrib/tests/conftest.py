import os
import smtplib

import pytest

os.environ["KIT_NO_ENV_FILES"] = "1"


def _smtp_blocked(*args, **kwargs):
    raise RuntimeError("SMTP is blocked in tests")


setattr(smtplib, "SMTP", _smtp_blocked)
setattr(smtplib, "SMTP_SSL", _smtp_blocked)


@pytest.fixture
def src(tmp_path):
    """A tiny stand-in for the kit's source tree."""
    root = tmp_path / "src"
    (root / "kit" / "templates" / "admin").mkdir(parents=True)
    (root / "kit" / "static").mkdir()
    (root / "tests").mkdir()
    (root / "team").mkdir()
    (root / "kit" / "web.py").write_text("PAGE = 1\n")
    (root / "kit" / "auth.py").write_text("USER = None\n")
    (root / "kit" / "static" / "style.css").write_text("body { margin: 0; }\n")
    (root / "kit" / "templates" / "base.html").write_text("<html></html>\n")
    (root / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (root / "README.md").write_text("Kit\n")
    (root / "team" / "CLAUDE.md").write_text("Rules\n")
    (root / "app.env").write_text("SECRET=1\n")
    return root


@pytest.fixture
def root(tmp_path):
    return tmp_path / "data"
