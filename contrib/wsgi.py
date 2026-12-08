"""gunicorn "contrib.wsgi:build()" on the contribution host."""

import os
from pathlib import Path

from contrib import service


def build():
    names = ("CONTRIB_ROOT", "CONTRIB_PEOPLE", "ACCESS_TEAM_DOMAIN", "ACCESS_AUD")
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        # No setting, no service: there is no mode that runs without the access check.
        raise SystemExit("Cannot start: set " + ", ".join(missing))
    env = os.environ
    return service.create_app(
        Path(env["CONTRIB_ROOT"]),
        service.load_people(env["CONTRIB_PEOPLE"]),
        service.access_verifier(env["ACCESS_TEAM_DOMAIN"], env["ACCESS_AUD"]),
    )
