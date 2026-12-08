"""Start the web app by hand. Not a service."""

import logging
import sys

from kit import config, db, pipeline, web
from kit import rules as rules_mod


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        settings = config.load_settings()
    except config.ConfigError as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2
    try:
        rules = rules_mod.load_rules(settings.rules_dir)
    except rules_mod.RuleError as exc:
        print(f"Cannot start: rule file problem: {exc}", file=sys.stderr)
        return 2
    conn = db.connect(settings.db_path)
    try:
        # The rule files may have been edited since these referrals were read.
        moved = pipeline.recheck_all(conn, rules)
    finally:
        conn.close()
    logging.getLogger(__name__).info(
        "rechecked against current rules: %s referral(s) moved", len(moved)
    )
    app = web.create_app(settings, rules)
    app.run(host=settings.host, port=settings.port, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
