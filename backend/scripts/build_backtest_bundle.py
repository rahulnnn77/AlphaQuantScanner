"""
Offline ETL Builder for AlphaQuant Survivorship-Bias-Free Point-in-Time Nifty F&O Backtest Bundle.

Builds dense (T, N) memory-mapped float32/uint8 NumPy matrices + causal trendline event tables
in backend/data/backtest_bundle/ from:
  1. Official monthly NSE F&O Bhavcopies (Jan 2020 - Dec 2026) -> exact PIT F&O membership
  2. backtest_data/nse_2020_2026/nse_all_equities_adjusted.parquet -> continuous split/bonus-adjusted OHLCV
  3. Yahoo Finance daily NIFTY 50 (^NSEI) benchmark closes

Run locally (NEVER on the 909 MB RAM EC2):
    python3 backend/scripts/build_backtest_bundle.py
"""

import concurrent.futures
import csv
import datetime
import io
import json
import logging
import os
import sys
import time
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("build_backtest_bundle")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(SCRIPT_DIR)
ROOT_DIR = os.path.dirname(BACKEND_DIR)

PARQUET_ALL_EQ = os.path.join(ROOT_DIR, "backtest_data", "nse_2020_2026", "nse_all_equities_adjusted.parquet")
FO_ZIP_CACHE_DIR = os.path.join(ROOT_DIR, "backtest_data", "nse_2020_2026", "fo_raw_zips")
SPLITS_CACHE_PATH = os.path.join(ROOT_DIR, "backtest_data", "nse_2020_2026", "fo_splits_cache.json")
PRE2020_ATH_CACHE_PATH = os.path.join(ROOT_DIR, "backtest_data", "nse_2020_2026", "fo_pre2020_ath_cache.json")
# Optional warm-up history (built by fetch_warmup_history.py). Prepended as NON-tradable rows so indicators
# exist on the first tradable date; in_fo_pit stays 0 there, and the engine never starts before it.
WARMUP_PARQUET = os.path.join(ROOT_DIR, "backtest_data", "nse_warmup", "nse_warmup_equities_raw.parquet")
WARMUP_SPLITS_CACHE_PATH = os.path.join(ROOT_DIR, "backtest_data", "nse_warmup", "warmup_splits_cache.json")
# Opening gaps beyond these bounds inside the warm-up rows are checked against Yahoo's split/bonus calendar.
WARMUP_GAP_LO, WARMUP_GAP_HI = 0.75, 1.33
# Bonus a:b multiplies the share count by (a+b)/b, so prices before the ex-date scale by b/(a+b).
BONUS_FACTORS = sorted({1 / (a + 1) for a in range(1, 6)} | {b / (b + 1) for b in range(1, 6)})
OUT_DIR = os.path.join(BACKEND_DIR, "data", "backtest_bundle")

# Point-in-time "Top 500 by trading value" universe (a stand-in for the Nifty 500, whose historical
# constituent lists NSE does not publish in bulk). Rebuilt on the first trading day of every month from
# the median daily traded value over the previous TOP500_WINDOW sessions only (the month itself excluded).
TOP500_SIZE = 500
TOP500_WINDOW = 126          # ~6 months of sessions
TOP500_MIN_DAYS = 100        # must have traded on at least this many of them (filters fresh IPOs)

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nseindia.com/",
    "Accept": "*/*",
}

UDIFF_CUTOVER = datetime.date(2024, 7, 8)
MONTH_ABBR = {
    1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
    7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC",
}

TL_EVENT_DTYPE = np.dtype([
    ("t_idx", np.int32),
    ("s_idx", np.int32),
    ("p1_idx", np.int32),
    ("p2_idx", np.int32),
    ("p1_price", np.float32),
    ("p2_price", np.float32),
    ("tl_val_t", np.float32),
    ("touches", np.uint8),
    ("span", np.int16),
    ("breakout_pct", np.float32),
])


def _legacy_fo_url(dt: datetime.date) -> str:
    mon = MONTH_ABBR[dt.month]
    return f"https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{dt.year}/{mon}/fo{dt.day:02d}{mon}{dt.year}bhav.csv.zip"


def _udiff_fo_url(dt: datetime.date) -> str:
    return f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{dt.strftime('%Y%m%d')}_F_0000.csv.zip"


def _parse_fo_zip_bytes(raw_bytes: bytes) -> Set[str]:
    """Extract official NSE Stock Futures (FUTSTK / STF) underlying symbols from a Bhavcopy zip."""
    symbols: Set[str] = set()
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            return symbols
        with zf.open(csv_names[0]) as f:
            text_stream = io.TextIOWrapper(f, encoding="utf-8", errors="ignore")
            reader = csv.DictReader(text_stream)
            if not reader.fieldnames:
                return symbols
            fields = [c.strip() for c in reader.fieldnames]
            # UDiFF format
            if "FinInstrmTp" in fields and "TckrSymb" in fields:
                for row in reader:
                    if (row.get("FinInstrmTp") or "").strip().upper() == "STF":
                        sym = (row.get("TckrSymb") or "").strip().upper()
                        if sym:
                            symbols.add(sym)
            # Legacy format
            elif "INSTRUMENT" in fields and "SYMBOL" in fields:
                for row in reader:
                    if (row.get("INSTRUMENT") or "").strip().upper() == "FUTSTK":
                        sym = (row.get("SYMBOL") or "").strip().upper()
                        if sym:
                            symbols.add(sym)
    return symbols


def _snap_lot(x: float) -> float:
    """Round an estimated lot to the coarsest step that stays within 0.4% of it (e.g. 69,875 -> 70,000,
    but 505 stays 505): NSE lots are round numbers, and the estimate is good to ~0.5%."""
    for step in (1000, 500, 250, 100, 50, 25, 5, 1):
        r = round(x / step) * step
        if r > 0 and abs(r - x) / x < 0.004:
            return float(r)
    return float(max(1, round(x)))


def _parse_fo_lots(raw_bytes: bytes) -> Tuple[Dict[str, float], bool]:
    """
    Stock-futures lot size per underlying from one F&O Bhavcopy. Returns (lots, exact).
    UDiFF files (from July 2024) state the lot (NewBrdLotQty). Legacy files don't, so the lot is estimated
    from the most-traded contract as traded value / (contracts x average price): within ~0.5% in tests on
    UDiFF days, and only used to size positions in whole lots.
    """
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        name = [n for n in zf.namelist() if n.lower().endswith(".csv")][0]
        df = pd.read_csv(zf.open(name))
    df.columns = [c.strip() for c in df.columns]
    if "FinInstrmTp" in df.columns:
        f = df[df["FinInstrmTp"].astype(str).str.strip().str.upper() == "STF"]
        f = f[pd.to_numeric(f["NewBrdLotQty"], errors="coerce") > 0]
        lots = f.groupby(f["TckrSymb"].astype(str).str.strip().str.upper())["NewBrdLotQty"].agg(
            lambda v: float(pd.Series(v).mode().iloc[0]))
        return {k: float(v) for k, v in lots.items()}, True
    f = df[(df["INSTRUMENT"].astype(str).str.strip().str.upper() == "FUTSTK") & (df["CONTRACTS"] > 0)].copy()
    px = (f["OPEN"] + f["HIGH"] + f["LOW"] + f["CLOSE"]) / 4.0
    f["est"] = f["VAL_INLAKH"] * 1e5 / (f["CONTRACTS"] * px.where(px > 0))
    f = f[np.isfinite(f["est"]) & (f["est"] > 0)]
    f = f.sort_values("CONTRACTS", ascending=False).drop_duplicates("SYMBOL")
    return {str(k).strip().upper(): float(v) for k, v in zip(f["SYMBOL"], f["est"])}, False


