"""
Phase 2 indicator formulas shared by the bundle builder (scripts/augment_phase2_indicators.py) and the live
signal scanner (backtest_signals.py), so a live alert and a backtest compute the same numbers.

All functions take one stock's bars in date order (valid trading days only) and are strictly causal:
the value at bar i uses bars 0..i only.
"""
from __future__ import annotations

from typing import Dict, Optional

import numpy as np

SQUEEZE_LOOKBACK = 3     # squeeze_on[t] = Bollinger inside Keltner on any of bars t-1..t-3
VCP_SHORT, VCP_LONG = 10, 50


def compute_ema_1d(arr: np.ndarray, span: int) -> np.ndarray:
    """Causal EMA matching pandas ewm(span=span, adjust=False).mean(), seeded with the first value."""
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


def compute_rsi_1d(c: np.ndarray, period: int = 14) -> np.ndarray:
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


def sma_1d(c: np.ndarray, w: int) -> np.ndarray:
    """Simple moving average over the last w bars (bar i included); NaN until w bars exist."""
    c = np.asarray(c, dtype=np.float64)
    out = np.full(len(c), np.nan, dtype=np.float32)
    if len(c) >= w:
        cs = np.cumsum(np.insert(c, 0, 0.0))
        out[w - 1:] = ((cs[w:] - cs[:-w]) / w).astype(np.float32)
    return out


MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9


