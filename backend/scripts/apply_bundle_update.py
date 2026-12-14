#!/usr/bin/env python3
"""
Check a freshly built backtest bundle and swap it into the live folder. Light enough for the EC2 server
(numpy only, reads array headers, never loads the arrays).

    python3 scripts/apply_bundle_update.py --incoming data/backtest_bundle.incoming --live data/backtest_bundle

Order of the swap: every array file is moved in first (each an atomic rename), meta.json last. The
incoming folder is emptied by the move; seed it with hard links (cp -al live/. incoming/) before the next
rsync so only changed data is sent. The app
reloads the bundle when meta.json changes, so it never sees a half-updated set. Open memory maps keep
reading the old files until then. The previous files are kept as hard links in <live>.prev for rollback:

    python3 scripts/apply_bundle_update.py --incoming data/backtest_bundle.prev --live data/backtest_bundle --rollback
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from typing import Any, Dict, List, Optional

import numpy as np

REQUIRED_ARRAYS = [
    "raw_close", "adj_open", "adj_high", "adj_low", "adj_close", "adj_volume", "turnover",
    "prior_high_20", "prior_high_50", "prior_high_63", "prior_high_126", "prior_high_252", "prior_high_ath",
    "ema_10", "ema_21", "ema_50", "ema_63", "sma_200", "vol_sma_20", "turnover_med_20", "adx_14",
    "rs_rank_63", "rs_rank_63_t500", "in_top500_pit", "lot_size", "rsi_14", "sma_20", "vol_sma_10",
    "in_fo_pit", "valid",
    "atr_14", "st_10_3_dir", "st_10_3_val", "vcp_tightness", "bb_upper", "squeeze_on",
    "sma_50", "macd_line", "macd_signal",
]
TL_FILES = [f"tl_events_k{k}_w120.npy" for k in (3, 5, 8)]


class BundleError(Exception):
    pass


def _load_meta(d: str) -> Dict[str, Any]:
    with open(os.path.join(d, "meta.json")) as f:
        return json.load(f)


def _shape(path: str):
    return np.load(path, mmap_mode="r").shape


def validate_bundle(bundle_dir: str, prev_meta: Optional[Dict[str, Any]] = None,
                    expect_end: Optional[str] = None) -> Dict[str, Any]:
    """Raise BundleError if the bundle is incomplete or doesn't line up with the previous one."""
    try:
        meta = _load_meta(bundle_dir)
    except Exception as e:
        raise BundleError(f"meta.json unreadable: {e}")
    dates: List[str] = meta.get("dates") or []
    T, N = int(meta.get("num_dates", -1)), int(meta.get("num_securities", -1))
    if len(dates) != T or T < 300 or N < 100:
        raise BundleError(f"bad size: {len(dates)} dates vs num_dates={T}, N={N}")
    if any(a >= b for a, b in zip(dates, dates[1:])):
        raise BundleError("dates are not strictly increasing")
    if meta.get("end_date") != dates[-1]:
        raise BundleError("end_date doesn't match the last date")
    if expect_end and dates[-1] != expect_end:
        raise BundleError(f"bundle ends {dates[-1]}, expected {expect_end}")
    for name in REQUIRED_ARRAYS:
        p = os.path.join(bundle_dir, f"{name}.npy")
        if not os.path.exists(p):
            raise BundleError(f"missing {name}.npy")
        if _shape(p) != (T, N):
            raise BundleError(f"{name}.npy has shape {_shape(p)}, expected {(T, N)}")
    for fn in TL_FILES:
        if not os.path.exists(os.path.join(bundle_dir, fn)):
            raise BundleError(f"missing {fn}")

    nifty = meta.get("nifty50_close") or []
    if len(nifty) != T or not np.isfinite(nifty[-1]) or nifty[-1] <= 0:
        raise BundleError("NIFTY 50 closes missing")
    if dates[-1] in set(meta.get("nifty50_filled_dates") or ()):
        raise BundleError(f"NIFTY 50 close for {dates[-1]} wasn't available (it was copied from the day before)")
    if abs(nifty[-1] / nifty[-2] - 1) > 0.15:
        raise BundleError(f"NIFTY 50 moved {nifty[-1] / nifty[-2] - 1:+.1%} on the last day; check the data")

    # The last day must have about as many priced F&O stocks as the days before it
    n_fo = int(meta.get("n_fo_cols", N))
    valid = np.load(os.path.join(bundle_dir, "valid.npy"), mmap_mode="r")
    recent = [int(np.asarray(valid[t, :n_fo]).sum()) for t in range(max(0, T - 6), T)]
    if recent[-1] < 0.8 * float(np.median(recent[:-1])):
        raise BundleError(f"only {recent[-1]} F&O stocks priced on {dates[-1]} (usual {int(np.median(recent[:-1]))})")

    if prev_meta:
        prev_dates = prev_meta.get("dates") or []
        if dates[-1] < prev_dates[-1]:
            raise BundleError(f"new bundle ends {dates[-1]}, before the live one ({prev_dates[-1]})")
        if dates[: len(prev_dates)] != prev_dates:
            raise BundleError("the new bundle's earlier dates differ from the live bundle's")
        if N < 0.97 * int(prev_meta.get("num_securities", N)):
            raise BundleError(f"stock count fell from {prev_meta.get('num_securities')} to {N}")
    return meta


def _bundle_files(d: str) -> List[str]:
    return sorted(fn for fn in os.listdir(d)
                  if os.path.isfile(os.path.join(d, fn)) and (fn.endswith(".npy") or fn == "meta.json"))


def swap_in(incoming: str, live: str, keep_prev: bool = True) -> None:
    """Move incoming files over the live ones, meta.json last. Keeps hard links to the old files in <live>.prev."""
    os.makedirs(live, exist_ok=True)
    if keep_prev and os.path.exists(os.path.join(live, "meta.json")):
        prev = live.rstrip("/") + ".prev"
        shutil.rmtree(prev, ignore_errors=True)
        os.makedirs(prev)
        for fn in _bundle_files(live):
            os.link(os.path.join(live, fn), os.path.join(prev, fn))
    files = [fn for fn in _bundle_files(incoming) if fn != "meta.json"] + ["meta.json"]
    for fn in files:
        src, dst = os.path.join(incoming, fn), os.path.join(live, fn)
        try:
            os.replace(src, dst)        # a move: no second copy on disk (same filesystem)
        except OSError:
            tmp = os.path.join(live, f".{fn}.tmp")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--incoming", required=True)
    ap.add_argument("--live", required=True)
    ap.add_argument("--expect-end", default=None, help="Refuse unless the bundle ends on this date (YYYY-MM-DD)")
    ap.add_argument("--rollback", action="store_true", help="Swap an older bundle back in (skips the date checks)")
    args = ap.parse_args(argv)
    prev_meta = None
    if not args.rollback and os.path.exists(os.path.join(args.live, "meta.json")):
        prev_meta = _load_meta(args.live)
    try:
        meta = validate_bundle(args.incoming, prev_meta, args.expect_end)
    except BundleError as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    swap_in(args.incoming, args.live, keep_prev=not args.rollback)
    print(f"OK: live bundle now ends {meta['end_date']} ({meta['num_dates']} x {meta['num_securities']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
