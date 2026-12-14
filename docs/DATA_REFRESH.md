# Nightly data refresh (runbook)

Live strategy alerts use the stored price history plus today's live quote. If the history misses a trading
session, alerts that need it pause (the scan note says so) instead of firing on old data. This job keeps the
history current.

## How it works

| Where | What |
|---|---|
| This Mac (build machine), Mon–Fri 19:00, 20:30, 22:30 IST | `deploy/run_nightly_refresh.sh` → `backend/scripts/refresh_bundle.py` |
| 1. | Finds the sessions the bundle is missing (`backend/app/services/nse_calendar.py`) |
| 2. | Downloads those days' NSE equity bhavcopies into `backtest_data/nse_2020_2026/raw_zips/` |
| 3. | Rebuilds `nse_all_equities_adjusted.parquet` from all cached zips (~50 s, includes split/bonus adjustments) |
| 4. | Runs the full bundle build into `backend/data/backtest_bundle.staging/` (~2 min, ~2 GB RAM) |
| 5. | Checks it (`apply_bundle_update.validate_bundle`) and swaps it into `backend/data/backtest_bundle/` |
| 6. (if `deploy/refresh.env` sets the server) | rsyncs it to `<app>/data/backtest_bundle.incoming/` and runs `apply_bundle_update.py` on the server, which repeats the checks and swaps it in |
| Server app | Notices `meta.json` changed (checked every 30 s) and reloads the bundle; no restart |

The full build runs every night (instead of appending a row) so corporate actions, F&O list changes and
Top 500 changes come out exactly as in a from-scratch build. It can't run on the 909 MB EC2 server.

The checks refuse a bundle when: an array is missing or the wrong size; the dates don't extend the live
bundle's; NIFTY 50's close for the last day is missing (Yahoo hadn't updated) or moved over 15%; fewer than
80% of the usual F&O stocks are priced on the last day; or the stock count fell more than 3%.

## One-time setup

1. Server settings (skip to refresh this Mac only). Create `deploy/refresh.env` (not committed):
   ```
   AQ_DEPLOY_SSH=ubuntu@<server>
   AQ_DEPLOY_KEY=/Users/<you>/.ssh/<key>.pem
   AQ_DEPLOY_APP_DIR=/home/ubuntu/<app folder>/backend
   ```
   The server needs this release's `backend/scripts/apply_bundle_update.py` and engine (for the reload),
   plus room for one more copy of the bundle (~275 MB + margin): the previous copy is kept for rollback.
2. Install the schedule:
   ```bash
   cp deploy/com.alphaquant.bundle-refresh.plist ~/Library/LaunchAgents/
   ```
   ```bash
   launchctl load ~/Library/LaunchAgents/com.alphaquant.bundle-refresh.plist
   ```
   launchd runs a missed job when the Mac wakes, so a sleeping Mac catches up later. To make sure it is
   awake: `sudo pmset repeat wakeorpoweron MTWRF 18:55:00`.

## Is it working?

- `GET /api/v1/backtest/data-status` → `bundle_last_date`, `refreshed_at_utc`, `mode` (`append` during market
  hours, `same_day` after the evening refresh, `stale` when a session is missing).
- Logs: `backend/data/refresh_logs/refresh_YYYY-MM-DD.log`. A failure also shows a macOS notification.
- Run by hand: `python3 backend/scripts/refresh_bundle.py` (add `--upload` to push).
  Exit codes: 0 updated or already current, 3 NSE hasn't published yet, 1 failed.

## When something goes wrong

| Symptom | Do this |
|---|---|
| Exit 3 at 22:30 | NSE is late. The 19:00 run tomorrow catches up both days. Alerts pause for one day meanwhile. |
| "NIFTY 50 close for … wasn't available" | Yahoo is late. Rerun later the same night. |
| "rate limited" | NSE blocked downloads for a while. Rerun in 30 minutes. |
| Server refused the bundle | Read the reason in the log. The live server bundle is unchanged. |
| A bad bundle went live | Server: `python3 scripts/apply_bundle_update.py --incoming data/backtest_bundle.prev --live data/backtest_bundle --rollback`. Same on this Mac with `backend/data/...` paths. |
| The parquet looks wrong | The previous one is kept as `nse_all_equities_adjusted.parquet.prev`. |

## Each December

Add next year's NSE trading holidays to `NSE_HOLIDAYS` in `backend/app/services/nse_calendar.py` from
NSE's circular. Without them, a weekday holiday looks like a missing session until the next trading day's
bhavcopy proves it was a holiday. Alerts then pause for one day; the refresh records the holiday in
`meta.json` (`known_holidays`) automatically.
