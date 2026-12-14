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
