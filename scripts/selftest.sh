#!/bin/sh
# Runs the Coastline test suites: Qt app (app/) and geometry engine (engine/).
# Optional arguments are passed directly to pytest for the app suite.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"

echo "app:"
(cd "$ROOT/app" && uv run python -m pytest -q "$@")
APP=$?
[ $# -gt 0 ] && exit $APP

echo "\nengine:"
(cd "$ROOT/engine" && uv run python -m pytest -q)
ENGINE=$?

exit $(( APP || ENGINE ))