def macd_1d(c: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """MACD (12, 26, 9): line = EMA12 - EMA26, signal = EMA9 of the line. NaN for the first 26+9 bars."""
    c = np.asarray(c, dtype=np.float64)
    line = compute_ema_1d(c, MACD_FAST).astype(np.float64) - compute_ema_1d(c, MACD_SLOW).astype(np.float64)
    sig = compute_ema_1d(line, MACD_SIGNAL).astype(np.float64)
    warm = MACD_SLOW + MACD_SIGNAL
    line_out = line.astype(np.float32)
    sig_out = sig.astype(np.float32)
    line_out[:warm] = np.nan
    sig_out[:warm] = np.nan
    return line_out, sig_out


def _compute_atr_1d(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(c)
    out = np.full(n, np.nan, dtype=np.float32)
    if n < period + 1:
        return out
    tr = np.empty(n, dtype=np.float64)
    tr[0] = h[0] - l[0]
    prev_c = c[:-1]
    tr[1:] = np.maximum(
        h[1:] - l[1:],
        np.maximum(np.abs(h[1:] - prev_c), np.abs(l[1:] - prev_c)),
    )
    atr = float(np.mean(tr[1 : period + 1]))
    out[period] = atr
    alpha = 1.0 / period
    one_m = 1.0 - alpha
    for i in range(period + 1, n):
        atr = alpha * tr[i] + one_m * atr
        out[i] = atr
    return out


def _compute_supertrend_1d(
    h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int = 10, mult: float = 3.0
) -> tuple[np.ndarray, np.ndarray]:
    n = len(c)
    st_dir = np.full(n, np.nan, dtype=np.float32)
    st_val = np.full(n, np.nan, dtype=np.float32)
    atr = _compute_atr_1d(h, l, c, period=period).astype(np.float64)
    if n < period + 2:
        return st_dir, st_val

    hl2 = 0.5 * (h + l)
    basic_ub = hl2 + mult * atr
    basic_lb = hl2 - mult * atr

    final_ub = np.full(n, np.nan, dtype=np.float64)
    final_lb = np.full(n, np.nan, dtype=np.float64)

    i0 = period
    final_ub[i0] = basic_ub[i0]
    final_lb[i0] = basic_lb[i0]
    direction = 1.0 if c[i0] >= final_lb[i0] else -1.0
    st_dir[i0] = direction
    st_val[i0] = final_lb[i0] if direction > 0 else final_ub[i0]

    for i in range(i0 + 1, n):
        bu, bl = basic_ub[i], basic_lb[i]
        pu, pl, pc = final_ub[i - 1], final_lb[i - 1], c[i - 1]
        fu = bu if (bu < pu or pc > pu) else pu
        fl = bl if (bl > pl or pc < pl) else pl
        final_ub[i] = fu
        final_lb[i] = fl

        if direction > 0:
            if c[i] < fl:
                direction = -1.0
        else:
            if c[i] > fu:
                direction = 1.0
        st_dir[i] = direction
        st_val[i] = fl if direction > 0 else fu

    return st_dir, st_val


def _rolling_std_and_mean(c: np.ndarray, w: int = 20) -> tuple[np.ndarray, np.ndarray]:
    n = len(c)
    mean = np.full(n, np.nan, dtype=np.float64)
    std = np.full(n, np.nan, dtype=np.float64)
    if n < w:
        return mean, std
    csum = np.cumsum(np.insert(c, 0, 0.0))
    csum2 = np.cumsum(np.insert(c * c, 0, 0.0))
    m = (csum[w:] - csum[:-w]) / w
    var = np.maximum(0.0, (csum2[w:] - csum2[:-w]) / w - m * m)
    mean[w - 1 :] = m
    std[w - 1 :] = np.sqrt(var)
    return mean, std


def _rolling_range(h: np.ndarray, l: np.ndarray, w: int) -> np.ndarray:
    n = len(h)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < w:
        return out
    from numpy.lib.stride_tricks import sliding_window_view

    hw = sliding_window_view(h, w)
    lw = sliding_window_view(l, w)
    out[w - 1 :] = np.max(hw, axis=1) - np.min(lw, axis=1)
    return out


def squeeze_raw(c: np.ndarray, atr14: np.ndarray) -> np.ndarray:
    """True where Bollinger(20, 2) width is inside Keltner(1.5 x ATR14) width on that bar."""
    _, std20 = _rolling_std_and_mean(c, 20)
    a = np.asarray(atr14, dtype=np.float64)
    return np.isfinite(std20) & np.isfinite(a) & (a > 0) & ((2.0 * std20) < (1.5 * a))


def squeeze_on_series(raw_sq: np.ndarray) -> np.ndarray:
    """1.0 at bar t if any of bars t-1..t-SQUEEZE_LOOKBACK was in a squeeze."""
    n = len(raw_sq)
    sq = np.zeros(n, dtype=np.float32)
    for k in range(1, SQUEEZE_LOOKBACK + 1):
        if n > k:
            sq[k:] = np.maximum(sq[k:], raw_sq[:-k].astype(np.float32))
    return sq


def vcp_ratio_series(h: np.ndarray, l: np.ndarray) -> np.ndarray:
    """Range of the prior 10 bars / range of the prior 50 bars, at each bar (shifted: excludes the bar itself)."""
    n = len(h)
    out = np.full(n, np.nan, dtype=np.float32)
    if n < VCP_LONG + 2:
        return out
    r10 = _rolling_range(h, l, VCP_SHORT)
    r50 = _rolling_range(h, l, VCP_LONG)
    ratio = np.full(n, np.nan, dtype=np.float32)
    good = np.isfinite(r10) & np.isfinite(r50) & (r50 > 0)
    ratio[good] = (r10[good] / r50[good]).astype(np.float32)
    out[1:] = ratio[:-1]
    return out


def phase2_last_two(h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray) -> Dict[str, Optional[float]]:
    """
    Every Phase 2 value the live scanner needs for the LAST bar of the series (today), plus the bar before it,
    computed exactly as the bundle builder does. Pass history with today's bar appended.
    """
    n = len(c)
    out: Dict[str, Optional[float]] = {}
    if n < 25:
        return out

    def f(x: float) -> Optional[float]:
        return float(x) if np.isfinite(x) else None

    a14 = _compute_atr_1d(h, l, c, period=14)
    sd, sv = _compute_supertrend_1d(h, l, c, period=10, mult=3.0)
    mean20, std20 = _rolling_std_and_mean(c, 20)
    bbu = mean20 + 2.0 * std20
    sq = squeeze_on_series(squeeze_raw(c, a14))
    vcp = vcp_ratio_series(h, l)
    out["atr_14"] = f(a14[-1])
    out["st_dir"], out["prev_st_dir"], out["st_val"] = f(sd[-1]), f(sd[-2]), f(sv[-1])
    out["bb_upper"], out["prev_bb_upper"] = f(bbu[-1]), f(bbu[-2])
    out["squeeze_on"] = float(sq[-1])
    out["vcp_tightness"] = f(vcp[-1])
    # Prior-bar highs and volume averages (exclude the bar itself), as prior_high_20 / vol_sma_10 / vol_sma_20
    out["prior_high_20"] = f(np.max(h[-21:-1])) if n >= 21 else None
    out["prev_prior_high_20"] = f(np.max(h[-22:-2])) if n >= 22 else None
    vv = np.asarray(v, dtype=np.float64)
    out["vol_sma_10"] = f(np.mean(vv[-11:-1])) if n >= 11 else None
    out["vol_sma_20"] = f(np.mean(vv[-21:-1])) if n >= 21 else None
    return out


# Arrays the quick setups read; the live scanner rebuilds the last 8 rows of each (7 stored + today)
QUICK_NAMES = (
    "adj_high", "adj_low", "adj_close", "adj_volume", "ema_10", "sma_20", "ema_21", "ema_50", "sma_50", "ema_63",
    "sma_200", "rsi_14", "macd_line", "macd_signal", "prior_high_20", "prior_high_50", "vol_sma_20",
)


def quick_live_today(h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray) -> Dict[str, float]:
    """
    Today's values (the last bar) of the history-based arrays the quick setups use, from stored history
    plus today's live bar, with the bundle's formulas. EMAs are rolled forward by the caller.
    """
    c = np.asarray(c, dtype=np.float64)
    out: Dict[str, float] = {}
    for w in (20, 50, 200):
        out[f"sma_{w}"] = float(np.mean(c[-w:])) if len(c) >= w else float("nan")
    out["rsi_14"] = float(compute_rsi_1d(c, 14)[-1])
    ml, ms = macd_1d(c)
    out["macd_line"], out["macd_signal"] = float(ml[-1]), float(ms[-1])
    for w in (20, 50):   # prior N-day high: bars before today
        out[f"prior_high_{w}"] = float(np.max(h[-w - 1:-1])) if len(h) > w else float("nan")
    out["vol_sma_20"] = float(np.mean(v[-21:-1])) if len(v) > 20 else float("nan")
    return out


def rsi_panel(close: np.ndarray, valid: np.ndarray, period: int) -> np.ndarray:
    """
    Wilder's RSI for every column of a (T, N) close panel, counted on each stock's own trading bars
    (rows where valid == 0 are skipped, not treated as flat days). Column by column it equals
    compute_rsi_1d on that stock's valid closes. NaN until `period` changes exist.
    """
    T, N = close.shape
    out = np.full((T, N), np.nan, dtype=np.float32)
    prev = np.full(N, np.nan)
    n_chg = np.zeros(N, dtype=np.int64)
    sum_up = np.zeros(N)
    sum_dn = np.zeros(N)
    au = np.zeros(N)
    ad = np.zeros(N)
    for t in range(T):
        v = (valid[t] == 1) & np.isfinite(close[t])
        c = np.where(v, close[t], np.nan).astype(np.float64)
        has_prev = v & np.isfinite(prev)
        d = np.where(has_prev, c - prev, 0.0)
        up = np.where(d > 0, d, 0.0)
        dn = np.where(d < 0, -d, 0.0)
        n_chg = n_chg + has_prev
        seeding = has_prev & (n_chg <= period)
        sum_up = sum_up + np.where(seeding, up, 0.0)
        sum_dn = sum_dn + np.where(seeding, dn, 0.0)
        seeded_now = has_prev & (n_chg == period)
        au = np.where(seeded_now, sum_up / period, au)
        ad = np.where(seeded_now, sum_dn / period, ad)
        rolling = has_prev & (n_chg > period)
        au = np.where(rolling, (au * (period - 1) + up) / period, au)
        ad = np.where(rolling, (ad * (period - 1) + dn) / period, ad)
        ready = has_prev & (n_chg >= period)
        with np.errstate(divide="ignore", invalid="ignore"):
            r = np.where(ad == 0, 100.0, 100.0 - 100.0 / (1.0 + au / np.where(ad == 0, 1.0, ad)))
        out[t] = np.where(ready, r, np.nan)
        prev = np.where(v, c, prev)
    return out


def sessions_since_new_high(high: np.ndarray, prior_high: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """
    For each (row, stock): trading sessions since the stock last made a new high (high above the prior
    window's high). 0 on the day of a new high; NaN until the first one. Rows where valid == 0 don't count.
    """
    T, N = high.shape
    out = np.full((T, N), np.nan, dtype=np.float32)
    since = np.full(N, np.nan)
    for t in range(T):
        v = valid[t] == 1
        with np.errstate(invalid="ignore"):
            new_hi = v & np.isfinite(high[t]) & np.isfinite(prior_high[t]) & (high[t] > prior_high[t])
        since = np.where(v & np.isfinite(since), since + 1, since)
        since = np.where(new_hi, 0.0, since)
        out[t] = since
    return out
