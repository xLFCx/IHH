import smtplib

import pytest


def test_smtp_is_blocked_for_the_whole_suite():
    with pytest.raises(RuntimeError, match="blocked"):
        smtplib.SMTP("localhost")
    with pytest.raises(RuntimeError, match="blocked"):
        smtplib.SMTP_SSL("localhost")
