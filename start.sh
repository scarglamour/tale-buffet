#!/bin/sh
# Start Tale Buffet (Linux / macOS, from a clone). Extra options are passed on,
# e.g.  ./start.sh --fresh   or   ./start.sh --port 8001   or   ./start.sh --data DIR
# The first start makes the environment (.venv) if it is missing.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Creating the environment in .venv ..."
  python3 -m venv .venv
  .venv/bin/pip install -e .
fi
exec .venv/bin/python -m tale_buffet --no-browser "$@"
