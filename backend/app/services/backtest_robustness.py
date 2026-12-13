"""
"Is it luck?" checks for one backtest config.

Four tests, each answering a question a trader would ask before trusting a result:
  1. split        Does it work in both halves of the record, or only one?
  2. grid         Do nearby stop / trailing settings also work, or only this exact pair?
  3. random       Would stocks picked at random from the same filtered list have done as well?
  4. rolling      When did the edge over NIFTY 50 appear, and has it faded?

Every check is a set of ordinary engine runs, so it inherits the engine's bias guards.
All randomness is seeded, so the same config always gives the same report.
"""

from __future__ import annotations

import bisect
import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from app.schemas.backtest import BacktestRunRequest
from app.services.backtest_engine import ENGINE_VERSION, BacktestStore, get_store, run_backtest

ROBUSTNESS_VERSION = "1"

GRID_STOPS: List[float] = [4.0, 6.0, 8.0, 10.0, 12.0, 15.0]
GRID_TRAILS: List[str] = ["ema_10", "ema_21", "ema_50", "ema_63", "none"]
TRAIL_LABELS = {
    "ema_10": "10-day EMA", "ema_21": "21-day EMA", "ema_50": "50-day EMA", "sma_50": "50-day EMA",
    "ema_63": "63-day EMA", "hps_alpha": "63-day EMA", "trailing_pct": "Trailing %", "none": "No trailing exit",
}
RANDOM_RUNS = 200

Progress = Callable[[int, int, str], None]


def _noop(done: int, total: int, stage: str) -> None:
    return None


def _with(req: BacktestRunRequest, **paths: Any) -> BacktestRunRequest:
    """Copy of req with dotted-path overrides, e.g. _with(req, **{"exit.stop_loss_pct": 6})."""
    data = req.model_dump(by_alias=True)
    for path, val in paths.items():
        node = data
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = val
    return BacktestRunRequest.model_validate(data)


def _summary(res: Dict[str, Any]) -> Dict[str, Any]:
    k = res["kpis"]
    return {
        "start_date": res["meta"]["start_date"],
        "end_date": res["meta"]["end_date"],
        "cagr_pct": k["cagr_pct"],
        "benchmark_cagr_pct": k["benchmark_cagr_pct"],
        "alpha_cagr_pct": k["alpha_cagr_pct"],
        "max_drawdown_pct": k["max_drawdown_pct"],
        "total_trades": k["total_trades"],
        "win_rate_pct": k["win_rate_pct"],
        "profit_factor": k["profit_factor"],
        "multiple": round(k["final_equity"] / k["initial_capital"], 3) if k["initial_capital"] else None,
    }


# ---------------------------------------------------------------- 1. split

def split_dates(start: str, end: str, dates: List[str]) -> str:
    """First trading day on or after the calendar midpoint of [start, end]."""
    d0, d1 = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
    mid = (d0 + (d1 - d0) / 2).isoformat()
    i = bisect.bisect_left(dates, mid)
    return dates[min(i, len(dates) - 1)]


def split_test(req: BacktestRunRequest, base: Dict[str, Any], store: BacktestStore,
               progress: Progress = _noop) -> Dict[str, Any]:
    start, end = base["meta"]["start_date"], base["meta"]["end_date"]
    cut = split_dates(start, end, store.dates)
    i_cut = store.dates.index(cut)
    first_end = store.dates[i_cut - 1]
    halves = []
    for label, s, e in (("First half", start, first_end), ("Second half", cut, end)):
        try:
            halves.append({"label": label, **_summary(run_backtest(_with(req, start_date=s, end_date=e), store))})
        except ValueError as exc:  # e.g. a half shorter than the warm-up
            halves.append({"label": label, "start_date": s, "end_date": e, "error": str(exc)})
        progress(len(halves), 2, "Splitting the record in two")

    return {"split_date": cut, "halves": halves, "verdict": split_verdict(halves)}


