"""Health checks and IT alerts, run on a schedule (see README, "IT alerts").

venv/bin/python -m tools.watchdog --env-file /path/to/app.env          # once
venv/bin/python -m tools.watchdog --env-file /path/to/app.env --loop 300

--env-file loads the same settings file the app's services use (a cron job does not
get it otherwise), so the watchdog can reach the database and the notification
channels. Exit status of a single run: 0 the pass ran (failures go out as alerts and
as a failing heartbeat), 2 the watchdog itself could not run. With
--exit-nonzero-on-failure a run that found a failing check exits 1 instead of 0, for
cron or monitors that alert on the exit status; leave it off under a systemd timer,
or every failing run leaves the unit "failed" on top of the alert.
"""

import argparse
import os
import sys
import time
from pathlib import Path

from kit import config, db, watchdog


def once(nonzero_on_failure: bool = False) -> int:
    settings = config.load_settings()
    conn = db.connect(settings.db_path)
    try:
        result = watchdog.run(conn, settings, dict(os.environ))
    finally:
        conn.close()
    if result["failing"]:
        print("failing: " + ", ".join(result["failing"]))
    for event, name in result["queued"]:
        print(f"queued {event}: {name}")
    return 1 if nonzero_on_failure and result["failing"] else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tools.watchdog")
    parser.add_argument("--env-file", type=Path, help="settings file to load first")
    parser.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    parser.add_argument("--exit-nonzero-on-failure", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.env_file:
            for key, value in config.load_env_file(args.env_file).items():
                os.environ.setdefault(key, value)
        if not args.loop:
            return once(args.exit_nonzero_on_failure)
        while True:
            once()
            time.sleep(args.loop)
    except config.ConfigError as exc:
        print(f"watchdog could not run: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # report and exit 2 instead of a traceback in cron mail
        print(f"watchdog could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
