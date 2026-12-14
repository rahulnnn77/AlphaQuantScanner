"""
Incrementally computes and saves Phase 2 strictly-causal technical indicator arrays
into `backend/data/backtest_bundle/` from existing mmapped OHLCV arrays:

  - atr_14.npy        Wilder's 14-day ATR (float32)
  - st_10_3_dir.npy   Supertrend(10, 3.0) direction: +1.0 bullish, -1.0 bearish (float32)
  - st_10_3_val.npy   Supertrend(10, 3.0) active band level (float32)
  - vcp_tightness.npy Prior 10D range / Prior 50D range contraction ratio (float32)
  - bb_upper.npy      20-day Bollinger Upper Band (SMA20 + 2*STD20) (float32)
  - squeeze_on.npy    1.0 if Bollinger(20,2) was inside Keltner(20,1.5*ATR) in prior 3 bars (float32)
  - sma_50.npy        50-day simple moving average of the close (float32)
  - macd_line.npy     MACD (12, 26) line: EMA12 - EMA26 of the close (float32)
  - macd_signal.npy   9-day EMA of the MACD line (float32)

All arrays are strictly causal (zero lookahead), float32, ~7.3 MB each on disk,
and 0 MB steady-state RAM when memory-mapped by FastAPI workers.
"""

from __future__ import annotations

import os
import sys
import time
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.services.backtest_indicators import (  # noqa: E402
    _compute_atr_1d, _compute_supertrend_1d, macd_1d, sma_1d, _rolling_std_and_mean, squeeze_on_series, squeeze_raw, vcp_ratio_series,
)

BUNDLE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data",
    "backtest_bundle",
)


def augment_bundle(bundle_dir: str = BUNDLE_DIR) -> None:
    t0 = time.perf_counter()
    adj_high = np.load(os.path.join(bundle_dir, "adj_high.npy"), mmap_mode="r")
    adj_low = np.load(os.path.join(bundle_dir, "adj_low.npy"), mmap_mode="r")
    adj_close = np.load(os.path.join(bundle_dir, "adj_close.npy"), mmap_mode="r")
    valid = np.load(os.path.join(bundle_dir, "valid.npy"), mmap_mode="r")

    T, N = adj_close.shape
    atr_14 = np.full((T, N), np.nan, dtype=np.float32)
    st_10_3_dir = np.full((T, N), np.nan, dtype=np.float32)
    st_10_3_val = np.full((T, N), np.nan, dtype=np.float32)
    vcp_tightness = np.full((T, N), np.nan, dtype=np.float32)
    bb_upper = np.full((T, N), np.nan, dtype=np.float32)
    squeeze_on = np.zeros((T, N), dtype=np.float32)
    sma_50 = np.full((T, N), np.nan, dtype=np.float32)
    macd_line = np.full((T, N), np.nan, dtype=np.float32)
    macd_signal = np.full((T, N), np.nan, dtype=np.float32)

    for s in range(N):
        v_mask = valid[:, s] > 0
        v_idx = np.flatnonzero(v_mask)
        if len(v_idx) < 25:
            continue
        h_v = np.asarray(adj_high[v_idx, s], dtype=np.float64)
        l_v = np.asarray(adj_low[v_idx, s], dtype=np.float64)
        c_v = np.asarray(adj_close[v_idx, s], dtype=np.float64)

        a14 = _compute_atr_1d(h_v, l_v, c_v, period=14)
        atr_14[v_idx, s] = a14

        sd, sv = _compute_supertrend_1d(h_v, l_v, c_v, period=10, mult=3.0)
        st_10_3_dir[v_idx, s] = sd
        st_10_3_val[v_idx, s] = sv

        # VCP tightness: prior 10-bar range / prior 50-bar range (strictly shifted by 1 bar)
        vcp_tightness[v_idx, s] = vcp_ratio_series(h_v, l_v)

        # Bollinger Upper (20, 2) + Squeeze On (BB inside Keltner 20, 1.5*ATR in prior 3 bars)
        mean20, std20 = _rolling_std_and_mean(c_v, 20)
        bbu = mean20 + 2.0 * std20
        bb_upper[v_idx, s] = bbu.astype(np.float32)

        sq = squeeze_on_series(squeeze_raw(c_v, a14))
        squeeze_on[v_idx, s] = sq

        # Quick setups: 50-day SMA (golden cross) and MACD (12, 26, 9)
        sma_50[v_idx, s] = sma_1d(c_v, 50)
        ml, ms = macd_1d(c_v)
        macd_line[v_idx, s] = ml
        macd_signal[v_idx, s] = ms

    outputs = {
        "atr_14.npy": atr_14,
        "st_10_3_dir.npy": st_10_3_dir,
        "st_10_3_val.npy": st_10_3_val,
        "vcp_tightness.npy": vcp_tightness,
        "bb_upper.npy": bb_upper,
        "squeeze_on.npy": squeeze_on,
        "sma_50.npy": sma_50,
        "macd_line.npy": macd_line,
        "macd_signal.npy": macd_signal,
    }
    total_mb = 0.0
    for fname, arr in outputs.items():
        fpath = os.path.join(bundle_dir, fname)
        np.save(fpath, arr)
        sz = os.path.getsize(fpath) / (1024 * 1024)
        total_mb += sz
        print(f"Saved {fname:<18} shape={arr.shape} ({sz:.2f} MB)")

    print(f"Done in {time.perf_counter() - t0:.2f}s (total +{total_mb:.2f} MB)")


if __name__ == "__main__":
    augment_bundle()