def split_verdict(halves: List[Dict[str, Any]]) -> Dict[str, str]:
    ok = [h for h in halves if "error" not in h]
    if len(ok) < 2:
        return {"level": "warn", "text": "The record is too short to split into two testable halves."}
    made_money = [h["cagr_pct"] > 0.0 for h in ok]  # the account grew, open trades included
    beat_nifty = [h["alpha_cagr_pct"] > 0.0 for h in ok]
    if all(made_money) and all(beat_nifty):
        return {"level": "good", "text": "Made money and beat NIFTY 50 in both halves."}
    if made_money[0] != made_money[1]:
        good = ok[made_money.index(True)]["label"].lower()
        return {"level": "bad", "text": f"Works in one half only: it made money in the {good} and lost in the other."}
    if not any(made_money):
        return {"level": "bad", "text": "Lost money in both halves."}
    if beat_nifty[0] != beat_nifty[1]:
        good = ok[beat_nifty.index(True)]["label"].lower()
        return {"level": "warn", "text": f"Made money in both halves but beat NIFTY 50 only in the {good}."}
    return {"level": "warn", "text": "Made money in both halves but trailed NIFTY 50 in both."}


# ---------------------------------------------------------------- 2. settings grid

def grid_axes(req: BacktestRunRequest) -> Tuple[List[float], List[str]]:
    stops = list(GRID_STOPS)
    cur_stop = float(req.exit.stop_loss_pct)
    if cur_stop not in stops:
        stops = sorted(stops + [cur_stop])
    trails = list(GRID_TRAILS)
    cur_trail = req.exit.trailing_ma
    if cur_trail not in trails:
        trails.append(cur_trail)
    return stops, trails


def settings_grid(req: BacktestRunRequest, store: BacktestStore, progress: Progress = _noop,
                  done_before: int = 0, total: Optional[int] = None) -> Dict[str, Any]:
    stops, trails = grid_axes(req)
    total = total or len(stops) * len(trails)
    cells: List[Dict[str, Any]] = []
    for ti, trail in enumerate(trails):
        for si, stop in enumerate(stops):
            cell: Dict[str, Any] = {"stop_loss_pct": stop, "trailing_ma": trail}
            try:
                k = run_backtest(_with(req, **{"exit.stop_loss_pct": stop, "exit.trailing_ma": trail}), store)["kpis"]
                cell.update(cagr_pct=k["cagr_pct"], alpha_cagr_pct=k["alpha_cagr_pct"],
                            max_drawdown_pct=k["max_drawdown_pct"], total_trades=k["total_trades"])
            except ValueError as exc:
                cell["error"] = str(exc)
            cells.append(cell)
            progress(done_before + len(cells), total, "Trying nearby settings")

    cur_stop, cur_trail = float(req.exit.stop_loss_pct), req.exit.trailing_ma
    valid = [c for c in cells if "error" not in c]
    n_pos = sum(c["cagr_pct"] > 0 for c in valid)
    n_beat = sum(c["alpha_cagr_pct"] > 0 for c in valid)
    cur = next((c for c in valid if c["stop_loss_pct"] == cur_stop and c["trailing_ma"] == cur_trail), None)

    # Neighbours: the cells one step away along either axis
    by_key = {(c["stop_loss_pct"], c["trailing_ma"]): c for c in valid}
    neigh: List[float] = []
    si, ti = stops.index(cur_stop), trails.index(cur_trail)
    for dsi, dti in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        a, b = si + dsi, ti + dti
        if 0 <= a < len(stops) and 0 <= b < len(trails) and (stops[a], trails[b]) in by_key:
            neigh.append(by_key[(stops[a], trails[b])]["cagr_pct"])
    neigh_median = float(np.median(neigh)) if neigh else None
    rank = (1 + sum(c["cagr_pct"] > cur["cagr_pct"] for c in valid)) if cur else None

    n = len(valid)
    if not n or cur is None:
        verdict = {"level": "warn", "text": "Not enough valid settings to compare."}
    elif neigh_median is not None and cur["cagr_pct"] - neigh_median > 5.0:
        verdict = {"level": "bad", "text": (
            f"Your settings are an isolated peak: {cur['cagr_pct']:+.1f}% a year against "
            f"{neigh_median:+.1f}% for the settings next to them. That pattern usually means overfitting.")}
    elif n_pos >= 0.7 * n:
        verdict = {"level": "good", "text": f"{n_pos} of {n} nearby settings made money, so the result doesn't hinge on one exact choice."}
    elif n_pos >= 0.4 * n:
        verdict = {"level": "warn", "text": f"Only {n_pos} of {n} nearby settings made money: the result is sensitive to the exact stop and exit."}
    else:
        verdict = {"level": "bad", "text": f"Only {n_pos} of {n} nearby settings made money."}

    if n and cur is not None and rank and rank > 1:
        best = max(valid, key=lambda c: c["cagr_pct"])
        tr = best["trailing_ma"]
        exit_txt = "no trailing exit" if tr == "none" else (
            "a trailing % stop" if tr == "trailing_pct" else f"a {TRAIL_LABELS.get(tr, tr)} exit")
        verdict["text"] += (f" Yours rank {rank} of {n}; the best ({best['stop_loss_pct']:g}% stop, {exit_txt}) "
                            f"made {best['cagr_pct']:+.1f}% a year.")

    return {
        "stops": stops,
        "trails": trails,
        "trail_labels": {t: TRAIL_LABELS.get(t, t) for t in trails},
        "current": {"stop_loss_pct": cur_stop, "trailing_ma": cur_trail},
        "cells": cells,
        "positive_cells": n_pos,
        "beat_nifty_cells": n_beat,
        "valid_cells": n,
        "current_rank": rank,
        "neighbour_median_cagr_pct": round(neigh_median, 2) if neigh_median is not None else None,
        "verdict": verdict,
    }


