#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
.venv/bin/python -m pip install -q -r requirements-ground.txt
if [ -z "${SPACERACE_API_TOKEN:-}" ]; then
    read -rs -p "Space Race team token (hidden): " SPACERACE_API_TOKEN
    echo
    export SPACERACE_API_TOKEN
fi
case "${1:-watch}" in
    claude) exec claude ;;
    check|watch) exec .venv/bin/python -u -m ground "${1:-watch}" ;;
    *) echo "Use check, watch or claude"; exit 2 ;;
esac
