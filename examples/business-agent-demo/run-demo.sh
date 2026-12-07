#!/bin/sh
set -eu
cd "$(dirname "$0")"
repo="${HARNESSLENS_ROOT:-}"
if [ -z "$repo" ]; then
    if [ -f ../../harnesslens/__init__.py ]; then
        repo=../..
    else
        repo=../harnesslens
    fi
fi
export HARNESSLENS_ROOT="$repo"
export DEMO_BUSINESS_TOKEN="${DEMO_BUSINESS_TOKEN:-$(cat platform/.local-token)}"
exec "${DEMO_PYTHON:-$repo/.venv/bin/python}" platform/run_demo.py "$@"
