# Deploying the December 2026 backtester release to EC2

What ships: the Phase 1+2 setups (EMA pullback, VCP, Supertrend, Bollinger squeeze, NIFTY filter, Stage-2,
ATR and Supertrend trails, partial booking), the audit fixes, and the nightly data refresh with live reload.

## 1. Server settings (one time)

Create `deploy/refresh.env` (it's in `.gitignore`):

```
AQ_DEPLOY_SSH=ubuntu@16.4.75.24
AQ_DEPLOY_KEY=/Users/<you>/.ssh/<your-key>.pem
AQ_DEPLOY_APP_DIR=/home/ubuntu/AlphaQuantScanner/backend
AQ_DEPLOY_PYTHON=/home/ubuntu/AlphaQuantScanner/venv/bin/python
```

Optional: `AQ_DEPLOY_SERVICE` (default `alphaquant`), `AQ_DEPLOY_PORT` (default `8080`).
The same file makes the nightly refresh upload each night's data.

## 2. Dry run (changes nothing)

```bash
deploy/deploy_release.sh
```

Checks: every file is present and compiles; SSH works; the server has its bundle, numpy, room for one more bundle copy (~475 MB free)
disk, and the service is running. Prints both bundles' end dates.

## 3. Deploy

```bash
deploy/deploy_release.sh --apply
```

1. Backs up the server's copies of the files below to `/home/ubuntu/backups/release_<time>.tgz`.
2. Sends the data bundle into `data/backtest_bundle.incoming/` and swaps it in with `apply_bundle_update.py`
   (checked first; meta.json last). The running old code ignores the six new indicator files.
3. Sends the code files and restarts the service.
4. Health check: `/health` must return 200 within 30 s; `/api/v1/backtest/presets` and
   `/api/v1/backtest/data-status` must answer 401 without a login (a 200 there would be the website's catch-all page, meaning the route is missing).
5. If any step after the backup fails, it restores the code from the backup and restarts.

The database (`backend/data/alphaquant.db`) and the server's state files are never sent or touched.

Files sent:

```
backend/app/api/backtest.py              backend/scripts/apply_bundle_update.py
backend/app/schemas/backtest.py          backend/scripts/augment_phase2_indicators.py
backend/app/services/backtest_engine.py  backend/scripts/build_backtest_bundle.py
backend/app/services/backtest_indicators.py   (new)
backend/app/services/backtest_optimizer.py
backend/app/services/backtest_rules.py
backend/app/services/backtest_signals.py
backend/app/services/nse_calendar.py     (new)
frontend/dist/backtest_lab.html          frontend/dist/index.html
```

## 4. After deploying

- Log in and open the Strategy Lab. Run the 52-week-high preset: 753 trades, final value ₹13,47,454.
- `/api/v1/backtest/data-status` should show `bundle_last_date` 2026-12-11 (or later after a refresh) and mode
  `append` during market hours.
- Saved share links show the "data has been updated" note once, because the engine version changed.
- From the next evening the Mac's 19:00 refresh uploads new data and the server reloads it within 30 s.

## Manual rollback

```bash
ssh -i <key> ubuntu@16.4.75.24 'cd /home/ubuntu/AlphaQuantScanner && tar xzf /home/ubuntu/backups/release_<time>.tgz && sudo systemctl restart alphaquant'
```

Data rollback: `python3 scripts/apply_bundle_update.py --incoming data/backtest_bundle.prev --live data/backtest_bundle --rollback`
(run in `/home/ubuntu/AlphaQuantScanner/backend`).
