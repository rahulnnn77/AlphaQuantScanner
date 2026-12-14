#!/bin/bash
# Nightly data refresh, started by launchd (see com.alphaquant.bundle-refresh.plist).
# Server settings go in deploy/refresh.env (not committed), for example:
#   AQ_DEPLOY_SSH=ubuntu@your-server
#   AQ_DEPLOY_KEY=$HOME/.ssh/your-key.pem
#   AQ_DEPLOY_APP_DIR=/home/ubuntu/AlphaQuantScanner/backend
# Without AQ_DEPLOY_SSH the bundle is refreshed on this machine only.
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$ROOT/deploy/refresh.env" ]; then set -a; . "$ROOT/deploy/refresh.env"; set +a; fi
UPLOAD=""
if [ -n "${AQ_DEPLOY_SSH:-}" ]; then UPLOAD="--upload"; fi
exec /usr/bin/python3 "$ROOT/backend/scripts/refresh_bundle.py" $UPLOAD
