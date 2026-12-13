"""
Download NSE cash-market bhavcopies for the warm-up year(s) BEFORE the tradable backtest window and save
them as one unadjusted parquet. build_backtest_bundle.py prepends these rows to the bundle as
indicator warm-up history only (never tradable), so SMA(200), the 252-day high, EMA(63) etc. already
exist on the first tradable date instead of forcing the backtest start forward.

Run locally (NEVER on the 909 MB RAM EC2):
    python3 backend/scripts/fetch_warmup_history.py            # default: 2019-01-01 .. 2019-12-31

Output: backtest_data/nse_warmup/nse_warmup_equities_raw.parquet
Columns: date, isin, symbol, series, open, high, low, close, prev_close, volume, turnover (rupees)
"""

import argparse
import concurrent.futures
import csv
import datetime
import io
import logging
import os
import time
import urllib.request
import zipfile
from typing import List, Optional

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("fetch_warmup_history")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(os.path.dirname(SCRIPT_DIR))
OUT_DIR = os.path.join(ROOT_DIR, "backtest_data", "nse_warmup")
ZIP_DIR = os.path.join(OUT_DIR, "raw_zips")
OUT_PARQUET = os.path.join(OUT_DIR, "nse_warmup_equities_raw.parquet")

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nseindia.com/",
    "Accept": "*/*",
}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
KEEP_SERIES = {"EQ", "BE"}  # same series as nse_all_equities_adjusted.parquet


def _legacy_cm_url(d: datetime.date) -> str:
    mon = MONTHS[d.month - 1]
    return (
        f"https://nsearchives.nseindia.com/content/historical/EQUITIES/{d.year}/{mon}/"
        f"cm{d.day:02d}{mon}{d.year}bhav.csv.zip"
    )


def _fetch_day(d: datetime.date) -> Optional[str]:
    """Download one day's bhavcopy into ZIP_DIR (cached). Returns the path, or None on a non-trading day."""
    path = os.path.join(ZIP_DIR, f"{d.isoformat()}_legacy.zip")
    if os.path.exists(path):
        return path if os.path.getsize(path) > 0 else None
    req = urllib.request.Request(_legacy_cm_url(d), headers=NSE_HEADERS)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            if len(data) > 500 and data[:2] == b"PK":
                with open(path, "wb") as f:
                    f.write(data)
                return path
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:  # holiday / weekend
                open(path, "wb").close()  # empty marker so reruns skip it
                return None
            time.sleep(1.5 * (attempt + 1))
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return None


def _parse_zip(path: str) -> List[dict]:
    rows: List[dict] = []
    with zipfile.ZipFile(path) as zf:
        name = [n for n in zf.namelist() if n.lower().endswith(".csv")][0]
        with zf.open(name) as f:
            for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="ignore")):
                series = (r.get("SERIES") or "").strip().upper()
                if series not in KEEP_SERIES:
                    continue
                try:
                    rows.append({
                        "date": datetime.datetime.strptime(r["TIMESTAMP"].strip(), "%d-%b-%Y"),
                        "isin": (r.get("ISIN") or "").strip().upper(),
                        "symbol": r["SYMBOL"].strip().upper(),
                        "series": series,
                        "open": float(r["OPEN"]),
                        "high": float(r["HIGH"]),
                        "low": float(r["LOW"]),
                        "close": float(r["CLOSE"]),
                        "prev_close": float(r["PREVCLOSE"]),
                        "volume": float(r["TOTTRDQTY"]),
                        "turnover": float(r["TOTTRDVAL"]),
                    })
                except (KeyError, ValueError):
                    continue
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2019-01-01")
    ap.add_argument("--end", default="2019-12-31")
    args = ap.parse_args()
    d0 = datetime.date.fromisoformat(args.start)
    d1 = datetime.date.fromisoformat(args.end)
    os.makedirs(ZIP_DIR, exist_ok=True)

    days = [d0 + datetime.timedelta(days=i) for i in range((d1 - d0).days + 1)]
    logger.info("Fetching NSE cash bhavcopies for %d calendar days (%s .. %s)...", len(days), d0, d1)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        paths = [p for p in ex.map(_fetch_day, days) if p]
    logger.info("Got %d trading-day files.", len(paths))

    all_rows: List[dict] = []
    for p in sorted(paths):
        all_rows.extend(_parse_zip(p))
    df = pd.DataFrame(all_rows).sort_values(["date", "symbol", "series"]).reset_index(drop=True)
    df.to_parquet(OUT_PARQUET, index=False)
    logger.info("Wrote %s: %d rows, %d dates (%s .. %s)", OUT_PARQUET, len(df), df["date"].nunique(),
                df["date"].min().date(), df["date"].max().date())


if __name__ == "__main__":
    main()
