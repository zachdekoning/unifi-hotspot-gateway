#!/usr/bin/env bash
# Regenerate the documentation screenshots in docs/images/ (needs node + playwright).
set -euo pipefail
cd "$(dirname "$0")"
python3 demo_server.py 18080 ACTIVE >/dev/null 2>&1 & A=$!
python3 demo_server.py 18081 STANDBY >/dev/null 2>&1 & S=$!
trap 'kill $A $S 2>/dev/null' EXIT
for port in 18080 18081; do
  for _ in $(seq 1 40); do
    python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:$port/api/session',timeout=1)" 2>/dev/null && break
    sleep 0.25
  done
done
node capture.js