def load_month_lots(sorted_months: List[Tuple[int, int]]) -> Tuple[Dict[Tuple[int, int], Dict[str, float]], Optional[str]]:
    """Lot size per (year, month) and symbol from the cached monthly F&O zips. Estimated (legacy) months are
    smoothed: consecutive months whose estimates agree within 1.5% share one snapped value."""
    raw: Dict[Tuple[int, int], Tuple[Dict[str, float], bool]] = {}
    for fname in sorted(os.listdir(FO_ZIP_CACHE_DIR)):
        if not (fname.startswith("fo_") and fname.endswith(".zip")):
            continue
        ym = (int(fname[3:7]), int(fname[8:10]))
        if ym in raw:
            continue
        try:
            with open(os.path.join(FO_ZIP_CACHE_DIR, fname), "rb") as f:
                raw[ym] = _parse_fo_lots(f.read())
        except Exception as e:
            logger.warning("Lot sizes unreadable in %s: %s", fname, e)
    exact_from = min((ym for ym, (_, ex) in raw.items() if ex), default=None)
    out: Dict[Tuple[int, int], Dict[str, float]] = {ym: dict(lots) for ym, (lots, ex) in raw.items() if ex}
    est_by_sym: Dict[str, List[Tuple[Tuple[int, int], float]]] = {}
    for ym in sorted(raw):
        lots, ex = raw[ym]
        if not ex:
            for sym, v in lots.items():
                est_by_sym.setdefault(sym, []).append((ym, v))
    for sym, seq in est_by_sym.items():
        group: List[Tuple[Tuple[int, int], float]] = []
        def flush():
            if group:
                val = _snap_lot(float(np.median([v for _, v in group])))
                for gym, _ in group:
                    out.setdefault(gym, {})[sym] = val
        for ym, v in seq:
            med = float(np.median([g for _, g in group])) if group else v
            if group and abs(v / med - 1.0) >= 0.015:
                flush()
                group = []
            group.append((ym, v))
        flush()
    # A month with no readable zip borrows the previous month's lots
    last: Dict[str, float] = {}
    for ym in sorted_months:
        if ym in out:
            last = out[ym]
        else:
            out[ym] = dict(last)
    return out, (f"{exact_from[0]:04d}-{exact_from[1]:02d}" if exact_from else None)


def compute_top500_by_month(df_all: pd.DataFrame, sorted_months: List[Tuple[int, int]],
                            months_map: Dict[Tuple[int, int], List[datetime.date]]) -> Dict[Tuple[int, int], Set[str]]:
    """
    Top TOP500_SIZE listed companies (ISIN INE..., so no ETFs or fund units) by median daily traded value over
    the TOP500_WINDOW sessions strictly before each month's first trading day. 2019 warm-up rows feed the
    first months, so January 2020 is ranked on July-December 2019 only.
    """
    eq = df_all.loc[df_all["isin"].astype(str).str.startswith("INE"), ["date", "security_key", "turnover"]]
    if os.path.exists(WARMUP_PARQUET):
        w = pd.read_parquet(WARMUP_PARQUET, columns=["date", "isin", "turnover"])
        w["date"] = pd.to_datetime(w["date"])
        w = w[(w["date"] < df_all["date"].min()) & w["isin"].astype(str).str.startswith("INE")]
        isin_to_key = df_all.drop_duplicates("isin").set_index("isin")["security_key"]
        w["security_key"] = w["isin"].map(isin_to_key)
        eq = pd.concat([eq, w.dropna(subset=["security_key"])[["date", "security_key", "turnover"]]], ignore_index=True)
    piv = eq.pivot_table(index="date", columns="security_key", values="turnover", aggfunc="max")
    piv = piv.where(piv > 0)
    idx_dates = [pd.Timestamp(d).date() for d in piv.index]
    vals = piv.to_numpy(dtype=np.float64)
    keys = np.array(piv.columns)
    out: Dict[Tuple[int, int], Set[str]] = {}
    for ym in sorted_months:
        first_day = min(months_map[ym])
        end = int(np.searchsorted(np.array(idx_dates), first_day))  # rows strictly before the month
        win = vals[max(0, end - TOP500_WINDOW):end]
        if win.shape[0] < TOP500_WINDOW // 2:
            out[ym] = set()
            continue
        cnt = np.isfinite(win).sum(axis=0)
        with np.errstate(all="ignore"):
            med = np.nanmedian(np.where(cnt >= TOP500_MIN_DAYS, win, np.nan), axis=0)
        ok = np.flatnonzero(np.isfinite(med))
        top = ok[np.argsort(-med[ok], kind="mergesort")[:TOP500_SIZE]]
        out[ym] = set(keys[top].tolist())
    return out


