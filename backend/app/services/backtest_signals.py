"""
Live / Daily EOD Signal Scanner & Alert Dispatcher for Saved Backtest Strategies.

Covers the Nifty F&O universe in one batched TradingView Scanner HTTP call (~350 ms, <2 MB RAM)
supplemented with mmapped BacktestStore levels (pre-2020 ATH highs, EMA 63, causal resistance
trendlines) so live signals match the backtester's exact rules with zero extra RAM overhead on EC2.

Two signal buckets per strategy:
  1. triggered  — Stocks meeting the strategy's entry + filter rules on the latest bar
                  (Next Open: buy at tomorrow's 9:15 AM open; Buy Stop: broke out today).
  2. watchlist  — Stocks within 3.5% below their breakout/HPS trigger level, ready for
                  resting Buy-Stop / GTT orders before 9:15 AM.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.entities import BacktestStrategy, StrategySignalLog, User
from app.schemas.backtest import BacktestRunRequest
from app.services.backtest_engine import (
    QUICK_LEVELS, STAGE2_MIN_RS, STAGE2_SLOPE_BARS, BacktestStore, get_store, quick_setup_level, quick_setup_mask,
)
from app.schemas.backtest import MA_LABELS
from app.services import nse_calendar
from app.services.backtest_indicators import QUICK_NAMES, phase2_last_two, quick_live_today
from app.services.telegram_service import TelegramAlertService

logger = logging.getLogger("backtest_signals")

IST = nse_calendar.IST
TV_SCAN_URL = "https://scanner.tradingview.com/india/scan"
TV_COLUMNS = [
    "open",
    "high",
    "low",
    "close",
    "volume",
    "change",
    "SMA200",
    "EMA50",
    "EMA20",
    "ADX",
    "RSI",
    "High.All",
    "price_52_week_high",
    "High.6M",
    "High.3M",
    "High.1M",
    "average_volume_30d_calc",
    "Value.Traded",
    "Perf.3M",
]

_SNAPSHOT_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_SNAPSHOT_TTL_SECS = 300.0  # 5 minutes
_HIST_BARS = 600            # bars of stored history replayed to compute today's ATR / Supertrend / Bollinger exactly

# NSE trading holidays (weekdays). Used to tell whether the stored price history reaches the previous session.
# Add each new year's list when NSE publishes it.
# Setups and filters whose live values are rolled forward from the stored history (they need it to be current)
_HISTORY_PATTERNS = {"hps_alpha", "trendline_breakout", "ema_pullback", "vcp_breakout", "supertrend_flip", "bb_squeeze",
                     *QUICK_LEVELS}


def _is_session(d, extra=None) -> bool:
    return nse_calendar.is_session(d, extra)


def _live_session_date(now_ist: datetime, extra=None):
    return nse_calendar.live_session_date(now_ist, extra)


def bundle_alignment(store: BacktestStore, now_ist: Optional[datetime] = None) -> Dict[str, Any]:
    """
    How the stored history lines up with the live session:
      append   - history ends on the previous session: today's live bar is appended to it
      same_day - history already includes today's session: live values are compared with the bar before it
      stale    - one or more sessions are missing: history-based signals would be computed on old data
    """
    now_ist = now_ist or datetime.now(IST)
    known = set(store.meta.get("known_holidays") or ())
    live = _live_session_date(now_ist, known)
    last = datetime.fromisoformat(store.dates[-1]).date()
    if last == live:
        mode, base_t = "same_day", store.T - 2
    elif last > live:
        mode, base_t = "stale", store.T - 1
    else:
        d, missing = last + timedelta(days=1), []
        while d < live:
            if _is_session(d, known):
                missing.append(d.isoformat())
            d += timedelta(days=1)
        mode, base_t = ("stale" if missing else "append"), store.T - 1
    return {"mode": mode, "base_t": base_t, "bundle_last_date": store.dates[-1], "live_session_date": live.isoformat()}


def ensure_strategy_alert_columns(db: Session) -> None:
    """Safely adds alert columns to existing SQLite backtest_strategies tables if missing."""
    try:
        cols = {
            row[1]
            for row in db.execute(text("PRAGMA table_info(backtest_strategies)")).fetchall()
        }
        alters = [
            ("alert_enabled", "ALTER TABLE backtest_strategies ADD COLUMN alert_enabled BOOLEAN NOT NULL DEFAULT 0"),
            ("alert_telegram", "ALTER TABLE backtest_strategies ADD COLUMN alert_telegram BOOLEAN NOT NULL DEFAULT 1"),
            ("alert_email", "ALTER TABLE backtest_strategies ADD COLUMN alert_email BOOLEAN NOT NULL DEFAULT 1"),
            ("last_alert_date", "ALTER TABLE backtest_strategies ADD COLUMN last_alert_date VARCHAR(10)"),
        ]
        changed = False
        for col_name, ddl in alters:
            if cols and col_name not in cols:
                db.execute(text(ddl))
                changed = True
        if changed:
            db.commit()
    except Exception as e:
        logger.warning(f"ensure_strategy_alert_columns skipped: {e}")


def _active_fo_symbols_and_refs(store: BacktestStore, base_t: Optional[int] = None) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
    """
    Returns the active Nifty F&O symbol list from the latest bundle bar along with
    per-symbol reference levels from the mmapped arrays (ATH, EMA 63, causal trendline).
    """
    last_t = store.T - 1
    b = last_t if base_t is None else int(base_t)   # the bar before the live session
    A = store.arrays
    in_fo_arr = A.get("in_fo_pit")
    prior_ath_arr = A.get("prior_high_ath")
    valid_arr = A["valid"]

    def at(name: str, t: int, col: int) -> float:
        arr = A.get(name)
        if arr is None or t < 0:
            return float("nan")
        return float(arr[t, col])

    symbols: List[str] = []
    refs: Dict[str, Dict[str, Any]] = {}

    for col_idx, raw_sym in enumerate(store.symbols):
        if in_fo_arr is not None and not bool(in_fo_arr[last_t, col_idx]):
            continue
        if store.is_delisted[col_idx]:
            continue
        sym = str(raw_sym or "").upper()
        if not sym:
            continue
        symbols.append(sym)

        def z(x: float) -> float:
            return x if np.isfinite(x) else 0.0

        v_idx = np.flatnonzero(np.asarray(valid_arr[: b + 1, col_idx]) == 1)[-_HIST_BARS:]
        hist = None
        if len(v_idx) >= 60:
            hist = tuple(
                np.asarray(A[nm][v_idx, col_idx], dtype=np.float64)
                for nm in ("adj_high", "adj_low", "adj_close", "adj_volume")
            )

        tl_levels: Dict[str, float] = {}
        for pk in (3, 5, 8):
            tl_val = _latest_causal_trendline_level(store, col_idx, pk)
            if tl_val:
                tl_levels[str(pk)] = tl_val

        refs[sym] = {
            "store_ath": z(at("prior_high_ath", last_t, col_idx)) if prior_ath_arr is not None else 0.0,
            "store_ema10": z(at("ema_10", b, col_idx)),
            "store_ema21": z(at("ema_21", b, col_idx)),
            "store_ema50": z(at("ema_50", b, col_idx)),
            "store_ema63": z(at("ema_63", b, col_idx)),
            "store_close": z(at("adj_close", b, col_idx)),
            # 200-day SMA 20 sessions before the live session (Stage-2 "rising" test)
            "sma200_back": z(at("sma_200", b + 1 - STAGE2_SLOPE_BARS, col_idx)),
            "hist": hist,
            "tl_levels": tl_levels,
            # The 7 stored sessions up to b (calendar rows, as the backtest reads them) for the quick setups
            "quick_hist": (
                {nm: [float(A[nm][t, col_idx]) for t in range(b - 6, b + 1)] for nm in QUICK_NAMES if nm in A}
                if b >= 6 else None
            ),
        }
    return sorted(set(symbols)), refs


def _latest_causal_trendline_points(
    store: BacktestStore, col_idx: int, pivot_k: int
) -> Optional[Dict[str, Any]]:
    """
    Finds the most recent strictly causal falling resistance line (2+ pivot highs
    over the last 120 bars) and returns the projected level plus the exact
    (date, price) coordinates for P1, P2, and the latest bar.
    """
    high_arr = store.arrays.get("adj_high")
    if high_arr is None:
        return None
    t_end = store.T - 1
    t_start = max(0, t_end - 120)
    highs = np.asarray(high_arr[t_start : t_end + 1, col_idx], dtype=np.float64)
    n = len(highs)
    if n < pivot_k * 2 + 5:
        return None

    pivots: List[Tuple[int, float]] = []
    for i in range(pivot_k, n - pivot_k):
        val = highs[i]
        if not np.isfinite(val):
            continue
        left = highs[i - pivot_k : i]
        right = highs[i + 1 : i + pivot_k + 1]
        if np.all(np.isfinite(left)) and np.all(np.isfinite(right)):
            if val >= np.max(left) and val >= np.max(right):
                pivots.append((i, float(val)))

    if len(pivots) < 2:
        return None

    for j in range(len(pivots) - 1, 0, -1):
        i2, p2 = pivots[j]
        for m in range(j - 1, -1, -1):
            i1, p1 = pivots[m]
            span = i2 - i1
            if span < 15 or span > 120:
                continue
            if p2 >= p1 * 0.995:
                continue
            slope = (p2 - p1) / span
            proj = p2 + slope * ((n - 1) - i2)
            if proj > 0:
                return {
                    "level": round(float(proj), 2),
                    "p1_idx": t_start + i1,
                    "p2_idx": t_start + i2,
                    "p1_date": store.dates[t_start + i1],
                    "p1_price": round(float(p1), 2),
                    "p2_date": store.dates[t_start + i2],
                    "p2_price": round(float(p2), 2),
                    "slope": float(slope),
                    "end_date": store.dates[t_end],
                    "end_price": round(float(proj), 2),
                }
    return None


def _latest_causal_trendline_level(store: BacktestStore, col_idx: int, pivot_k: int) -> Optional[float]:
    pts = _latest_causal_trendline_points(store, col_idx, pivot_k)
    return pts["level"] if pts else None


def fetch_fo_live_snapshot(force: bool = False) -> Dict[str, Any]:
    """
    Fetches the latest Nifty F&O daily OHLC + technical indicators via one batched
    TradingView Scanner POST (~350 ms). Cached for 5 minutes.
    """
    now = time.monotonic()
    if not force and _SNAPSHOT_CACHE["data"] is not None and (now - _SNAPSHOT_CACHE["ts"]) < _SNAPSHOT_TTL_SECS:
        return _SNAPSHOT_CACHE["data"]

    store = get_store()
    align = bundle_alignment(store)
    symbols, refs = _active_fo_symbols_and_refs(store, align["base_t"])
    nifty_live = 0.0
    if not symbols:
        return {"as_of": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"), "count": 0, "rows": []}

    rows: List[Dict[str, Any]] = []
    # Single batched call (or chunks of 250 if > 250)
    for start in range(0, len(symbols), 250):
        chunk = symbols[start : start + 250] + (["NIFTY"] if start == 0 else [])
        resp = requests.post(
            TV_SCAN_URL,
            json={
                "symbols": {"tickers": [f"NSE:{s}" for s in chunk], "query": {"types": []}},
                "columns": TV_COLUMNS,
            },
            timeout=10,
        )
        resp.raise_for_status()
        for item in resp.json().get("data", []):
            sym = (item.get("s") or "").split(":")[-1].upper()
            d = item.get("d") or []
            if not sym or len(d) < len(TV_COLUMNS):
                continue
            m = dict(zip(TV_COLUMNS, d))
            close = m.get("close")
            if close is None or float(close) <= 0:
                continue
            close = float(close)
            if sym == "NIFTY":
                nifty_live = close
                continue
            open_p = float(m["open"]) if m.get("open") is not None else close
            high_p = float(m["high"]) if m.get("high") is not None else close
            low_p = float(m["low"]) if m.get("low") is not None else close
            vol = float(m["volume"]) if m.get("volume") is not None else 0.0
            avg_vol = float(m["average_volume_30d_calc"]) if m.get("average_volume_30d_calc") else 0.0
            vol_ratio = round(vol / avg_vol, 2) if avg_vol > 0 else 1.0
            turnover_cr = round(float(m["Value.Traded"]) / 1e7, 2) if m.get("Value.Traded") else 0.0
            change_pct = round(float(m["change"]), 2) if m.get("change") is not None else 0.0
            sma200 = float(m["SMA200"]) if m.get("SMA200") is not None else 0.0
            ema50 = float(m["EMA50"]) if m.get("EMA50") is not None else 0.0
            ema20 = float(m["EMA20"]) if m.get("EMA20") is not None else 0.0
            adx14 = round(float(m["ADX"]), 1) if m.get("ADX") is not None else 0.0
            rsi14 = round(float(m["RSI"]), 1) if m.get("RSI") is not None else 50.0
            rs_63d = round(float(m["Perf.3M"]), 2) if m.get("Perf.3M") is not None else 0.0

            ref = refs.get(sym, {})
            tv_ath = float(m["High.All"]) if m.get("High.All") else 0.0
            ath = max(tv_ath, float(ref.get("store_ath", 0.0)))
            h52 = float(m["price_52_week_high"]) if m.get("price_52_week_high") else 0.0
            h126 = float(m["High.6M"]) if m.get("High.6M") else h52
            h63 = float(m["High.3M"]) if m.get("High.3M") else h126
            h20 = float(m["High.1M"]) if m.get("High.1M") else h63

            # Update EMA-63 from store with today's close if store value exists, else fall back to EMA50
            store_ema63 = float(ref.get("store_ema63", 0.0))
            if store_ema63 > 0 and abs(close - float(ref.get("store_close", close))) / max(close, 1.0) < 0.35:
                k63 = 2.0 / 64.0
                ema63 = round(close * k63 + store_ema63 * (1.0 - k63), 2)
                prev_close = float(ref.get("store_close", close))
                prev_ema63 = store_ema63
            else:
                ema63 = round(ema50, 2)
                prev_close = close / (1.0 + change_pct / 100.0) if change_pct != -100.0 else close
                prev_ema63 = ema63

            # Today's values of the Phase 2 indicators: stored history + today's live bar, same formulas as the bundle
            p2: Dict[str, Any] = {}
            quick: Optional[Dict[str, List[float]]] = None
            ema10 = ema21 = ema50_adj = sma200_adj = 0.0
            ret_63 = float("nan")
            hist = ref.get("hist")
            store_close = float(ref.get("store_close", 0.0))
            if hist is not None and store_close > 0 and abs(close - store_close) / max(close, 1.0) < 0.35:
                h_h, h_l, h_c, h_v = hist
                p2 = phase2_last_two(
                    np.append(h_h, high_p), np.append(h_l, low_p), np.append(h_c, close), np.append(h_v, vol)
                )

                def roll(prev: float, span: int) -> float:
                    k = 2.0 / (span + 1.0)
                    return close * k + prev * (1.0 - k) if prev > 0 else 0.0

                ema10 = roll(float(ref.get("store_ema10", 0.0)), 10)
                ema21 = roll(float(ref.get("store_ema21", 0.0)), 21)
                ema50_adj = roll(float(ref.get("store_ema50", 0.0)), 50)
                if len(h_c) >= 199:
                    sma200_adj = (float(np.sum(h_c[-199:])) + close) / 200.0
                if len(h_c) >= 63 and h_c[-63] > 0:
                    ret_63 = close / h_c[-63]
                qh = ref.get("quick_hist")
                if qh:
                    today = quick_live_today(np.append(h_h, high_p), np.append(h_l, low_p),
                                             np.append(h_c, close), np.append(h_v, vol))
                    today.update({"adj_high": high_p, "adj_low": low_p, "adj_close": close, "adj_volume": vol,
                                  "ema_10": ema10, "ema_21": ema21, "ema_50": ema50_adj,
                                  "ema_63": roll(float(ref.get("store_ema63", 0.0)), 63)})
                    quick = {nm: vals + [float(today.get(nm, float("nan")))] for nm, vals in qh.items()}

            def g(key: str, default: float = 0.0) -> float:
                val = p2.get(key)
                return float(val) if val is not None else default

            rows.append({
                "_quick": quick,
                "symbol": sym,
                "open": round(open_p, 2),
                "high": round(high_p, 2),
                "low": round(low_p, 2),
                "close": round(close, 2),
                "prev_close": round(prev_close, 2),
                "change_pct": change_pct,
                "volume": int(vol),
                "vol_ratio": vol_ratio,
                "turnover_cr": turnover_cr,
                "sma_200": round(sma200, 2),
                "ema_50": round(ema50, 2),
                "ema_20": round(ema20, 2),
                "ema_10": round(ema10, 2),
                "ema_21": round(ema21, 2),
                "ema_50_adj": round(ema50_adj, 2),
                "sma_200_adj": round(sma200_adj, 2),
                "sma200_back": round(float(ref.get("sma200_back", 0.0)), 2),
                "ret_63": ret_63,
                "ema_63": ema63,
                "prev_ema_63": round(prev_ema63, 2),
                "adx_14": adx14,
                "rsi_14": rsi14,
                "rs_63d": rs_63d,
                "ath": round(ath, 2),
                "high_52w": round(h52, 2),
                "high_126d": round(h126, 2),
                "high_63d": round(h63, 2),
                "high_20d": round(h20, 2),
                "st_dir": g("st_dir"),
                "prev_st_dir": g("prev_st_dir"),
                "st_val": round(g("st_val"), 2),
                "vcp_tightness": round(g("vcp_tightness", 1.0), 4),
                "bb_upper": round(g("bb_upper"), 2),
                "prev_bb_upper": round(g("prev_bb_upper"), 2),
                "squeeze_on": g("squeeze_on") > 0.5,
                "prior_high_20": round(g("prior_high_20"), 2),
                "prev_prior_high_20": round(g("prev_prior_high_20"), 2),
                "vol_sma_10": g("vol_sma_10"),
                "vol_sma_20": g("vol_sma_20"),
                "atr_14": round(g("atr_14"), 2),
                "tl_levels": ref.get("tl_levels", {}),
            })

    # 3-month RS rank among today's F&O stocks, ranked like the bundle (0 = weakest, 100 = strongest)
    ranked = [r for r in rows if np.isfinite(r["ret_63"])]
    if len(ranked) >= 5:
        order = np.argsort([r["ret_63"] for r in ranked], kind="mergesort")
        pct = np.linspace(0.0, 100.0, len(ranked))
        for pos, i in enumerate(order):
            ranked[i]["rs_rank"] = round(float(pct[pos]), 1)
    for r in rows:
        r.setdefault("rs_rank", None)   # None (not NaN) so the row stays valid JSON
        r.pop("ret_63", None)

    # NIFTY 50 regime on today's live level, rolled from the stored series exactly as the backtest computes it
    above200: Optional[bool] = None
    above50: Optional[bool] = None
    b = align["base_t"]
    if nifty_live > 0 and align["mode"] != "stale" and b >= 198:
        n50 = store.nifty50_close.astype(np.float64)
        sma200_n = (float(np.sum(n50[b - 198 : b + 1])) + nifty_live) / 200.0
        e_prev = float(store.nifty50_ema50[b])
        if np.isfinite(e_prev) and e_prev > 0:
            above50 = bool(nifty_live > (2.0 / 51.0) * nifty_live + (1.0 - 2.0 / 51.0) * e_prev)
        above200 = bool(nifty_live > sma200_n)

    snap = {
        "as_of": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        "signal_date": datetime.now(IST).strftime("%Y-%m-%d"),
        "universe": "NIFTY_FO",
        "count": len(rows),
        "nifty_live": round(nifty_live, 2),
        "nifty_above_sma200": above200,
        "nifty_above_ema50": above50,
        "data_mode": align["mode"],
        "bundle_stale": align["mode"] == "stale",
        "bundle_last_date": align["bundle_last_date"],
        "live_session_date": align["live_session_date"],
        "rows": rows,
    }
    _SNAPSHOT_CACHE["ts"] = now
    _SNAPSHOT_CACHE["data"] = snap
    return snap


def _rank_value(row: Dict[str, Any], rank_by: str) -> float:
    if rank_by == "adx_14":
        return float(row["adx_14"])
    if rank_by == "vol_ratio":
        return float(row["vol_ratio"])
    if rank_by == "turnover":
        return float(row["turnover_cr"])
    return float(row["rs_63d"])


def scan_signals_for_config(
    cfg: BacktestRunRequest,
    snapshot: Optional[Dict[str, Any]] = None,
    near_pct: float = 3.5,
) -> Dict[str, Any]:
    """
    Evaluates a saved strategy config against the live Nifty F&O snapshot.
    Returns `triggered` (ready to buy) and `watchlist` (near Buy-Stop trigger level).
    """
    snap = snapshot or fetch_fo_live_snapshot()
    f = cfg.filters
    e = cfg.entry
    x = cfg.exit
    sl_pct = float(x.stop_loss_pct)

    triggered: List[Dict[str, Any]] = []
    watchlist: List[Dict[str, Any]] = []

    def _paused(note: str) -> Dict[str, Any]:
        return {
            "as_of": snap.get("as_of"),
            "signal_date": snap.get("signal_date"),
            "universe_scanned": "NIFTY_FO",
            "scanned_count": snap.get("count", 0),
            "fill_mode": e.fill,
            "pattern": e.pattern,
            "rank_by": f.rank_by,
            "triggered": [],
            "watchlist": [],
            "note": note,
        }

    regime = getattr(f, "nifty_regime", "none") or "none"
    stage2 = bool(getattr(f, "stage2_template", False))
    min_rs = max(float(f.min_rs_rank), 50.0 if f.rs_vs_nifty_positive else 0.0)
    if snap.get("bundle_stale") and (e.pattern in _HISTORY_PATTERNS or regime != "none" or stage2 or min_rs > 0):
        return _paused(
            f"Signals paused: the stored price history ends on {snap.get('bundle_last_date')}, but the last "
            f"session was {snap.get('live_session_date')}. Refresh the data bundle to resume this strategy."
        )
    if regime != "none":
        above = snap.get("nifty_above_sma200" if regime == "above_sma200" else "nifty_above_ema50")
        if above is None:
            return _paused("Signals paused: today's NIFTY 50 level couldn't be read, so the market filter can't be checked.")
        if not above:
            line = "200-day SMA" if regime == "above_sma200" else "50-day EMA"
            return _paused(f"Market Regime Filter active: NIFTY 50 is below its {line}, so new buy signals are paused.")

    for r in snap.get("rows", []):
        close = r["close"]
        # Common pre-filters
        if close < f.min_price:
            continue
        if r["turnover_cr"] < f.min_avg_turnover_cr:
            continue
        if f.above_sma200 and (r["sma_200"] <= 0 or close <= r["sma_200"]):
            continue
        if f.sma50_above_sma200 and (r["sma_200"] <= 0 or r["ema_50"] <= r["sma_200"]):
            continue
        rs_rank = r.get("rs_rank")
        if min_rs > 0 and not (rs_rank is not None and rs_rank >= min_rs):
            continue
        if stage2:
            e50a, s200a, s200b = r["ema_50_adj"], r["sma_200_adj"], r["sma200_back"]
            if e50a <= 0 or s200a <= 0 or s200b <= 0 or close <= e50a or e50a <= s200a or s200a <= s200b:
                continue
            if r["high_52w"] <= 0 or close < r["high_52w"] * 0.75:
                continue
            if not (rs_rank is not None and rs_rank >= STAGE2_MIN_RS):
                continue
        if f.min_adx_14 > 0 and r["adx_14"] < f.min_adx_14:
            continue
        # Volume filter applies to EOD next_open (not resting buy_stop)
        if e.fill != "buy_stop" and f.min_vol_ratio_20d > 0 and r["vol_ratio"] < f.min_vol_ratio_20d:
            continue

        trigger_level = 0.0
        reason = ""
        is_triggered = False

        if e.pattern == "52w_high":
            lb = int(e.params.lookback_days)
            if lb == 0:
                ref_lvl, lbl = r["ath"], "ATH"
            elif lb >= 252:
                ref_lvl, lbl = r["high_52w"], "52W High"
            elif lb >= 126:
                ref_lvl, lbl = r["high_126d"], "126D High"
            elif lb >= 50:
                ref_lvl, lbl = r["high_63d"], f"{lb}D High"
            else:
                ref_lvl, lbl = r["high_20d"], "20D High"
            if ref_lvl <= 0:
                continue
            buf = 1.0 + float(e.params.breakout_buffer_pct) / 100.0
            trigger_level = round(ref_lvl * buf, 2)
            # Triggered if today's high reached/exceeded level AND close is within 0.5% of or above level
            if close >= trigger_level * 0.995 and r["high"] >= trigger_level * 0.998:
                is_triggered = True
                reason = f"Fresh {lbl} breakout (level ₹{trigger_level:,.2f})"
            else:
                reason = f"Approaching {lbl} at ₹{trigger_level:,.2f}"

        elif e.pattern == "hps_alpha":
            ema63 = r["ema_63"]
            if ema63 <= 0:
                continue
            trigger_level = round(ema63, 2)
            fresh_cross = (r["prev_close"] <= r["prev_ema_63"] and close > ema63)
            just_above = (close >= ema63 and close <= ema63 * 1.025 and r["change_pct"] > 0)
            if fresh_cross or just_above:
                is_triggered = True
                reason = f"Bullish cross above 63-EMA (₹{ema63:,.2f})"
            else:
                reason = f"Approaching 63-EMA Buy-Stop at ₹{ema63:,.2f}"

        elif e.pattern == "trendline_breakout":
            pk = str(int(e.params.pivot_k))
            tl_lvl = float(r["tl_levels"].get(pk, 0.0))
            if tl_lvl <= 0:
                continue
            trigger_level = round(tl_lvl, 2)
            if close > trigger_level and r["prev_close"] <= trigger_level * 1.01:
                is_triggered = True
                reason = f"Trendline (k={pk}) breakout above ₹{trigger_level:,.2f}"
            else:
                reason = f"Approaching Trendline (k={pk}) at ₹{trigger_level:,.2f}"

        elif e.pattern == "ema_pullback":
            # Same test as the backtest: uptrend (50 EMA > 200 SMA), low within 1% of the EMA, green candle
            # closing above the EMA and above the previous close
            ma_key = getattr(e.params, "pullback_ma", "ema_21") or "ema_21"
            ma_val = float(r["ema_50_adj"] if ma_key == "ema_50" else r.get(ma_key) or 0.0)
            if ma_val <= 0 or r["sma_200_adj"] <= 0 or r["ema_50_adj"] <= r["sma_200_adj"]:
                continue
            trigger_level = round(ma_val, 2)
            ma_lbl = {"ema_10": "10-EMA", "ema_21": "21-EMA", "ema_50": "50-EMA"}.get(ma_key, "21-EMA")
            touched = r["low"] <= ma_val * 1.01
            bounced = close > ma_val and close > r["open"] and close > r["prev_close"]
            if touched and bounced:
                is_triggered = True
                reason = f"Pullback bounce off {ma_lbl} (₹{ma_val:,.2f})"
            elif ma_val <= close <= ma_val * 1.035:
                reason = f"Pulling back toward {ma_lbl} at ₹{ma_val:,.2f}"

        elif e.pattern == "vcp_breakout":
            # Close above the prior 20-day high after closing at or below it the day before, with the prior
            # 10-day range at most vcp_max_tightness of the 50-day range and 10-day volume <= 1.05x 20-day volume
            ph20, prev_ph20 = r["prior_high_20"], r["prev_prior_high_20"]
            tight = float(r.get("vcp_tightness", 1.0))
            max_t = float(e.params.vcp_max_tightness)
            vol_dry = r["vol_sma_10"] > 0 and r["vol_sma_20"] > 0 and r["vol_sma_10"] <= r["vol_sma_20"] * 1.05
            if ph20 <= 0 or prev_ph20 <= 0 or tight > max_t or not vol_dry:
                continue
            trigger_level = round(ph20, 2)
            if close > ph20 and r["prev_close"] <= prev_ph20:
                is_triggered = True
                reason = f"VCP breakout above ₹{ph20:,.2f} (tightness {tight * 100:.0f}%)"
            else:
                reason = f"Tight VCP ({tight * 100:.0f}%) approaching ₹{ph20:,.2f}"

        elif e.pattern == "supertrend_flip":
            st_dir, prev_st, st_val = r["st_dir"], r["prev_st_dir"], r["st_val"]
            if st_val <= 0 or st_dir == 0 or prev_st == 0:
                continue
            trigger_level = round(st_val, 2)
            if st_dir > 0 and prev_st < 0:
                is_triggered = True
                reason = f"Supertrend (10,3) flipped bullish (support ₹{st_val:,.2f})"
            elif st_dir < 0 and close >= st_val * 0.965:
                reason = f"Approaching Supertrend flip at ₹{st_val:,.2f}"

        elif e.pattern == "bb_squeeze":
            # In a squeeze on any of the prior 3 sessions, and today's close crosses above the upper band
            bb_u, prev_bb_u = r["bb_upper"], r["prev_bb_upper"]
            if bb_u <= 0 or prev_bb_u <= 0 or not r["squeeze_on"]:
                continue
            trigger_level = round(bb_u, 2)
            if close > bb_u and r["prev_close"] <= prev_bb_u:
                is_triggered = True
                reason = f"BB Squeeze breakout above ₹{bb_u:,.2f}"
            elif close <= bb_u:
                reason = f"In BB Squeeze, approaching upper band ₹{bb_u:,.2f}"

        elif e.pattern in QUICK_LEVELS:
            # The backtest's own rule (quick_setup_mask) on 8 rows: the 7 stored sessions, then today
            q = r.get("_quick")
            if not q:
                continue
            qa = {k: np.asarray(v, dtype=np.float64).reshape(-1, 1) for k, v in q.items()}
            if bool(quick_setup_mask(qa, e.pattern, e.params, 7, 8)[0, 0]):
                is_triggered = True
            trigger_level = round(quick_setup_level(qa, e.pattern, e.params, 7, 0), 2)
            ep_q = e.params
            if e.pattern == "ma_crossover":
                fast, slow = MA_LABELS[ep_q.fast_ma], MA_LABELS[ep_q.slow_ma]
                reason = (f"{fast} crossed above {slow} (₹{trigger_level:,.2f})" if is_triggered
                          else f"{fast} below {slow} at ₹{trigger_level:,.2f}")
            elif e.pattern == "rsi_reversal":
                reason = f"RSI(14) back above {ep_q.rsi_level:g} ({qa['rsi_14'][7, 0]:.1f})"
            elif e.pattern == "macd_cross":
                reason = "MACD crossed above its signal line"
            elif e.pattern == "inside_bar_breakout":
                name = "Inside bar" if ep_q.range_setup == "inside_bar" else "NR7"
                if is_triggered:
                    reason = f"{name} breakout above ₹{trigger_level:,.2f}"
                else:
                    qa["adj_close"][7, 0] = np.inf   # is yesterday a setup bar? (any close above it would trigger)
                    if not bool(quick_setup_mask(qa, e.pattern, e.params, 7, 8)[0, 0]):
                        continue
                    reason = f"{name} set up yesterday; buy above ₹{trigger_level:,.2f}"
            else:
                reason = (f"{ep_q.vol_breakout_days}-day high breakout on {ep_q.vol_mult:g}× volume"
                          if is_triggered else f"Approaching {ep_q.vol_breakout_days}-day high ₹{trigger_level:,.2f}")

        elif e.pattern == "custom_screen":
            sc = e.screen
            if sc.active_conditions() == 0:
                continue
            ok = True
            if sc.min_price is not None and close < sc.min_price:
                ok = False
            if sc.max_price is not None and close > sc.max_price:
                ok = False
            if sc.min_change_pct is not None and r["change_pct"] < sc.min_change_pct:
                ok = False
            if sc.max_change_pct is not None and r["change_pct"] > sc.max_change_pct:
                ok = False
            if sc.min_volume_ratio is not None and r["vol_ratio"] < sc.min_volume_ratio:
                ok = False
            if sc.rsi_min is not None and r["rsi_14"] < sc.rsi_min:
                ok = False
            if sc.rsi_max is not None and r["rsi_14"] > sc.rsi_max:
                ok = False
            if sc.moving_average == "ABOVE_SMA20" and close <= r["ema_20"]:
                ok = False
            if sc.moving_average == "ABOVE_EMA50" and close <= r["ema_50"]:
                ok = False
            if sc.moving_average == "GOLDEN_CROSS" and (r["sma_200"] <= 0 or r["ema_50"] <= r["sma_200"]):
                ok = False
            if sc.breakout == "52W_HIGH" and (r["high_52w"] <= 0 or close < r["high_52w"] * 0.995):
                ok = False
            if not ok:
                continue
            is_triggered = True
            trigger_level = close
            reason = f"Passed custom screen ({sc.name or 'rules'})"

        if trigger_level <= 0:
            continue

        dist_pct = round(((trigger_level - close) / close) * 100.0, 2)
        entry_ref = trigger_level if (e.fill == "buy_stop" and not is_triggered) else close
        stop_loss_price = round(entry_ref * (1.0 - sl_pct / 100.0), 2) if sl_pct > 0 else 0.0

        card = {
            "symbol": r["symbol"],
            "close": close,
            "change_pct": r["change_pct"],
            "trigger_price": trigger_level,
            "distance_pct": dist_pct,
            "stop_loss_price": stop_loss_price,
            "vol_ratio": r["vol_ratio"],
            "adx_14": r["adx_14"],
            "rs_63d": r["rs_63d"],
            "turnover_cr": r["turnover_cr"],
            "rank_score": round(_rank_value(r, f.rank_by), 2),
            "action": (
                f"Buy-Stop / GTT at ₹{trigger_level:,.2f}"
                if (e.fill == "buy_stop" and not is_triggered)
                else ("Triggered today (Buy-Stop hit)" if e.fill == "buy_stop" else "Buy at T+1 Open (9:15 AM)")
            ),
            "reason": reason,
        }

        if is_triggered:
            triggered.append(card)
        elif 0.0 < dist_pct <= near_pct:
            watchlist.append(card)

    triggered.sort(key=lambda c: c["rank_score"], reverse=True)
    watchlist.sort(key=lambda c: (c["distance_pct"], -c["rank_score"]))

    return {
        "as_of": snap["as_of"],
        "signal_date": snap["signal_date"],
        "universe_scanned": "NIFTY_FO",
        "scanned_count": snap["count"],
        "fill_mode": e.fill,
        "pattern": e.pattern,
        "rank_by": f.rank_by,
        "triggered": triggered[:25],
        "watchlist": watchlist[:25],
        "note": (
            "Live scan covers Nifty F&O stocks only (fast, low server load)."
            + (" Your saved strategy uses Top 500 in backtests; live alerts scan the Nifty F&O subset." if cfg.universe == "TOP500_PIT" else "")
        ),
    }


def _format_signal_messages(strategy_name: str, scan: Dict[str, Any]) -> Tuple[str, str]:
    """Formats Telegram HTML and plain-text email bodies for a strategy signal alert."""
    trig = scan.get("triggered", [])[:10]
    watch = scan.get("watchlist", [])[:10]
    as_of = scan.get("as_of", "")

    tg_lines = [
        f"<b>AlphaQuant Strategy Signal</b>",
        f"<b>Strategy:</b> {strategy_name}",
        f"<b>Universe:</b> Nifty F&amp;O · <i>{as_of}</i>",
        "",
    ]
    txt_lines = [
        f"AlphaQuant Strategy Signal: {strategy_name}",
        f"Universe: Nifty F&O | {as_of}",
        "",
    ]

    if trig:
        tg_lines.append(f"<b>BUY SIGNALS ({len(trig)})</b>")
        txt_lines.append(f"BUY SIGNALS ({len(trig)}):")
        for c in trig:
            sl_s = f"SL ₹{c['stop_loss_price']:,.2f}" if c["stop_loss_price"] > 0 else "No SL"
            tg_lines.append(
                f"• <code>{c['symbol']}</code> ₹{c['close']:,.2f} ({c['change_pct']:+.1f}%) · {c['action']} · {sl_s} · RS {c['rs_63d']:+.1f}%"
            )
            txt_lines.append(
                f"  - {c['symbol']} Rs.{c['close']:,.2f} ({c['change_pct']:+.1f}%) | {c['action']} | {sl_s} | RS {c['rs_63d']:+.1f}%"
            )
        tg_lines.append("")
        txt_lines.append("")

    if watch:
        tg_lines.append(f"<b>BUY-STOP / GTT WATCHLIST (within 3.5%)</b>")
        txt_lines.append("BUY-STOP / GTT WATCHLIST (within 3.5%):")
        for c in watch:
            sl_s = f"SL ₹{c['stop_loss_price']:,.2f}" if c["stop_loss_price"] > 0 else "No SL"
            tg_lines.append(
                f"• <code>{c['symbol']}</code> Close ₹{c['close']:,.2f} → Trigger <b>₹{c['trigger_price']:,.2f}</b> (+{c['distance_pct']:.1f}%) · {sl_s}"
            )
            txt_lines.append(
                f"  - {c['symbol']} Close Rs.{c['close']:,.2f} -> Trigger Rs.{c['trigger_price']:,.2f} (+{c['distance_pct']:.1f}%) | {sl_s}"
            )

    if not trig and not watch:
        tg_lines.append("No Nifty F&amp;O stocks triggered or approached trigger levels today.")
        txt_lines.append("No Nifty F&O stocks triggered or approached trigger levels today.")

    return "\n".join(tg_lines), "\n".join(txt_lines)


def deliver_strategy_alert(
    db: Session,
    strat: BacktestStrategy,
    user: User,
    scan: Dict[str, Any],
    force: bool = False,
) -> Dict[str, Any]:
    """
    Sends Telegram / Email alert for a strategy's scan results and logs deduplicated rows.
    If `force=True` (e.g. "Send Test Alert Now"), sends even if no signals triggered or already sent today.
    """
    from app.api.watchlist import _send_email_async

    sig_date = scan.get("signal_date") or datetime.now(IST).strftime("%Y-%m-%d")
    trig = scan.get("triggered", [])
    watch = scan.get("watchlist", [])

    if not force and not trig and not watch:
        return {"sent": False, "reason": "No signals today"}

    # Deduplicate unless force=True
    if not force:
        new_count = 0
        for kind, items in (("BUY_NEXT_OPEN", trig[:10]), ("BUY_STOP_WATCH", watch[:10])):
            for c in items:
                try:
                    db.add(StrategySignalLog(
                        strategy_id=strat.id,
                        user_id=user.id,
                        signal_date=sig_date,
                        symbol=c["symbol"],
                        signal_kind=kind,
                        close_price=c["close"],
                        trigger_price=c["trigger_price"],
                        stop_loss_price=c["stop_loss_price"],
                    ))
                    db.flush()
                    new_count += 1
                except IntegrityError:
                    db.rollback()
        if new_count == 0:
            return {"sent": False, "reason": "Already alerted today"}

    tg_html, email_txt = _format_signal_messages(strat.name, scan)
    tg_sent = False
    tg_err = None
    email_sent = False

    if strat.alert_telegram:
        tg_settings = TelegramAlertService.get_settings(db)
        if tg_settings.is_enabled and tg_settings.bot_token:
            chat_id = user.telegram_chat_id or (tg_settings.chat_id if user.role == "admin" else None)
            if chat_id:
                res = TelegramAlertService.send_message(tg_settings.bot_token, chat_id, tg_html)
                tg_sent = res.get("status") == "success"
                if not tg_sent:
                    tg_err = res.get("message")
            else:
                tg_err = "Personal Telegram Chat ID not linked in Profile"
        else:
            tg_err = "Telegram bot not enabled"

    if strat.alert_email and user.email:
        _send_email_async(user.email, f"AlphaQuant Strategy Signals: {strat.name} ({sig_date})", email_txt)
        email_sent = True

    if not force:
        strat.last_alert_date = sig_date
        db.commit()

    return {
        "sent": bool(tg_sent or email_sent),
        "telegram_sent": tg_sent,
        "telegram_error": tg_err,
        "email_queued": email_sent,
        "triggered_count": len(trig),
        "watchlist_count": len(watch),
        "signal_date": sig_date,
    }


def run_daily_strategy_alerts_once(force_time: bool = False) -> Dict[str, Any]:
    """
    Runs once per trading day at/after 16:15 IST (Mon-Fri).
    Evaluates all `alert_enabled` saved strategies against one shared F&O EOD snapshot.
    """
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")

    if not force_time:
        if now_ist.weekday() >= 5:
            return {"skipped": True, "reason": "weekend"}
        if (now_ist.hour * 60 + now_ist.minute) < (16 * 60 + 15):
            return {"skipped": True, "reason": "before_1615_ist"}

    db = SessionLocal()
    try:
        ensure_strategy_alert_columns(db)
        pending = (
            db.query(BacktestStrategy, User)
            .join(User, User.id == BacktestStrategy.user_id)
            .filter(BacktestStrategy.alert_enabled == True)  # noqa: E712
            .filter(
                (BacktestStrategy.last_alert_date == None)  # noqa: E711
                | (BacktestStrategy.last_alert_date != today_str)
            )
            .all()
        )
        if not pending:
            return {"skipped": True, "reason": "no_pending_strategies"}

        snap = fetch_fo_live_snapshot(force=True)
        dispatched = 0
        for strat, user in pending:
            try:
                cfg = BacktestRunRequest.model_validate(strat.config)
                scan = scan_signals_for_config(cfg, snapshot=snap)
                out = deliver_strategy_alert(db, strat, user, scan, force=False)
                if out.get("sent"):
                    dispatched += 1
                else:
                    # Mark checked today even if 0 signals so we don't re-scan every 5 min
                    strat.last_alert_date = today_str
                    db.commit()
            except Exception as exc:
                logger.warning(f"Strategy alert failed for id={strat.id}: {exc}")
        return {"skipped": False, "checked": len(pending), "dispatched": dispatched, "date": today_str}
    finally:
        db.close()


def get_fo_recent_candles(
    symbol: str,
    bars: int = 35,
    pattern: Optional[str] = None,
    pivot_k: int = 8,
) -> Dict[str, Any]:
    """
    Returns the last `bars` daily OHLC candles for a Nifty F&O symbol from the mmapped
    BacktestStore, appending the latest live TradingView bar if newer.
    Optionally includes causal `trendline` overlay points or `ema63` series.
    """
    sym = str(symbol or "").strip().upper()
    store = get_store()
    bars = max(10, min(int(bars), 120))

    col_idx = None
    for idx, s in enumerate(store.symbols):
        if str(s or "").upper() == sym and not store.is_delisted[idx]:
            col_idx = idx
            break

    tl_info = None
    if col_idx is not None and pattern == "trendline_breakout":
        tl_info = _latest_causal_trendline_points(store, col_idx, int(pivot_k or 8))

    candles: List[Dict[str, Any]] = []
    ema63_pts: List[Dict[str, Any]] = []
    if col_idx is not None:
        o_arr = store.arrays["adj_open"]
        h_arr = store.arrays["adj_high"]
        l_arr = store.arrays["adj_low"]
        c_arr = store.arrays["adj_close"]
        e63_arr = store.arrays.get("ema_63")
        t_end = store.T - 1
        t_start = max(0, t_end - bars + 1)
        # Extend window back to include P1 if trendline starts earlier
        if tl_info is not None:
            t_start = min(t_start, max(0, tl_info["p1_idx"] - 3))
        for t in range(t_start, t_end + 1):
            o, h, l, c = float(o_arr[t, col_idx]), float(h_arr[t, col_idx]), float(l_arr[t, col_idx]), float(c_arr[t, col_idx])
            if np.isfinite(o) and np.isfinite(h) and np.isfinite(l) and np.isfinite(c) and c > 0:
                d_str = store.dates[t]
                candles.append({
                    "date": d_str,
                    "short_time": d_str[5:],
                    "open": round(o, 2),
                    "high": round(h, 2),
                    "low": round(l, 2),
                    "close": round(c, 2),
                })
                if pattern == "hps_alpha" and e63_arr is not None:
                    ev = float(e63_arr[t, col_idx])
                    if np.isfinite(ev) and ev > 0:
                        ema63_pts.append({"time": d_str, "value": round(ev, 2)})

    # Append/update with live snapshot bar if available
    try:
        snap = fetch_fo_live_snapshot(force=False)
        live_row = next((r for r in snap.get("rows", []) if r["symbol"] == sym), None)
        if live_row:
            sig_date = snap.get("signal_date", "")
            live_bar = {
                "date": sig_date,
                "short_time": sig_date[5:] if len(sig_date) >= 10 else "Today",
                "open": live_row["open"],
                "high": live_row["high"],
                "low": live_row["low"],
                "close": live_row["close"],
            }
            if candles and candles[-1]["date"] == sig_date:
                candles[-1] = live_bar
            else:
                candles.append(live_bar)
            if pattern == "hps_alpha" and live_row.get("ema_63", 0) > 0:
                if ema63_pts and ema63_pts[-1]["time"] == sig_date:
                    ema63_pts[-1]["value"] = round(float(live_row["ema_63"]), 2)
                else:
                    ema63_pts.append({"time": sig_date, "value": round(float(live_row["ema_63"]), 2)})
    except Exception:
        pass

    # Build dense trendline series from P1 to the last candle date
    trendline_pts: List[Dict[str, Any]] = []
    if tl_info is not None and candles:
        p1_date = tl_info["p1_date"]
        p1_price = tl_info["p1_price"]
        slope = tl_info["slope"]
        p1_pos = next((i for i, b in enumerate(candles) if b["date"] >= p1_date), None)
        if p1_pos is not None:
            for i in range(p1_pos, len(candles)):
                val = round(p1_price + slope * (i - p1_pos), 2)
                if val > 0:
                    trendline_pts.append({"time": candles[i]["date"], "value": val})

    return {
        "symbol": sym,
        "candles": candles,
        "trendline": trendline_pts,
        "trendline_pivots": (
            [
                {"time": tl_info["p1_date"], "price": tl_info["p1_price"], "label": "P1"},
                {"time": tl_info["p2_date"], "price": tl_info["p2_price"], "label": "P2"},
            ]
            if tl_info
            else []
        ),
        "ema63": ema63_pts,
    }


def get_strategy_signal_history(db: Session, user_id: int, strategy_id: int, days: int = 14) -> List[Dict[str, Any]]:
    """Returns recent logged alerts for a user's saved strategy."""
    cutoff = (datetime.now(IST) - timedelta(days=max(1, min(days, 60)))).strftime("%Y-%m-%d")
    rows = (
        db.query(StrategySignalLog)
        .filter(
            StrategySignalLog.user_id == user_id,
            StrategySignalLog.strategy_id == strategy_id,
            StrategySignalLog.signal_date >= cutoff,
        )
        .order_by(StrategySignalLog.signal_date.desc(), StrategySignalLog.id.desc())
        .limit(50)
        .all()
    )
    return [
        {
            "date": r.signal_date,
            "symbol": r.symbol,
            "signal_kind": r.signal_kind,
            "close": r.close_price,
            "trigger_price": r.trigger_price,
            "stop_loss_price": r.stop_loss_price,
        }
        for r in rows
    ]
