#!/bin/bash
# Start the referral intake demo. Stop with Ctrl-C.
set -euo pipefail
cd "$(dirname "$0")"
exec venv/bin/python -m kit.run
