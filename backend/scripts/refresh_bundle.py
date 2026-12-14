#!/usr/bin/env python3
"""
Nightly refresh of the backtest data bundle. Runs on the build machine (not the EC2 server: the full
build needs ~2 GB of RAM). Safe to run several times a night; it does nothing once the bundle is current.

    python3 backend/scripts/refresh_bundle.py            # bring the local bundle up to the last session
    python3 backend/scripts/refresh_bundle.py --upload   # ...and push it to the server

Steps:
  1. Work out which NSE sessions the bundle is missing (shared calendar in app/services/nse_calendar.py).
  2. Download those days' equity bhavcopies into backtest_data/nse_2020_2026/raw_zips (resumable cache).
     A weekday with no bhavcopy is a holiday only once a later day has one; until then it's "not out yet".
  3. Rebuild nse_all_equities_adjusted.parquet from the cached zips (~50 s; byte-for-byte the same as
     backtest_data/build_nse_survivorship_free.py, including corporate-action adjustments).
  4. Run the full bundle build into backend/data/backtest_bundle.staging (~2 min). Using the full build
     every night means split adjustments, F&O list changes and Top 500 changes are handled exactly as in
     a from-scratch build.
  5. Check the staged bundle (apply_bundle_update.validate_bundle) and swap it into backend/data/backtest_bundle.
  6. With --upload: rsync it to the server and run apply_bundle_update.py there (same checks, same swap).

Exit codes: 0 = updated or already current, 3 = the latest bhavcopy isn't out yet (try later), 1 = failed.
Server settings come from the environment: AQ_DEPLOY_SSH (user@host), AQ_DEPLOY_KEY (path to key),
AQ_DEPLOY_APP_DIR (backend folder on the server), AQ_DEPLOY_PYTHON (default python3).
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import time
from typing import List, Optional

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(SCRIPT_DIR)
ROOT_DIR = os.path.dirname(BACKEND_DIR)
UPSTREAM_DIR = os.path.join(ROOT_DIR, "backtest_data")
for p in (BACKEND_DIR, SCRIPT_DIR, UPSTREAM_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.services import nse_calendar  # noqa: E402
from apply_bundle_update import BundleError, swap_in, validate_bundle  # noqa: E402

LIVE_DIR = os.path.join(BACKEND_DIR, "data", "backtest_bundle")
STAGING_DIR = os.path.join(BACKEND_DIR, "data", "backtest_bundle.staging")
LOG_DIR = os.path.join(BACKEND_DIR, "data", "refresh_logs")
LOCK_PATH = os.path.join(BACKEND_DIR, "data", ".bundle_refresh.lock")

EXIT_OK, EXIT_FAIL, EXIT_NOT_YET = 0, 1, 3

logger = logging.getLogger("refresh_bundle")


def _setup_logging() -> str:
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"refresh_{dt.date.today().isoformat()}.log")
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.FileHandler(path), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        logger.addHandler(h)
    logger.setLevel(logging.INFO)
    return path


def _notify(title: str, msg: str) -> None:
    """Best-effort desktop notification on macOS (the build machine)."""
    if sys.platform == "darwin":
        script = f"display notification {json.dumps(msg)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


def _read_meta(d: str) -> dict:
    with open(os.path.join(d, "meta.json")) as f:
        return json.load(f)


def download_sessions(sessions: List[dt.date], known_holidays: set) -> List[dt.date]:
    """
    Fetch each session's bhavcopy. Returns the sessions that have one. A day without one is recorded as a
    holiday only when a later day has a bhavcopy; trailing days without one are left for the next run.
    """
    import requests
    import build_nse_survivorship_free as up

    session = requests.Session()
    got, pending = [], []
    for d in sessions:
        _, status = up.download_one_day(d, session)
        if status in ("downloaded", "cached"):
            for h in pending:   # NSE was closed on these: a later day exists
                known_holidays.add(h.isoformat())
                logger.info("No bhavcopy for %s but there is one later: recorded as a holiday", h)
            pending = []
            got.append(d)
        elif status == "rate_limited":
            raise RuntimeError(f"NSE refused the download for {d} (rate limited); try again later")
        else:
            pending.append(d)
    if pending:
        logger.info("Not out yet: %s", ", ".join(x.isoformat() for x in pending))
    return got


def rebuild_parquet() -> None:
    """Re-run steps 2-3 of build_nse_survivorship_free.py over every cached zip."""
    import pandas as pd
    import build_nse_survivorship_free as up

    t0 = time.perf_counter()
    frames = [f for f in (up.parse_bhavcopy_zip(p) for p in sorted(up.RAW_ZIP_DIR.glob("*.zip")))
              if f is not None and not f.empty]
    adj = up.apply_nse_corporate_action_adjustments(pd.concat(frames, ignore_index=True))
    out = up.BASE_OUT_DIR / "nse_all_equities_adjusted.parquet"
    tmp = out.with_suffix(".parquet.tmp")
    adj.to_parquet(tmp, index=False)
    if out.exists():
        prev = out.with_suffix(".parquet.prev")
        if prev.exists():
            prev.unlink()
        os.link(out, prev)
    os.replace(tmp, out)
    logger.info("Rebuilt %s: %d rows to %s in %.0fs", out.name, len(adj), adj["date"].max().date(),
                time.perf_counter() - t0)


def build_staging() -> None:
    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    t0 = time.perf_counter()
    cmd = [sys.executable, os.path.join(SCRIPT_DIR, "build_backtest_bundle.py"), "--out", STAGING_DIR]
    res = subprocess.run(cmd, capture_output=True, text=True)
    for line in (res.stdout + res.stderr).splitlines()[-15:]:
        logger.info("  build | %s", line)
    if res.returncode != 0:
        raise RuntimeError(f"bundle build failed (exit {res.returncode})")
    logger.info("Built the staged bundle in %.0fs", time.perf_counter() - t0)


def upload(end_date: str) -> None:
    host = os.environ.get("AQ_DEPLOY_SSH")
    app_dir = os.environ.get("AQ_DEPLOY_APP_DIR")
    if not host or not app_dir:
        raise RuntimeError("Set AQ_DEPLOY_SSH and AQ_DEPLOY_APP_DIR to upload")
    key = os.environ.get("AQ_DEPLOY_KEY")
    py = os.environ.get("AQ_DEPLOY_PYTHON", "python3")
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"] + (["-i", key] if key else [])
    remote_in = f"{app_dir.rstrip('/')}/data/backtest_bundle.incoming/"
    # Seed the incoming folder with hard links to the live files: no extra disk, and rsync sends only the
    # changed parts (it writes changed files to new inodes, so the live files are never touched)
    seed = (f"cd {shlex.quote(app_dir)}/data && mkdir -p backtest_bundle.incoming && "
            f"cp -al backtest_bundle/. backtest_bundle.incoming/ 2>/dev/null; true")
    subprocess.run(ssh + [host, seed], check=True)
    # The incoming folder is kept between runs so rsync only sends the changed parts of each file
    subprocess.run(["rsync", "-az", "--delete", "--partial", "-e", " ".join(shlex.quote(x) for x in ssh),
                    STAGING_DIR.rstrip("/") + "/", f"{host}:{remote_in}"], check=True)
    remote_cmd = (f"cd {shlex.quote(app_dir)} && {py} scripts/apply_bundle_update.py "
                  f"--incoming data/backtest_bundle.incoming --live data/backtest_bundle --expect-end {end_date}")
    res = subprocess.run(ssh + [host, remote_cmd], capture_output=True, text=True)
    logger.info("Server: %s", (res.stdout + res.stderr).strip())
    if res.returncode != 0:
        raise RuntimeError("the server refused the bundle")


def run(force: bool = False, do_upload: bool = False, now_ist: Optional[dt.datetime] = None) -> int:
    live_meta = _read_meta(LIVE_DIR)
    known = set(live_meta.get("known_holidays") or ())
    last = dt.date.fromisoformat(live_meta["end_date"])
    now_ist = now_ist or dt.datetime.now(nse_calendar.IST)
    target = nse_calendar.last_published_session(now_ist, known)
    if not nse_calendar.year_has_holiday_list(now_ist.year):
        logger.warning("No NSE holiday list for %d in app/services/nse_calendar.py; add it from NSE's circular",
                       now_ist.year)

    missing = nse_calendar.sessions_between(last, target, known)
    if not missing and not force:
        logger.info("Bundle already ends on %s (last published session %s); nothing to do", last, target)
        return EXIT_OK
    got = download_sessions(missing, known)
    if not got and not force:
        logger.info("No new bhavcopy yet after %s", last)
        return EXIT_NOT_YET

    rebuild_parquet()
    build_staging()
    staged = _read_meta(STAGING_DIR)
    staged["known_holidays"] = sorted(known | set(staged.get("known_holidays") or ()))
    staged["refreshed_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    with open(os.path.join(STAGING_DIR, "meta.json"), "w") as f:
        json.dump(staged, f, separators=(",", ":"))

    expect = got[-1].isoformat() if got else None
    validate_bundle(STAGING_DIR, live_meta, expect)
    if do_upload:
        upload(staged["end_date"])
    swap_in(STAGING_DIR, LIVE_DIR)
    shutil.rmtree(STAGING_DIR, ignore_errors=True)
    logger.info("Bundle now ends %s (%d dates x %d stocks)%s", staged["end_date"], staged["num_dates"],
                staged["num_securities"], " and is live on the server" if do_upload else "")
    return EXIT_NOT_YET if got and got[-1] < target else EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--upload", action="store_true", help="Also push the new bundle to the server")
    ap.add_argument("--force", action="store_true", help="Rebuild even if no new session is out")
    args = ap.parse_args(argv)
    log_path = _setup_logging()
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("Another refresh is running; exiting")
            return EXIT_OK
        try:
            return run(force=args.force, do_upload=args.upload)
        except (BundleError, Exception) as e:  # noqa: B014
            logger.exception("Refresh failed: %s", e)
            _notify("AlphaQuant data refresh failed", f"{e} (log: {log_path})")
            return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