# ---------------------------------------------------------------- 3. random-entry baseline

def random_baseline(req: BacktestRunRequest, base: Dict[str, Any], store: BacktestStore, runs: int = RANDOM_RUNS,
                    progress: Progress = _noop, done_before: int = 0, total: Optional[int] = None) -> Dict[str, Any]:
    total = total or runs
    cagrs: List[float] = []
    for seed in range(1, runs + 1):
        cagrs.append(float(run_backtest(req, store, random_seed=seed)["kpis"]["cagr_pct"]))
        progress(done_before + seed, total, "Buying random stocks instead")
    arr = np.array(cagrs)
    real = float(base["kpis"]["cagr_pct"])
    beaten = float((arr < real).mean() * 100.0)  # share of random runs the real result beat
    p5, p50, p95 = (float(np.percentile(arr, q)) for q in (5, 50, 95))

    if real >= p95:
        verdict = {"level": "good", "text": f"Beat {beaten:.0f}% of {runs} random picks: the setup itself adds something."}
    elif real > p50:
        verdict = {"level": "warn", "text": (
            f"Beat {beaten:.0f}% of {runs} random picks. Better than most, but not clearly better than luck.")}
    else:
        verdict = {"level": "bad", "text": (
            f"Random picks from the same filtered stocks did as well or better {100 - beaten:.0f}% of the time "
            f"(median {p50:+.1f}% a year vs {real:+.1f}%). The filters and exits, not the setup, drive the result.")}

    return {
        "runs": runs,
        "real_cagr_pct": round(real, 2),
        "cagr_pcts": [round(x, 2) for x in cagrs],
        "median_cagr_pct": round(p50, 2),
        "p5_cagr_pct": round(p5, 2),
        "p95_cagr_pct": round(p95, 2),
        "beat_pct": round(beaten, 1),
        "verdict": verdict,
        "method": ("Same filters, exits, sizing and costs. Each day the setup fired, the same number of stocks "
                   "were picked at random from those passing the filters, bought at the next open and ranked at "
                   "random. A stop measured from the breakout level uses the signal-day close instead."),
    }


# ---------------------------------------------------------------- 4. rolling 1-year alpha

