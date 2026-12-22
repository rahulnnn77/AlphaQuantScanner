#!/bin/bash
# Deploy the December 2026 backtester release (Phase 1+2 setups, audit fixes, nightly data refresh) to EC2.
#
#   deploy/deploy_release.sh            # checks only: shows what would happen, changes nothing
#   deploy/deploy_release.sh --apply    # deploys
#
# Reads AQ_DEPLOY_SSH, AQ_DEPLOY_KEY and AQ_DEPLOY_APP_DIR from deploy/refresh.env (see docs/DEPLOY_RELEASE.md).
# Order: back up the server's code files -> send the data bundle (the old code ignores the new arrays)
# -> send the code -> restart -> health check. Any failure after the backup restores the code and restarts.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/deploy/refresh.env" ] && { set -a; . "$ROOT/deploy/refresh.env"; set +a; }
: "${AQ_DEPLOY_SSH:?set AQ_DEPLOY_SSH in deploy/refresh.env}"
: "${AQ_DEPLOY_APP_DIR:?set AQ_DEPLOY_APP_DIR in deploy/refresh.env}"
APPLY=0; [ "${1:-}" = "--apply" ] && APPLY=1

REMOTE_ROOT="$(dirname "$AQ_DEPLOY_APP_DIR")"          # folder holding backend/ and frontend/
SERVICE="${AQ_DEPLOY_SERVICE:-alphaquant}"
RPY="${AQ_DEPLOY_PYTHON:-$REMOTE_ROOT/venv/bin/python}"   # the app's virtualenv
PORT="${AQ_DEPLOY_PORT:-8080}"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=20)
[ -n "${AQ_DEPLOY_KEY:-}" ] && SSH+=(-i "$AQ_DEPLOY_KEY")
RSH="$(printf '%q ' "${SSH[@]}")"
STAMP="$(date +%Y%m%d_%H%M%S)"

# Paths relative to the project root. Server-side state files (backend/data/*.json, *.db) are never sent.
FILES=(
  backend/app/api/backtest.py
  backend/app/api/watchlist.py
  backend/app/schemas/backtest.py
  backend/app/services/backtest_engine.py
  backend/app/services/backtest_indicators.py
  backend/app/services/backtest_optimizer.py
  backend/app/services/backtest_rotation.py
  backend/app/services/backtest_rules.py
  backend/app/services/backtest_signals.py
  backend/app/services/nse_calendar.py
  backend/scripts/apply_bundle_update.py
  backend/scripts/augment_phase2_indicators.py
  backend/scripts/build_backtest_bundle.py
  frontend/dist/backtest_lab.html
  frontend/dist/backtest_tutorial.html
  frontend/dist/index.html
)

remote() { "${SSH[@]}" "$AQ_DEPLOY_SSH" "$@"; }
step() { printf '\n== %s\n' "$*"; }

step "Local checks"
for f in "${FILES[@]}"; do [ -f "$ROOT/$f" ] || { echo "missing $f"; exit 1; }; done
python3 -m py_compile $(printf "$ROOT/%s " "${FILES[@]}" | tr ' ' '\n' | grep '\.py$')
echo "files present and compile"

step "Server checks"
remote "set -e; cd '$AQ_DEPLOY_APP_DIR'; test -f data/backtest_bundle/meta.json;
  $RPY -c 'import numpy, json; m=json.load(open(\"data/backtest_bundle/meta.json\")); print(\"server bundle ends\", m[\"end_date\"])';
  df -h . | tail -1; free -m | sed -n 2p; systemctl is-active $SERVICE"
