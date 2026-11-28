#!/usr/bin/env bash
# Browser-level XSS regression test for the web UI (needs node + playwright + chromium).
set -euo pipefail
cd "$(dirname "$0")"
PORT=${PORT:-18103}
python3 hostile_server.py "$PORT" >/dev/null 2>&1 &
SRV=$!
trap 'kill $SRV 2>/dev/null' EXIT
for _ in $(seq 1 40); do python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:$PORT/api/session',timeout=1)" 2>/dev/null && break; sleep 0.25; done
BASE="http://127.0.0.1:$PORT" node xss_check.js