def _fdate(iso: str) -> str:
    d = datetime.date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')} {d.year}"

def rolling_alpha(base: Dict[str, Any], every: int = 5) -> Dict[str, Any]:
    """Trailing 1-year return of the account minus NIFTY 50 (percentage points), sampled every few days."""
    curve = base["equity_curve"]
    dates = [p["date"] for p in curve]
    eq = np.array([p["equity"] for p in curve], dtype=np.float64)
    bm = np.array([p["benchmark"] for p in curve], dtype=np.float64)
    pts: List[Dict[str, Any]] = []
    for i in range(len(curve)):
        ago = (datetime.date.fromisoformat(dates[i]) - datetime.timedelta(days=365)).isoformat()
        if ago < dates[0]:
            continue
        j = bisect.bisect_left(dates, ago)
        if (i - len(curve) + 1) % every != 0 and i != len(curve) - 1:
            continue
        acct = (eq[i] / eq[j] - 1.0) * 100.0
        nifty = (bm[i] / bm[j] - 1.0) * 100.0
        pts.append({"date": dates[i], "alpha_pct": round(acct - nifty, 2),
                    "account_pct": round(acct, 2), "nifty_pct": round(nifty, 2)})

    if not pts:
        return {"points": [], "verdict": {"level": "warn", "text": "Less than a year of history: no rolling figure yet."}}
    above = sum(p["alpha_pct"] > 0 for p in pts) / len(pts) * 100.0
    last = pts[-1]
    # Most recent change of sign
    flip = None
    for a, b in zip(reversed(pts[:-1]), reversed(pts)):
        if (a["alpha_pct"] > 0) != (b["alpha_pct"] > 0):
            flip = b["date"]
            break
    now = "ahead" if last["alpha_pct"] > 0 else "behind"
    if flip == last["date"]:
        tail = f", having only just moved {now} on {_fdate(flip)}."
    elif flip:
        tail = f", since {_fdate(flip)}."
    else:
        tail = ", as it has been for the whole record."
    text = (f"Its 1-year return beat NIFTY 50's {above:.0f}% of the time. "
            f"Right now it is {abs(last['alpha_pct']):.1f} points {now}{tail}")
    level = "good" if above >= 60 and last["alpha_pct"] > 0 else ("bad" if above < 40 else "warn")
    return {"points": pts, "share_above_pct": round(above, 1), "latest_alpha_pct": last["alpha_pct"],
            "last_flip_date": flip, "verdict": {"level": level, "text": text}}


# ---------------------------------------------------------------- full report

def total_steps(req: BacktestRunRequest, runs: int = RANDOM_RUNS) -> int:
    stops, trails = grid_axes(req)
    return 1 + 2 + len(stops) * len(trails) + runs


def robustness_report(req: BacktestRunRequest, store: Optional[BacktestStore] = None,
                      runs: int = RANDOM_RUNS, progress: Progress = _noop) -> Dict[str, Any]:
    store = store or get_store()
    total = total_steps(req, runs)
    base = run_backtest(req, store)
    progress(1, total, "Running your settings")

    split = split_test(req, base, store, lambda d, t, s: progress(1 + d, total, s))
    grid = settings_grid(req, store, progress, done_before=3, total=total)
    n_grid = len(grid["cells"])
    rnd = random_baseline(req, base, store, runs, progress, done_before=3 + n_grid, total=total)
    roll = rolling_alpha(base)

    return {
        "robustness_version": ROBUSTNESS_VERSION,
        "engine_version": ENGINE_VERSION,
        "dataset_version": base["meta"]["dataset_version"],
        "config_hash": base["meta"]["config_hash"],
        "base": _summary(base),
        "split": split,
        "grid": grid,
        "random": rnd,
        "rolling": roll,
        "verdicts": [
            {"check": "Both halves", **split["verdict"]},
            {"check": "Nearby settings", **grid["verdict"]},
            {"check": "Random picks", **rnd["verdict"]},
            {"check": "Rolling 1-year", **roll["verdict"]},
        ],
    }
