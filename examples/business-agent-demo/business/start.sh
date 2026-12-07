#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ -f server.pid ] && kill -0 "$(cat server.pid)" 2>/dev/null; then
    curl --fail --silent --show-error http://127.0.0.1:8791/health
    exit
fi
"${DEMO_BUSINESS_PYTHON:-python3.13}" - <<'PY'
import os
import subprocess
import sys
from pathlib import Path

business = Path.cwd()
token = os.environ.get("DEMO_BUSINESS_TOKEN") or (business / ".local-token").read_text().strip()
environment = {"PATH": os.environ["PATH"], "DEMO_BUSINESS_TOKEN": token}
for key in ("OPENCODE_BINARY", "BUSINESS_OPENCODE_CONFIG", "BUSINESS_MODEL_BASE_URL",
            "BUSINESS_MODEL_API_KEY", "BUSINESS_MODEL_NAME", "BUSINESS_MODEL_TIMEOUT_S",
            "BUSINESS_OPENCODE_TIMEOUT_S"):
    if key in os.environ:
        environment[key] = os.environ[key]
with (business / "server.log").open("a") as log:
    process = subprocess.Popen([sys.executable, "-u", str(business / "server.py")], cwd=business,
        env=environment,
        start_new_session=True, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
(business / "server.pid").write_text(str(process.pid) + "\n")
PY
curl --retry 4 --retry-connrefused --retry-delay 1 --fail --silent http://127.0.0.1:8791/health
printf '\n'