LOCAL_END="$(python3 -c "import json;print(json.load(open('$ROOT/backend/data/backtest_bundle/meta.json'))['end_date'])")"
echo "local bundle ends $LOCAL_END"
FREE_MB="$(remote "df -Pm '$AQ_DEPLOY_APP_DIR' | tail -1 | awk '{print \$4}'")"
# Skip the bundle when the server already has the same one (same meta.json)
LOCAL_META_MD5="$(md5 -q "$ROOT/backend/data/backtest_bundle/meta.json" 2>/dev/null || md5sum "$ROOT/backend/data/backtest_bundle/meta.json" | cut -d' ' -f1)"
REMOTE_META_MD5="$(remote "md5sum '$AQ_DEPLOY_APP_DIR/data/backtest_bundle/meta.json' | cut -d' ' -f1")"
SEND_BUNDLE=1
[ "$LOCAL_META_MD5" = "$REMOTE_META_MD5" ] && SEND_BUNDLE=0
# Sending the bundle needs room for one new copy (the old one is kept as the rollback copy) plus a margin
if [ $SEND_BUNDLE -eq 1 ]; then
  BUNDLE_MB="$(du -sm "$ROOT/backend/data/backtest_bundle" | cut -f1)"
  NEED_MB=$((BUNDLE_MB + 200))
else
  NEED_MB=100
  echo "server already has this bundle; it will not be sent"
fi
[ "$FREE_MB" -gt "$NEED_MB" ] || { echo "only ${FREE_MB} MB free on the server; need ${NEED_MB} MB"; exit 1; }
echo "disk: ${FREE_MB} MB free, needs ${NEED_MB} MB"

if [ $APPLY -eq 0 ]; then
  if [ $SEND_BUNDLE -eq 1 ]; then WHAT="${#FILES[@]} code files and the bundle ending $LOCAL_END"; else WHAT="${#FILES[@]} code files (no bundle)"; fi
  step "Dry run: nothing changed. Would send $WHAT, then restart $SERVICE."
  exit 0
fi

step "Backing up the server's current code files"
BACKUP="/home/ubuntu/backups/release_$STAMP.tgz"
remote "mkdir -p /home/ubuntu/backups && cd '$REMOTE_ROOT' && tar czf '$BACKUP' --ignore-failed-read $(printf '%q ' "${FILES[@]}") 2>/dev/null || true; ls -la '$BACKUP'"

rollback() {
  step "FAILED: restoring code from $BACKUP and restarting"
  remote "cd '$REMOTE_ROOT' && tar xzf '$BACKUP' && sudo systemctl restart $SERVICE" || true
  echo "Restored. The data bundle stays (the old code reads it fine)."
  exit 1
}
trap rollback ERR

if [ $SEND_BUNDLE -eq 1 ]; then
step "Sending the data bundle (checked and swapped in on the server)"
rsync -az --partial -e "$RSH" "$ROOT/backend/scripts/apply_bundle_update.py" "$AQ_DEPLOY_SSH:$AQ_DEPLOY_APP_DIR/scripts/"
remote "cd '$AQ_DEPLOY_APP_DIR/data' && mkdir -p backtest_bundle.incoming && cp -al backtest_bundle/. backtest_bundle.incoming/ 2>/dev/null; true"
rsync -az --delete --partial -e "$RSH" "$ROOT/backend/data/backtest_bundle/" "$AQ_DEPLOY_SSH:$AQ_DEPLOY_APP_DIR/data/backtest_bundle.incoming/"
remote "cd '$AQ_DEPLOY_APP_DIR' && $RPY scripts/apply_bundle_update.py --incoming data/backtest_bundle.incoming --live data/backtest_bundle --expect-end $LOCAL_END"
fi

step "Sending code"
(cd "$ROOT" && rsync -azR -e "$RSH" "${FILES[@]}" "$AQ_DEPLOY_SSH:$REMOTE_ROOT/")

step "Restarting $SERVICE"
remote "sudo systemctl restart $SERVICE"
for i in $(seq 1 15); do
  sleep 2
  code="$(remote "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORT/health" || true)"
  [ "$code" = "200" ] && break
done
[ "$code" = "200" ] || { echo "health check failed ($code)"; false; }
for path in /api/v1/backtest/presets /api/v1/backtest/data-status; do
  c="$(remote "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$PORT$path")"
  echo "$path -> $c"
  case "$c" in 401|403) ;; *) echo "unexpected status (expected 401/403 without a login)"; false ;; esac
done
trap - ERR
step "Deployed. Backup of the previous code: $BACKUP"
