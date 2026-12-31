#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if ! docker info >/dev/null 2>&1; then
  echo "Start Docker Desktop, then open this launcher again."
  exit 1
fi
# Do not accidentally replace an already-running office listener with the local
# configuration when a user opens the original launcher.
if docker compose --env-file backend/.env.local port web 8443 >/dev/null 2>&1; then
  echo "Private LAN services are configured; opening this Mac's local entry."
  open http://127.0.0.1:8080
  exit 0
fi
docker compose --env-file backend/.env.local up -d
open http://127.0.0.1:8080