def _compute_rsi_1d(c: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder's RSI on consecutive trading bars (TradingView's RSI)."""
    out = np.full(len(c), np.nan, dtype=np.float32)
    if len(c) <= period:
        return out
    d = np.diff(c.astype(np.float64))
    up = np.where(d > 0, d, 0.0)
    dn = np.where(d < 0, -d, 0.0)
    au = up[:period].mean()
    ad = dn[:period].mean()
    def val(a_u, a_d):
        return 100.0 if a_d == 0 else 100.0 - 100.0 / (1.0 + a_u / a_d)
    out[period] = val(au, ad)
    for i in range(period, len(d)):
        au = (au * (period - 1) + up[i]) / period
        ad = (ad * (period - 1) + dn[i]) / period
        out[i + 1] = val(au, ad)
    return out


def _download_url(url: str, timeout: int = 12) -> Optional[bytes]:
    req = urllib.request.Request(url, headers=NSE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = resp.read()
                if len(data) > 500 and data[:2] == b"PK":
                    return data
    except Exception:
        return None
    return None


def fetch_month_fo_symbols(ym: Tuple[int, int], month_dates: List[datetime.date]) -> Tuple[Tuple[int, int], Set[str], str]:
    """
    Fetch 1 official NSE F&O Bhavcopy for the given (year, month), cached in FO_ZIP_CACHE_DIR.
    Tries trading dates closest to the 15th first, falling back to other dates in that month.
    """
    os.makedirs(FO_ZIP_CACHE_DIR, exist_ok=True)
    y, m = ym
    cache_prefix = f"fo_{y:04d}_{m:02d}_"

    # Check local cache first
    for fname in os.listdir(FO_ZIP_CACHE_DIR):
        if fname.startswith(cache_prefix) and fname.endswith(".zip"):
            fpath = os.path.join(FO_ZIP_CACHE_DIR, fname)
            try:
                with open(fpath, "rb") as f:
                    syms = _parse_fo_zip_bytes(f.read())
                if len(syms) >= 100:
                    return ym, syms, f"cache:{fname}"
            except Exception:
                pass

    # Sort candidate trading dates closest to 15th of month
    candidates = sorted(month_dates, key=lambda d: abs(d.day - 15))
    for dt in candidates[:8]:
        urls = (
            [_udiff_fo_url(dt), _legacy_fo_url(dt)]
            if dt >= UDIFF_CUTOVER
            else [_legacy_fo_url(dt), _udiff_fo_url(dt)]
        )
        for url in urls:
            raw = _download_url(url)
            if raw:
                syms = _parse_fo_zip_bytes(raw)
                if len(syms) >= 100:
                    out_path = os.path.join(FO_ZIP_CACHE_DIR, f"{cache_prefix}{dt.strftime('%Y%m%d')}.zip")
                    with open(out_path, "wb") as f:
                        f.write(raw)
                    return ym, syms, f"downloaded:{dt.isoformat()}"
    return ym, set(), "FAILED"


NIFTY50_FILLED_DATES: List[str] = []   # dates Yahoo had no NIFTY close for (filled from a neighbour)


def fetch_nifty50_benchmark(dates_str: List[str]) -> np.ndarray:
    """
    Fetch daily NIFTY 50 (^NSEI) closes aligned to dates_str, forward-filling any 1-day holiday mismatch.
    """
    start_dt = datetime.datetime.strptime(dates_str[0], "%Y-%m-%d") - datetime.timedelta(days=10)
    end_dt = datetime.datetime.strptime(dates_str[-1], "%Y-%m-%d") + datetime.timedelta(days=5)
    p1 = int(start_dt.replace(tzinfo=datetime.timezone.utc).timestamp())
    p2 = int(end_dt.replace(tzinfo=datetime.timezone.utc).timestamp())

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?period1={p1}&period2={p2}&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    close_map: Dict[str, float] = {}

    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = json.loads(r.read().decode("utf-8"))
        res = payload["chart"]["result"][0]
        ts_list = res["timestamp"]
        closes = res["indicators"]["quote"][0]["close"]
        for ts, c in zip(ts_list, closes):
            if c is None or c <= 0:
                continue
            # Convert UTC epoch to IST date
            dt_str = datetime.datetime.fromtimestamp(ts + 19800, datetime.timezone.utc).strftime("%Y-%m-%d")
            close_map[dt_str] = float(c)
        logger.info("Fetched %d NIFTY 50 (^NSEI) daily closes from Yahoo Finance.", len(close_map))
    except Exception as e:
        logger.warning("Yahoo chart API failed for ^NSEI (%s); trying yfinance fallback...", e)
        import yfinance as yf
        hist = yf.download("^NSEI", start=start_dt.strftime("%Y-%m-%d"), end=end_dt.strftime("%Y-%m-%d"), progress=False)
        if not hist.empty:
            c_series = hist["Close"]
            if isinstance(c_series, pd.DataFrame):
                c_series = c_series.iloc[:, 0]
            for idx, val in c_series.dropna().items():
                close_map[idx.strftime("%Y-%m-%d")] = float(val)

    if len(close_map) < 500:
        raise RuntimeError(f"Failed to fetch sufficient NIFTY 50 benchmark closes (got {len(close_map)}).")

    # Align to exact trading dates with forward-fill then back-fill
    aligned = np.full(len(dates_str), np.nan, dtype=np.float64)
    for i, d in enumerate(dates_str):
        if d in close_map:
            aligned[i] = close_map[d]

    NIFTY50_FILLED_DATES[:] = [d for i, d in enumerate(dates_str) if not np.isfinite(aligned[i])]
    if NIFTY50_FILLED_DATES:
        logger.warning("NIFTY 50 close missing on %d dates (filled from neighbours), last: %s",
                       len(NIFTY50_FILLED_DATES), NIFTY50_FILLED_DATES[-1])
    s = pd.Series(aligned).ffill().bfill()
    return s.to_numpy(dtype=np.float32)


def _compute_ema_1d(arr: np.ndarray, span: int) -> np.ndarray:
    """Causal EMA matching pandas ewm(span=span, adjust=False).mean()."""
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float32)
    if n == 0:
        return out
    alpha = 2.0 / (span + 1.0)
    one_m = 1.0 - alpha
    val = float(arr[0])
    out[0] = val
    for i in range(1, n):
        val = alpha * float(arr[i]) + one_m * val
        out[i] = val
    return out


def _compute_adx_1d(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder's ADX(14) matching backend/run_scanner_job.py (alpha = 1/14)."""
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float32)
    if n < period * 2:
        return out
    alpha = 1.0 / period
    one_m = 1.0 - alpha

    up = np.empty(n, dtype=np.float64)
    dn = np.empty(n, dtype=np.float64)
    tr = np.empty(n, dtype=np.float64)
    up[0] = 0.0
    dn[0] = 0.0
    tr[0] = float(high[0] - low[0])

    for i in range(1, n):
        um = float(high[i] - high[i - 1])
        dm = float(low[i - 1] - low[i])
        up[i] = um if (um > dm and um > 0.0) else 0.0
        dn[i] = dm if (dm > um and dm > 0.0) else 0.0
        tr1 = float(high[i] - low[i])
        tr2 = abs(float(high[i] - close[i - 1]))
        tr3 = abs(float(low[i] - close[i - 1]))
        tr[i] = max(tr1, tr2, tr3)

    atr = tr[0]
    p_dm = up[0]
    m_dm = dn[0]
    adx_val = 0.0
    adx_init = False

    for i in range(1, n):
        atr = alpha * tr[i] + one_m * atr
        p_dm = alpha * up[i] + one_m * p_dm
        m_dm = alpha * dn[i] + one_m * m_dm
        if atr > 1e-12:
            pdi = 100.0 * (p_dm / atr)
            mdi = 100.0 * (m_dm / atr)
            denom = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / denom if denom > 1e-12 else 0.0
        else:
            dx = 0.0
        if not adx_init:
            adx_val = dx
            adx_init = True
        else:
            adx_val = alpha * dx + one_m * adx_val
        if i >= period:
            out[i] = adx_val
    return out


def _detect_causal_trendlines_for_stock(
    s_idx: int,
    valid_global_idx: np.ndarray,
    o_arr: np.ndarray,
    h_arr: np.ndarray,
    c_arr: np.ndarray,
    k: int,
    window: int = 120,
    min_span: int = 10,
    max_pivots: int = 6,
) -> List[Tuple]:
    """
    Strictly causal descending resistance trendline breakout detector.
    Zero look-ahead: a swing high at local bar p is ONLY confirmed at bar c = p + k.
    At bar i, eligible pivots are strictly p <= i - k and p >= i - window.
    """
    n = len(c_arr)
    if n < 2 * k + min_span + 2:
        return []

    # Step 1: Identify all swing highs p where H[p] == max(H[p-k : p+k+1]), H[p] > H[p-1], H[p] >= H[p+1].
    # Record them keyed by confirmation bar c = p + k (strictly causal!).
    pivots: List[int] = []
    events: List[Tuple] = []

    for i in range(2 * k, n):
        # Newly confirmed pivot at bar i is p_new = i - k
        p_new = i - k
        if p_new >= k:
            h_p = h_arr[p_new]
            if h_p > h_arr[p_new - 1] and h_p >= h_arr[p_new + 1]:
                # Check full symmetric window [p_new - k .. p_new + k] (ends at i, zero future!)
                if h_p >= np.max(h_arr[p_new - k : i + 1]):
                    pivots.append(p_new)

        # Bullish candle required for breakout confirmation
        if c_arr[i] <= o_arr[i]:
            continue

        # Gather eligible confirmed pivots strictly within [i - window, i - k]
        min_p = i - window
        # Prune old pivots from front? Keep list small by scanning from right
        elig: List[int] = []
        for idx_p in range(len(pivots) - 1, -1, -1):
            p_val = pivots[idx_p]
            if p_val < min_p:
                break
            elig.append(p_val)
            if len(elig) >= max_pivots:
                break
        if len(elig) < 2:
            continue
        elig.reverse()  # chronological order

        best_event = None
        best_score = (-1, -1)  # (touches, span)

        m_len = len(elig)
        for a in range(m_len - 1):
            p1 = elig[a]
            h1 = float(h_arr[p1])
            for b in range(a + 1, m_len):
                p2 = elig[b]
                if (p2 - p1) < min_span:
                    continue
                h2 = float(h_arr[p2])
                if h2 >= h1:
                    continue  # strictly descending resistance trendline

                slope = (h2 - h1) / float(p2 - p1)
                tl_i = h1 + slope * (i - p1)
                if tl_i <= 0.0:
                    continue
                # Breakout check at bar i: close[i] > tl_i and close[i-1] <= tl_{i-1}
                if c_arr[i] <= tl_i:
                    continue
                tl_prev = h1 + slope * (i - 1 - p1)
                if c_arr[i - 1] > tl_prev:
                    continue

                # Cleanliness check on strictly prior bars [p1+1 .. i-1]
                j_idx = np.arange(p1 + 1, i, dtype=np.float64)
                line_vals = h1 + slope * (j_idx - p1)
                if np.any(line_vals <= 0.0):
                    continue
                c_slice = c_arr[p1 + 1 : i]
                h_slice = h_arr[p1 + 1 : i]
                # No prior close breached > 0.5% above line, no prior high > 1.5% above line
                if np.max((c_slice - line_vals) / line_vals) > 0.005:
                    continue
                if np.max((h_slice - line_vals) / line_vals) > 0.015:
                    continue

                # Count additional touches within +/- 1.5% of line spaced >= 5 bars from p1, p2, and each other
                rel_h = np.abs(h_slice - line_vals) / line_vals
                touch_mask = rel_h <= 0.015
                touches = 2
                last_touch = p1
                if np.any(touch_mask):
                    cand_rel = np.flatnonzero(touch_mask)
                    for off in cand_rel:
                        bar_j = p1 + 1 + int(off)
                        if abs(bar_j - p1) < 5 or abs(bar_j - p2) < 5:
                            continue
                        if bar_j - last_touch >= 5:
                            touches += 1
                            last_touch = bar_j

                span = i - p1
                score = (touches, span)
                if score > best_score:
                    best_score = score
                    bo_pct = ((float(c_arr[i]) / tl_i) - 1.0) * 100.0
                    best_event = (
                        int(valid_global_idx[i]),
                        int(s_idx),
                        int(valid_global_idx[p1]),
                        int(valid_global_idx[p2]),
                        np.float32(h1),
                        np.float32(h2),
                        np.float32(tl_i),
                        np.uint8(min(touches, 255)),
                        np.int16(min(span, 32767)),
                        np.float32(bo_pct),
                    )

        if best_event is not None:
            events.append(best_event)

    return events


