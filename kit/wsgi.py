"""Production entry point:  gunicorn "kit.wsgi:build()"

Every startup problem ends with one plain line, not a traceback."""

import fcntl

from kit import config, db, pipeline, web
from kit import rules as rules_mod

MIN_PASSCODE = 12


def build():
    try:
        settings = config.load_settings()
        rules = rules_mod.load_rules(settings.rules_dir)
    except (config.ConfigError, rules_mod.RuleError) as exc:
        raise SystemExit(f"Cannot start: {exc}") from exc
    if settings.public and len(settings.secret_key) < 32:
        # Each worker would otherwise sign cookies with its own random key, and a
        # form rendered by one worker would be refused by the next.
        raise SystemExit(
            "Cannot start: KIT_PUBLIC=1 needs KIT_SECRET_KEY (32 or more characters)"
        )
    if settings.public and 0 < len(settings.editor_passcode) < MIN_PASSCODE:
        raise SystemExit(
            f"Cannot start: KIT_EDITOR_PASSCODE needs {MIN_PASSCODE} or more characters"
        )
    # Every gunicorn worker runs this at boot. One at a time, so two workers never
    # move the same referral after a rule change.
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.data_dir / "recheck.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        conn = db.connect(settings.db_path)
        try:
            pipeline.recheck_all(conn, rules)
        finally:
            conn.close()
    return web.create_app(settings, rules)
