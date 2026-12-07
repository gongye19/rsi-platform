#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ -z "${DEMO_BUSINESS_TOKEN:-}" ]; then
    if [ ! -f business/.local-token ]; then
        (umask 077 && "${DEMO_BUSINESS_PYTHON:-python3.13}" -c 'import secrets; print(secrets.token_urlsafe(32))' > business/.local-token)
    fi
    if [ ! -f platform/.local-token ]; then
        (umask 077 && cat business/.local-token > platform/.local-token)
    fi
fi
exec ./business/start.sh
