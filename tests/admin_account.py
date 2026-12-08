"""A named admin account for tests (gap G5: the shared passcode is only a coordinator).

    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40, **admin_account.ENV)
    client.post("/signin", data=admin_account.FORM)

ENV can be combined with KIT_EDITOR_PASSCODE: the shared passcode keeps working, as a coordinator.
"""

from kit import auth

LOGIN = "test-admin"
PASSCODE = "test-admin-passcode-1"
NAME = "Test Admin"

# Hashed once per test run: scrypt is slow on purpose.
ENV = {"KIT_ACCOUNTS": auth.account_line(LOGIN, NAME, "admin", PASSCODE)}
FORM = {"name": LOGIN, "passcode": PASSCODE}