def _fetch_yahoo_splits(sym: str, period1: int, period2: int) -> List[Tuple[str, float, float]]:
    """Yahoo split/bonus events for an NSE symbol as (IST date, numerator, denominator)."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}.NS?period1={period1}"
           f"&period2={period2}&interval=1d&events=split")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8"))
        ev = d["chart"]["result"][0].get("events", {}).get("splits", {})
        out = []
        for ts, info in ev.items():
            dt_s = datetime.datetime.fromtimestamp(int(ts) + 19800, datetime.timezone.utc).strftime("%Y-%m-%d")
            out.append((dt_s, float(info["numerator"]), float(info["denominator"])))
        return out
    except Exception:
        return []


def load_warmup_rows(df_all: pd.DataFrame, fo_keys: Set[str]) -> Optional[pd.DataFrame]:
    """
    Unadjusted warm-up rows (before the main parquet) for F&O securities that were already trading on the
    main data's first days, converted into the main parquet's adjusted price space:
      adj = raw * adj_factor(first main row) * product of corporate-action factors at later warm-up ex-dates.
    Legacy bhavcopy PREVCLOSE is NOT adjusted on ex-dates, so ex-dates are found as large opening gaps and
    matched (+/-3 days) to Yahoo split/bonus events; an unmatched gap is applied as observed only beyond
    0.65x / 1.8x (demerger / rights, same rule as the main corporate-action pass), else treated as a real move.
    Rows are matched on the ISIN the stock traded under on its first main row, falling back to its symbol
    (covers an ISIN change during the warm-up year); ISIN matches win on duplicate dates.
    """
    if not os.path.exists(WARMUP_PARQUET):
        logger.info("No warm-up parquet at %s; building without warm-up history.", WARMUP_PARQUET)
        return None
    first_date = df_all["date"].min()
    w = pd.read_parquet(WARMUP_PARQUET)
    w["date"] = pd.to_datetime(w["date"])
    w = w[w["date"] < first_date].copy()
    w["symbol"] = w["symbol"].astype(str).str.strip().str.upper()
    if w.empty:
        return None

    fo_rows = df_all[df_all["security_key"].isin(fo_keys)].sort_values("date")
    first_rows = fo_rows.groupby("security_key", sort=False).head(1)
    latest_sym = fo_rows.groupby("security_key", sort=False)["symbol"].last().to_dict()
    by_isin = {k: g for k, g in w.groupby("isin", sort=False)}
    by_sym = {k: g for k, g in w.groupby("symbol", sort=False)}

    # Pass 1: per-security warm-up rows and candidate ex-dates
    staged: List[Tuple[Any, pd.DataFrame, np.ndarray, List[str]]] = []
    need_syms: Set[str] = set()
    for row in first_rows.itertuples(index=False):
        if (row.date - first_date).days > 10:
            continue  # listed after the main data began: no warm-up rows to attach
        parts = [g for g in (by_isin.get(row.isin), by_sym.get(row.symbol)) if g is not None]
        if not parts:
            continue
        sub = pd.concat(parts)
        sub = sub.assign(_pri=(sub["isin"] != row.isin).astype(int) * 2 + (sub["series"] != "EQ").astype(int))
        sub = sub.sort_values(["date", "_pri"]).drop_duplicates("date").reset_index(drop=True)
        if len(sub) < 20:
            continue
        close = sub["close"].to_numpy(dtype=np.float64)
        gap = np.ones(len(sub))
        gap[1:] = sub["open"].to_numpy(dtype=np.float64)[1:] / np.maximum(close[:-1], 1e-9)
        syms = list(dict.fromkeys([str(row.symbol), str(latest_sym.get(row.security_key, row.symbol))]
                                  + sub["symbol"].unique().tolist()))
        if ((gap < WARMUP_GAP_LO) | (gap > WARMUP_GAP_HI)).any():
            need_syms.update(syms)
        staged.append((row, sub, gap, syms))

    cache: Dict[str, List[Tuple[str, float, float]]] = {}
    if os.path.exists(WARMUP_SPLITS_CACHE_PATH):
        with open(WARMUP_SPLITS_CACHE_PATH, "r") as f:
            cache = json.load(f)
    missing = sorted(sym for sym in need_syms if sym not in cache)
    if missing:
        p1 = int(datetime.datetime.combine(w["date"].min().date() - datetime.timedelta(days=10),
                                           datetime.time(), datetime.timezone.utc).timestamp())
        p2 = int(datetime.datetime.combine(first_date.date() + datetime.timedelta(days=10),
                                           datetime.time(), datetime.timezone.utc).timestamp())
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for sym, ev in zip(missing, ex.map(lambda q: _fetch_yahoo_splits(q, p1, p2), missing)):
                cache[sym] = ev
        os.makedirs(os.path.dirname(WARMUP_SPLITS_CACHE_PATH), exist_ok=True)
        with open(WARMUP_SPLITS_CACHE_PATH, "w") as f:
            json.dump(cache, f)

    # Pass 2: factors and adjusted rows
    out: List[pd.DataFrame] = []
    applied: List[Tuple[str, str, float, str]] = []
    for row, sub, gap, syms in staged:
        n = len(sub)
        dates = sub["date"].dt.date.to_numpy()
        ratio = np.ones(n)  # ratio[i]: factor applied to every bar before i
        for i in np.flatnonzero((gap < WARMUP_GAP_LO) | (gap > WARMUP_GAP_HI)):
            found = None
            for sym in syms:
                for sp_dt, num, den in cache.get(sym, []):
                    if num > 0 and den > 0 and abs((datetime.date.fromisoformat(sp_dt) - dates[i]).days) <= 3:
                        found = den / num
                        break
                if found:
                    break
            if found is not None:
                ratio[i] = found
                applied.append((syms[0], str(dates[i]), round(found, 4), "split/bonus"))
            elif gap[i] < 0.65 or gap[i] > 1.8:
                ratio[i] = gap[i]
                applied.append((syms[0], str(dates[i]), round(float(gap[i]), 4), "observed"))
        after = np.ones(n)
        after[:-1] = np.cumprod(ratio[::-1])[::-1][1:]
        mult = float(row.adj_factor) * after
        close = sub["close"].to_numpy(dtype=np.float64)
        out.append(pd.DataFrame({
            "date": sub["date"].to_numpy(),
            "isin": sub["isin"].to_numpy(),
            "symbol": sub["symbol"].to_numpy(),
            "security_key": row.security_key,
            "close": close,
            "turnover": sub["turnover"].to_numpy(dtype=np.float64),
            "adj_open": sub["open"].to_numpy(dtype=np.float64) * mult,
            "adj_high": sub["high"].to_numpy(dtype=np.float64) * mult,
            "adj_low": sub["low"].to_numpy(dtype=np.float64) * mult,
            "adj_close": close * mult,
            "adj_volume": sub["volume"].to_numpy(dtype=np.float64) / mult,
        }))
    if not out:
        return None
    res = pd.concat(out, ignore_index=True)
    logger.info(
        "Warm-up history: %d rows for %d F&O securities (%s .. %s); corporate actions applied: %s",
        len(res), res["security_key"].nunique(), res["date"].min().date(), res["date"].max().date(), applied,
    )
    return res


def main(out_dir: Optional[str] = None):
    """Build the bundle into out_dir (default backend/data/backtest_bundle)."""
    global OUT_DIR
    if out_dir:
        OUT_DIR = os.path.abspath(out_dir)
    t0 = time.perf_counter()
    if not os.path.exists(PARQUET_ALL_EQ):
        raise FileNotFoundError(f"Missing {PARQUET_ALL_EQ}")

    logger.info("Loading %s ...", PARQUET_ALL_EQ)
    cols = [
        "date", "isin", "symbol", "security_key",
        "close", "prev_close", "turnover", "adj_factor",
        "adj_open", "adj_high", "adj_low", "adj_close", "adj_volume",
    ]
    df_all = pd.read_parquet(PARQUET_ALL_EQ, columns=cols)
    df_all["date"] = pd.to_datetime(df_all["date"])
    df_all["symbol"] = df_all["symbol"].astype(str).str.strip().str.upper()

    all_dates_ts = sorted(df_all["date"].unique())
    all_dates = [pd.Timestamp(d).date() for d in all_dates_ts]
    dates_str = [d.isoformat() for d in all_dates]
    T = len(all_dates)
    logger.info("Master calendar: %d trading dates (%s to %s)", T, dates_str[0], dates_str[-1])

    # Group trading dates by (year, month)
    months_map: Dict[Tuple[int, int], List[datetime.date]] = {}
    for d in all_dates:
        months_map.setdefault((d.year, d.month), []).append(d)
    sorted_months = sorted(months_map.keys())
    logger.info("Fetching official NSE F&O Bhavcopies for %d months...", len(sorted_months))

    fo_symbols_by_month: Dict[Tuple[int, int], Set[str]] = {}
    failed_months: List[Tuple[int, int]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(fetch_month_fo_symbols, ym, months_map[ym]) for ym in sorted_months]
        for fut in concurrent.futures.as_completed(futs):
            ym, syms, status = fut.result()
            if syms:
                fo_symbols_by_month[ym] = syms
            else:
                failed_months.append(ym)
                logger.warning("Failed to fetch F&O Bhavcopy for %04d-%02d", ym[0], ym[1])

    if failed_months:
        # Forward-fill from nearest prior valid month if any single month failed
        failed_months.sort()
        for ym in failed_months:
            prev_valid = [m for m in sorted(fo_symbols_by_month.keys()) if m < ym]
            if prev_valid:
                fo_symbols_by_month[ym] = set(fo_symbols_by_month[prev_valid[-1]])
                logger.warning("Forward-filled %04d-%02d F&O list from %04d-%02d", ym[0], ym[1], prev_valid[-1][0], prev_valid[-1][1])

    logger.info(
        "Official PIT F&O lists loaded for %d/%d months (avg %.1f stocks/month).",
        len(fo_symbols_by_month),
        len(sorted_months),
        np.mean([len(v) for v in fo_symbols_by_month.values()]),
    )

    # Map (year, month, symbol) -> security_key using equity rows in that exact month (handles renames cleanly!)
    df_all["ym_int"] = df_all["date"].dt.year * 100 + df_all["date"].dt.month
    sym_month_to_key: Dict[Tuple[int, str], str] = {}
    for (ym_i, sym), grp in df_all.groupby(["ym_int", "symbol"], sort=False)["security_key"]:
        sym_month_to_key[(int(ym_i), str(sym))] = str(grp.iloc[0])

    # Fallback global symbol -> most frequent security_key
    global_sym_to_key = (
        df_all.groupby("symbol")["security_key"]
        .agg(lambda s: s.value_counts().index[0])
        .to_dict()
    )

    fo_keys_by_month: Dict[Tuple[int, int], Set[str]] = {}
    all_fo_keys: Set[str] = set()
    unmapped_examples: Set[str] = set()

    for ym, syms in fo_symbols_by_month.items():
        ym_i = ym[0] * 100 + ym[1]
        kset: Set[str] = set()
        for sym in syms:
            sk = sym_month_to_key.get((ym_i, sym)) or global_sym_to_key.get(sym)
            if sk:
                kset.add(sk)
                all_fo_keys.add(sk)
            else:
                unmapped_examples.add(sym)
        fo_keys_by_month[ym] = kset

    if unmapped_examples:
        logger.info("Unmapped F&O symbols (e.g. index/ETF/non-EQ): %d sample=%s", len(unmapped_examples), sorted(unmapped_examples)[:10])

    logger.info("Ranking the point-in-time Top %d by traded value for %d months...", TOP500_SIZE, len(sorted_months))
    top500_keys_by_month = compute_top500_by_month(df_all, sorted_months, months_map)
    all_top500_keys: Set[str] = set().union(*top500_keys_by_month.values()) if top500_keys_by_month else set()

    # F&O names keep columns 0..n_fo-1 in the same order as before, so F&O-only runs can slice them off
    # unchanged; Top-500 names that were never in F&O follow.
    security_keys = sorted(all_fo_keys) + sorted(all_top500_keys - all_fo_keys)
    n_fo_cols = len(all_fo_keys)
    all_keys: Set[str] = set(security_keys)
    N = len(security_keys)
    key_to_col = {k: i for i, k in enumerate(security_keys)}
    logger.info("Securities: %d F&O + %d more from the Top %d = %d columns",
                n_fo_cols, N - n_fo_cols, TOP500_SIZE, N)

    # Filter all-equities parquet to our N security_keys (retaining FULL history before/after membership!)
    df_fo = df_all[df_all["security_key"].isin(all_keys)].copy()
    df_fo.sort_values(["security_key", "date"], inplace=True)
    # Deduplicate if any (security_key, date) has >1 row (keep highest turnover)
    df_fo = df_fo.sort_values("turnover", ascending=False).drop_duplicates(["security_key", "date"]).sort_values(["security_key", "date"])

    # Prepend non-tradable warm-up history (if fetched) and extend the calendar backwards
    first_tradable_date = all_dates[0]
    df_warm = load_warmup_rows(df_all, all_keys)
    if df_warm is not None and not df_warm.empty:
        warm_dates = sorted(set(pd.to_datetime(df_warm["date"]).unique()))
        all_dates_ts = sorted(set(warm_dates) | set(all_dates_ts))
        all_dates = [pd.Timestamp(d).date() for d in all_dates_ts]
        dates_str = [d.isoformat() for d in all_dates]
        T = len(all_dates)
        df_fo = pd.concat([df_warm[df_fo.columns.intersection(df_warm.columns)], df_fo], ignore_index=True)
        df_fo.sort_values(["security_key", "date"], inplace=True)
    first_tradable_idx = all_dates.index(first_tradable_date)
    date_to_row = {d: i for i, d in enumerate(all_dates_ts)}
    logger.info("Calendar: %d dates (%s .. %s); first tradable date %s (row %d)",
                T, dates_str[0], dates_str[-1], dates_str[first_tradable_idx], first_tradable_idx)

    # Allocate dense (T, N) arrays
    raw_close = np.full((T, N), np.nan, dtype=np.float32)
    adj_open = np.full((T, N), np.nan, dtype=np.float32)
    adj_high = np.full((T, N), np.nan, dtype=np.float32)
    adj_low = np.full((T, N), np.nan, dtype=np.float32)
    adj_close = np.full((T, N), np.nan, dtype=np.float32)
    adj_volume = np.full((T, N), np.nan, dtype=np.float32)
    turnover = np.full((T, N), np.nan, dtype=np.float32)

    r_idx = df_fo["date"].map(date_to_row).to_numpy(dtype=np.int32)
    c_idx = df_fo["security_key"].map(key_to_col).to_numpy(dtype=np.int32)

    raw_close[r_idx, c_idx] = df_fo["close"].to_numpy(dtype=np.float32)
    adj_open[r_idx, c_idx] = df_fo["adj_open"].to_numpy(dtype=np.float32)
    adj_high[r_idx, c_idx] = df_fo["adj_high"].to_numpy(dtype=np.float32)
    adj_low[r_idx, c_idx] = df_fo["adj_low"].to_numpy(dtype=np.float32)
    adj_close[r_idx, c_idx] = df_fo["adj_close"].to_numpy(dtype=np.float32)
    adj_volume[r_idx, c_idx] = df_fo["adj_volume"].to_numpy(dtype=np.float32)
    turnover[r_idx, c_idx] = df_fo["turnover"].to_numpy(dtype=np.float32)

    valid = (
        np.isfinite(adj_close) & (adj_close > 0) &
        np.isfinite(adj_open) & (adj_open > 0) &
        np.isfinite(adj_high) & (adj_high > 0) &
        np.isfinite(adj_low) & (adj_low > 0)
    ).astype(np.uint8)

    # Build in_fo_pit[T, N] uint8 mask
    in_fo_pit = np.zeros((T, N), dtype=np.uint8)
    for t_i, dt in enumerate(all_dates):
        kset = fo_keys_by_month.get((dt.year, dt.month), set())
        for sk in kset:
            col = key_to_col.get(sk)
            if col is not None and valid[t_i, col] == 1:
                in_fo_pit[t_i, col] = 1

    in_top500_pit = np.zeros((T, N), dtype=np.uint8)
    for t_i, dt in enumerate(all_dates):
        for sk in top500_keys_by_month.get((dt.year, dt.month), ()):
            col = key_to_col.get(sk)
            if col is not None and valid[t_i, col] == 1:
                in_top500_pit[t_i, col] = 1

    # Stock-futures lot size (unadjusted shares) for every day of a month the stock is in the F&O list
    month_lots, lots_exact_from = load_month_lots(sorted_months)
    lot_size = np.full((T, N), np.nan, dtype=np.float32)
    lot_missing = 0
    for t_i, dt in enumerate(all_dates):
        ym = (dt.year, dt.month)
        if ym not in fo_keys_by_month:
            continue
        ym_i = dt.year * 100 + dt.month
        lots = month_lots.get(ym, {})
        for sym, lot in lots.items():
            sk = sym_month_to_key.get((ym_i, sym)) or global_sym_to_key.get(sym)
            col = key_to_col.get(sk) if sk else None
            if col is not None and col < n_fo_cols:
                lot_size[t_i, col] = lot
    lot_missing = int(((in_fo_pit == 1) & ~np.isfinite(lot_size)).sum())
    logger.info("Lot sizes: exact from %s, estimated before; F&O stock-days without a lot: %d",
                lots_exact_from, lot_missing)

    # Latest symbol & symbol history per security_key
    latest_symbols: List[str] = []
    all_symbols_map: Dict[str, List[str]] = {}
    grp_sym = df_fo.groupby("security_key", sort=False)["symbol"]
    sym_last_dict = grp_sym.last().to_dict()
    sym_uniq_dict = grp_sym.unique().to_dict()
    for sk in security_keys:
        latest_symbols.append(str(sym_last_dict.get(sk, sk)))
        all_symbols_map[sk] = [str(x) for x in sym_uniq_dict.get(sk, [sk])]

    # Fetch NIFTY 50 benchmark
    nifty50_close = fetch_nifty50_benchmark(dates_str)

    # Corporate action (unadjusted split / bonus / demerger) backward adjustment pass
    # Preserves raw_close untouched for split-bias-free min_price filtering.
    logger.info("Auditing & backward-adjusting any unadjusted splits/bonuses/demergers...")
    flagged_syms: Set[str] = set()
    flagged_events: List[Tuple[int, int, float]] = []  # (s_idx, t_idx, ratio)
    for s in range(N):
        v_idx = np.flatnonzero(valid[:, s])
        if len(v_idx) < 2:
            continue
        ratios = adj_open[v_idx[1:], s] / np.maximum(adj_close[v_idx[:-1], s], 1e-6)
        for b in np.flatnonzero((ratios < 0.65) | (ratios > 1.8)):
            t_cur = int(v_idx[b + 1])
            flagged_events.append((s, t_cur, float(ratios[b])))
            flagged_syms.add(latest_symbols[s])

    splits_cache: Dict[str, List[Tuple[str, float, float]]] = {}
    if os.path.exists(SPLITS_CACHE_PATH):
        try:
            with open(SPLITS_CACHE_PATH, "r") as f:
                splits_cache = json.load(f)
        except Exception:
            splits_cache = {}

    missing_sp_syms = sorted(sym for sym in flagged_syms if sym not in splits_cache)
    if missing_sp_syms:
        def _fetch_yf_splits(sym: str) -> Tuple[str, List[Tuple[str, float, float]]]:
            p1 = int(datetime.datetime.combine(all_dates[0], datetime.time(), datetime.timezone.utc).timestamp())
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}.NS?period1={p1}&period2=1800000000&interval=1d&events=split"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    d = json.loads(r.read().decode("utf-8"))
                ev = d["chart"]["result"][0].get("events", {}).get("splits", {})
                out = []
                for ts, info in ev.items():
                    dt_s = datetime.datetime.fromtimestamp(int(ts) + 19800, datetime.timezone.utc).strftime("%Y-%m-%d")
                    out.append((dt_s, float(info["numerator"]), float(info["denominator"])))
                return sym, out
            except Exception:
                return sym, []

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for sym, sp_list in ex.map(_fetch_yf_splits, missing_sp_syms):
                splits_cache[sym] = sp_list
        with open(SPLITS_CACHE_PATH, "w") as f:
            json.dump(splits_cache, f)

    adj_applied_splits = 0
    adj_applied_demergers = 0
    for s, t_cur, obs_ratio in flagged_events:
        sym = latest_symbols[s]
        dt_cur = all_dates[t_cur]
        factor = None
        for sp_dt_str, num, den in splits_cache.get(sym, []):
            sp_dt = datetime.date.fromisoformat(sp_dt_str)
            if abs((sp_dt - dt_cur).days) <= 3 and num > 0 and den > 0:
                factor = den / num
                adj_applied_splits += 1
                break
        if factor is not None and not (WARMUP_GAP_LO <= obs_ratio / factor <= WARMUP_GAP_HI):
            # Yahoo lists only part of a combined event (e.g. BAJAJFINSV 2022-09-13: 1:5 split + 1:1 bonus,
            # Yahoo has only the 5:1 split). Applying it alone leaves a fake 50% crash in the adjusted series.
            # Treat the leftover as a bonus a:b (factor b/(a+b)) and snap to the nearest standard ratio;
            # if none is close, fall back to the whole observed gap.
            residual = obs_ratio / factor
            best = min(BONUS_FACTORS, key=lambda b: abs(np.log(residual / b)))
            if abs(np.log(residual / best)) <= np.log(1.15):
                new_factor = factor * best
                how = f"split {factor:.4f} x bonus {best:.4f}"
            else:
                new_factor = None
                how = "observed gap"
                adj_applied_splits -= 1
            logger.info(
                "Corporate action %s %s: Yahoo factor %.4f disagrees with observed gap %.4f; using %s.",
                sym, dt_cur, factor, obs_ratio, how,
            )
            factor = new_factor
        if factor is None:
            factor = obs_ratio
            adj_applied_demergers += 1
        # Backward-adjust all bars strictly prior to ex-date t_cur
        adj_open[:t_cur, s] *= factor
        adj_high[:t_cur, s] *= factor
        adj_low[:t_cur, s] *= factor
        adj_close[:t_cur, s] *= factor
        adj_volume[:t_cur, s] /= factor

    logger.info(
        "Applied corporate-action backward adjustments: %d official splits/bonuses + %d demergers/rights.",
        adj_applied_splits,
        adj_applied_demergers,
    )

    # Fetch pre-2020 monthly ATH via batched yfinance.download for stocks trading at start of 2020
    logger.info("Fetching pre-2020 historical ATH for F&O stocks (cached)...")
    pre2020_cache: Dict[str, Dict[str, float]] = {}
    if os.path.exists(PRE2020_ATH_CACHE_PATH):
        try:
            with open(PRE2020_ATH_CACHE_PATH, "r") as f:
                pre2020_cache = json.load(f)
        except Exception:
            pre2020_cache = {}

    # Identify symbols trading near Jan 2020 (first valid bar <= 20) that aren't cached yet
    pre2020_candidates: List[str] = []
    for s in range(N):
        v_idx = np.flatnonzero(valid[:, s])
        if len(v_idx) > 0 and int(v_idx[0]) <= first_tradable_idx + 20:
            sym = latest_symbols[s]
            if sym not in pre2020_cache:
                pre2020_candidates.append(sym)

    if pre2020_candidates:
        import yfinance as yf
        batch_sz = 60
        for b0 in range(0, len(pre2020_candidates), batch_sz):
            batch = pre2020_candidates[b0 : b0 + batch_sz]
            tickers = [f"{sym}.NS" for sym in batch]
            try:
                ydf = yf.download(
                    tickers,
                    start="1995-01-01",
                    end="2020-01-01",
                    interval="1mo",
                    auto_adjust=False,
                    group_by="ticker",
                    progress=False,
                    threads=True,
                )
                for sym in batch:
                    col = f"{sym}.NS"
                    try:
                        sub = ydf[col] if len(batch) > 1 else ydf
                        sub = sub.dropna(subset=["High", "Close"])
                        if not sub.empty:
                            pre2020_cache[sym] = {
                                "yf_pre_ath": float(sub["High"].max()),
                                "yf_dec19_close": float(sub["Close"].iloc[-1]),
                            }
                        else:
                            pre2020_cache[sym] = {}
                    except Exception:
                        pre2020_cache[sym] = {}
            except Exception as e:
                logger.warning("yfinance batch %d failed: %s", b0, e)
        with open(PRE2020_ATH_CACHE_PATH, "w") as f:
            json.dump(pre2020_cache, f)

    pre2020_ath_seeded = 0

    # Precompute strictly causal technical feature matrices
    logger.info("Computing strictly causal technical features & indicators for %d securities...", N)
    prior_highs = {L: np.full((T, N), np.nan, dtype=np.float32) for L in (20, 50, 63, 126, 252)}
    prior_high_ath = np.full((T, N), np.nan, dtype=np.float32)
    ema_10 = np.full((T, N), np.nan, dtype=np.float32)
    ema_21 = np.full((T, N), np.nan, dtype=np.float32)
    ema_50 = np.full((T, N), np.nan, dtype=np.float32)
    ema_63 = np.full((T, N), np.nan, dtype=np.float32)
    sma_200 = np.full((T, N), np.nan, dtype=np.float32)
    vol_sma_20 = np.full((T, N), np.nan, dtype=np.float32)
    turnover_med_20 = np.full((T, N), np.nan, dtype=np.float32)
    adx_14 = np.full((T, N), np.nan, dtype=np.float32)
    rs_raw_63 = np.full((T, N), np.nan, dtype=np.float32)
    rsi_14 = np.full((T, N), np.nan, dtype=np.float32)
    sma_20 = np.full((T, N), np.nan, dtype=np.float32)
    vol_sma_10 = np.full((T, N), np.nan, dtype=np.float32)

    last_valid_idx = np.full(N, -1, dtype=np.int32)
    first_valid_idx = np.full(N, -1, dtype=np.int32)

    # Benchmark 63-day return ratio aligned to global calendar
    bench_ret_63 = np.full(T, np.nan, dtype=np.float64)
    bench_ret_63[63:] = nifty50_close[63:].astype(np.float64) / np.maximum(nifty50_close[:-63].astype(np.float64), 1e-6)

    tl_events_by_k: Dict[int, List[Tuple]] = {3: [], 5: [], 8: []}

    for s in range(N):
        v_idx = np.flatnonzero(valid[:, s])
        m = len(v_idx)
        if m == 0:
            continue
        first_valid_idx[s] = int(v_idx[0])
        last_valid_idx[s] = int(v_idx[-1])

        o_v = adj_open[v_idx, s]
        h_v = adj_high[v_idx, s]
        l_v = adj_low[v_idx, s]
        c_v = adj_close[v_idx, s]
        vol_v = np.nan_to_num(adj_volume[v_idx, s], nan=0.0)
        to_v = np.nan_to_num(turnover[v_idx, s], nan=0.0)

        # Strictly prior highs [i-L : i] excluding bar i
        h_ser = pd.Series(h_v)
        for L, mat in prior_highs.items():
            if m > L:
                rh = h_ser.rolling(L, min_periods=L).max().shift(1).to_numpy(dtype=np.float32)
                mat[v_idx, s] = rh

        # Prior ATH: seeded with true pre-2020 ATH (scaled into adj_high space) when available,
        # strictly excluding bar t; post-2020 IPOs use expanding max shifted by 1 (min 60 bars).
        sym_s = latest_symbols[s]
        pre_info = pre2020_cache.get(sym_s) or {}
        # j0: this stock's first bar inside the tradable window. The Yahoo pre-2020 ATH covers every bar
        # before it, so warm-up bars get no ATH value (they are never traded) and bar j0 is seeded with it.
        j0 = int(np.searchsorted(v_idx, first_tradable_idx))
        if (int(v_idx[0]) <= first_tradable_idx + 20 and j0 < m
                and pre_info.get("yf_pre_ath", 0.0) > 0.0 and pre_info.get("yf_dec19_close", 0.0) > 0.0):
            # Scale Yahoo's Dec-2019 close onto our adjusted close of the last bar before the window
            ref_close = float(c_v[j0 - 1]) if j0 > 0 else float(c_v[0])
            scale = ref_close / float(pre_info["yf_dec19_close"])
            if 0.02 <= scale <= 50.0:
                pre_ath_adj = float(pre_info["yf_pre_ath"]) * scale
                cum_h = np.maximum.accumulate(np.maximum(h_v[j0:].astype(np.float64), pre_ath_adj))
                ath_arr = np.full(m, np.nan, dtype=np.float32)
                ath_arr[j0] = np.float32(pre_ath_adj)
                if m > 1:
                    ath_arr[j0 + 1:] = cum_h[:-1].astype(np.float32)
                prior_high_ath[v_idx, s] = ath_arr
                pre2020_ath_seeded += 1
            elif m > 60:
                prior_high_ath[v_idx, s] = h_ser.expanding(min_periods=60).max().shift(1).to_numpy(dtype=np.float32)
        elif m > 60:
            ath = h_ser.expanding(min_periods=60).max().shift(1).to_numpy(dtype=np.float32)
            prior_high_ath[v_idx, s] = ath

        # EMAs & SMA200
        ema_10[v_idx, s] = _compute_ema_1d(c_v, 10)
        ema_21[v_idx, s] = _compute_ema_1d(c_v, 21)
        ema_50[v_idx, s] = _compute_ema_1d(c_v, 50)
        ema_63[v_idx, s] = _compute_ema_1d(c_v, 63)
        if m >= 200:
            sma_200[v_idx, s] = pd.Series(c_v).rolling(200, min_periods=200).mean().to_numpy(dtype=np.float32)

        # Strictly prior 20-bar volume SMA and turnover median [i-20 : i] excluding bar i
        if m > 20:
            vol_sma_20[v_idx, s] = pd.Series(vol_v).rolling(20, min_periods=20).mean().shift(1).to_numpy(dtype=np.float32)
            turnover_med_20[v_idx, s] = pd.Series(to_v).rolling(20, min_periods=20).median().shift(1).to_numpy(dtype=np.float32)

        # Wilder's ADX(14)
        adx_14[v_idx, s] = _compute_adx_1d(h_v, l_v, c_v, period=14)

        # Scanner-screen indicators: RSI(14), SMA(20) of close, and the prior 10-bar volume average
        # (bar i excluded) behind the scanner's "relative volume (10 days)"
        rsi_14[v_idx, s] = _compute_rsi_1d(c_v, 14)
        if m >= 20:
            sma_20[v_idx, s] = pd.Series(c_v).rolling(20, min_periods=20).mean().to_numpy(dtype=np.float32)
        if m > 10:
            vol_sma_10[v_idx, s] = pd.Series(vol_v).rolling(10, min_periods=10).mean().shift(1).to_numpy(dtype=np.float32)

        # 63-bar Relative Strength ratio vs NIFTY 50
        if m > 63:
            stk_ret = c_v[63:].astype(np.float64) / np.maximum(c_v[:-63].astype(np.float64), 1e-6)
            b_ret = bench_ret_63[v_idx[63:]]
            rs_vals = np.where(np.isfinite(b_ret) & (b_ret > 0), stk_ret / b_ret, np.nan)
            rs_raw_63[v_idx[63:], s] = rs_vals.astype(np.float32)

        # Strictly causal trendline breakouts for k in {3, 5, 8}, W=120
        for k in (3, 5, 8):
            ev = _detect_causal_trendlines_for_stock(s, v_idx, o_v, h_v, c_v, k=k, window=120)
            if ev:
                tl_events_by_k[k].extend(ev)

    # Cross-sectional RS percentile rank (0..100) strictly within active PIT F&O stocks on each day t
    logger.info("Computing cross-sectional PIT RS(63) percentile ranks...")
    def _xs_rank(member: np.ndarray) -> np.ndarray:
        out = np.full((T, N), np.nan, dtype=np.float32)
        for t_i in range(T):
            idx = np.flatnonzero((member[t_i] == 1) & np.isfinite(rs_raw_63[t_i]))
            cnt = len(idx)
            if cnt < 5:
                continue
            order = np.argsort(rs_raw_63[t_i, idx], kind="mergesort")
            ranks = np.empty(cnt, dtype=np.float32)
            ranks[order] = np.linspace(0.0, 100.0, cnt, dtype=np.float32)
            out[t_i, idx] = ranks
        return out

    rs_rank_63 = _xs_rank(in_fo_pit)            # ranked among that day's F&O stocks
    rs_rank_63_t500 = _xs_rank(in_top500_pit)   # ranked among that day's Top 500

    # Save all arrays to OUT_DIR
    os.makedirs(OUT_DIR, exist_ok=True)
    arrays_to_save = {
        "raw_close.npy": raw_close,
        "adj_open.npy": adj_open,
        "adj_high.npy": adj_high,
        "adj_low.npy": adj_low,
        "adj_close.npy": adj_close,
        "adj_volume.npy": adj_volume,
        "turnover.npy": turnover,
        "prior_high_20.npy": prior_highs[20],
        "prior_high_50.npy": prior_highs[50],
        "prior_high_63.npy": prior_highs[63],
        "prior_high_126.npy": prior_highs[126],
        "prior_high_252.npy": prior_highs[252],
        "prior_high_ath.npy": prior_high_ath,
        "ema_10.npy": ema_10,
        "ema_21.npy": ema_21,
        "ema_50.npy": ema_50,
        "ema_63.npy": ema_63,
        "sma_200.npy": sma_200,
        "vol_sma_20.npy": vol_sma_20,
        "turnover_med_20.npy": turnover_med_20,
        "adx_14.npy": adx_14,
        "rs_rank_63.npy": rs_rank_63,
        "rs_rank_63_t500.npy": rs_rank_63_t500,
        "in_top500_pit.npy": in_top500_pit,
        "lot_size.npy": lot_size,
        "rsi_14.npy": rsi_14,
        "sma_20.npy": sma_20,
        "vol_sma_10.npy": vol_sma_10,
        "in_fo_pit.npy": in_fo_pit,
        "valid.npy": valid,
    }
    for fname, arr in arrays_to_save.items():
        np.save(os.path.join(OUT_DIR, fname), arr)

    tl_counts = {}
    for k in (3, 5, 8):
        ev_list = tl_events_by_k[k]
        ev_list.sort(key=lambda x: (x[0], x[1]))
        ev_arr = np.array(ev_list, dtype=TL_EVENT_DTYPE)
        np.save(os.path.join(OUT_DIR, f"tl_events_k{k}_w120.npy"), ev_arr)
        tl_counts[f"k{k}"] = int(len(ev_arr))

    # Identify delisted/merged stocks (stopped trading >= 5 trading days before dataset end)
    is_delisted = [bool(last_valid_idx[s] < T - 5) for s in range(N)]
    delisted_count = sum(is_delisted)

    # Check notable merged/dropped F&O names for verification
    notable = ["HDFC", "MINDTREE", "ZEEL", "IDFC", "LTI", "PVR", "IBULHSGFIN"]
    all_sym_flat = {sym for syms in all_symbols_map.values() for sym in syms}
    notable_present = [s for s in notable if s in all_sym_flat]

    meta = {
        "dataset_version": f"pit_{dates_str[first_tradable_idx]}_{dates_str[-1]}_v3_fo_top{TOP500_SIZE}"
                           + (f"_warmup{dates_str[0][:4]}" if first_tradable_idx > 0 else ""),
        "n_fo_cols": int(n_fo_cols),
        "universes": {
            "NIFTY_FO_PIT": {"columns": int(n_fo_cols), "membership": "in_fo_pit"},
            "TOP500_PIT": {"columns": int(N), "membership": "in_top500_pit", "size": TOP500_SIZE,
                           "window_sessions": TOP500_WINDOW, "min_days": TOP500_MIN_DAYS},
        },
        "lots_exact_from": lots_exact_from,
        "fo_stock_days_without_lot": lot_missing,
        "first_tradable_idx": int(first_tradable_idx),
        "history_start_date": dates_str[0],
        "universe": "NIFTY_FO_PIT+TOP500_PIT",
        "built_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "num_dates": T,
        "num_securities": N,
        "start_date": dates_str[first_tradable_idx],
        "end_date": dates_str[-1],
        "delisted_or_merged_count": delisted_count,
        "pre_2020_ath_seeded_count": pre2020_ath_seeded,
        "notable_historical_fo_present": notable_present,
        "tl_event_counts": tl_counts,
        "dates": dates_str,
        "security_keys": security_keys,
        "symbols": latest_symbols,
        "all_symbols_by_key": all_symbols_map,
        "first_valid_idx": [int(x) for x in first_valid_idx],
        "last_valid_idx": [int(x) for x in last_valid_idx],
        "is_delisted": is_delisted,
        "nifty50_close": [round(float(x), 2) for x in nifty50_close],
        "nifty50_filled_dates": list(NIFTY50_FILLED_DATES),
    }
    with open(os.path.join(OUT_DIR, "meta.json"), "w") as f:
        json.dump(meta, f, separators=(",", ":"))

    # Phase 2 indicators (ATR, Supertrend, VCP, Bollinger squeeze) are derived from the arrays above.
    # Rebuilding them here keeps their dates and stocks in step with the rest of the bundle.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from augment_phase2_indicators import augment_bundle
    augment_bundle(OUT_DIR)

    total_bytes = sum(
        os.path.getsize(os.path.join(OUT_DIR, fn))
        for fn in os.listdir(OUT_DIR)
        if os.path.isfile(os.path.join(OUT_DIR, fn))
    )
    elapsed = time.perf_counter() - t0
    logger.info(
        "DONE in %.1fs! Bundle at %s | Shape=(%d, %d) | Disk=%.2f MB | Delisted/Merged=%d | Notable=%s | TL events=%s",
        elapsed, OUT_DIR, T, N, total_bytes / (1024 * 1024), delisted_count, notable_present, tl_counts,
    )


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Build the point-in-time backtest bundle from the NSE parquet.")
    ap.add_argument("--out", default=None, help="Output folder (default: backend/data/backtest_bundle)")
    main(ap.parse_args().out)
