#!/bin/bash
# Check the intake mailbox. ./intake-poll.sh checks once; ./intake-poll.sh --loop 30 keeps going.
set -euo pipefail
cd "$(dirname "$0")"
exec venv/bin/python -m kit.mailbox "$@"
